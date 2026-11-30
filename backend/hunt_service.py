"""持续创建（抢机）：指定快照、机型和目标台数，后台循环调用 RunInstances，直到创建满为止。

- 机型固定：只用指定机型，不换备选机型。
- 每一轮依次尝试选定的可用区，每次请求「剩余台数」（MinCount=1），能开出几台就收几台。
- 容量不足 → 等待间隔后进入下一轮；限流 → 退避后继续；配额不足或参数错误 → 停止并给出原因。
- 进度保存在 SQLite；创建出的实例带 dcv:hunt=<任务号> 标签。平台重启后，按标签对账并继续未完成的任务，
  不会因为重启而多开。
"""
import json
import logging
import threading
import time

import aws_service
import config
import db
import store
from db import _conn, _lock

log = logging.getLogger("dcv.hunt")

HUNT_TAG_KEY = "dcv:hunt"
MIN_INTERVAL_SEC = 5
MAX_EVENTS = 60
CAPACITY_CODES = ("InsufficientInstanceCapacity", "InsufficientCapacity", "InsufficientHostCapacity")
THROTTLE_CODES = ("RequestLimitExceeded", "Throttling", "ThrottlingException")
QUOTA_CODES = ("VcpuLimitExceeded", "InstanceLimitExceeded", "MaxSpotInstanceCountExceeded")
UNSUPPORTED_CODES = ("Unsupported",)  # 该可用区不提供此机型：本任务内不再尝试该可用区

_threads = {}
_stop_flags = {}
_threads_lock = threading.Lock()


# ---------------- 数据层 ----------------

def init():
    with _conn() as con:
        con.executescript(
            """
            CREATE TABLE IF NOT EXISTS hunts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                status TEXT NOT NULL,          -- running / success / stopped / failed / expired
                region TEXT NOT NULL,
                image_id TEXT NOT NULL,
                instance_type TEXT NOT NULL,
                target INTEGER NOT NULL,
                name TEXT NOT NULL,
                params_json TEXT NOT NULL,     -- zones / interval_sec / deadline / mgmt / template_id
                created_json TEXT NOT NULL DEFAULT '[]',   -- [{id, az, at}]
                attempts INTEGER NOT NULL DEFAULT 0,       -- RunInstances 调用次数
                rounds INTEGER NOT NULL DEFAULT 0,
                last_error TEXT,
                events_json TEXT NOT NULL DEFAULT '[]',
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                finished_at REAL,
                operator TEXT
            );
            """
        )


def _row(r):
    d = dict(r)
    d["params"] = json.loads(d.pop("params_json") or "{}")
    d["created"] = json.loads(d.pop("created_json") or "[]")
    d["events"] = json.loads(d.pop("events_json") or "[]")
    d["count"] = len(d["created"])
    return d


def get(hid):
    with _conn() as con:
        r = con.execute("SELECT * FROM hunts WHERE id=?", (hid,)).fetchone()
        return _row(r) if r else None


def list_hunts(limit=30):
    with _conn() as con:
        return [_row(r) for r in con.execute("SELECT * FROM hunts ORDER BY id DESC LIMIT ?", (limit,)).fetchall()]


def _create(region, image_id, instance_type, target, name, params, operator):
    now = time.time()
    with _lock, _conn() as con:
        cur = con.execute(
            "INSERT INTO hunts(status,region,image_id,instance_type,target,name,params_json,created_at,updated_at,operator)"
            " VALUES('running',?,?,?,?,?,?,?,?,?)",
            (region, image_id, instance_type, int(target), name, json.dumps(params, ensure_ascii=False), now, now, operator))
        return cur.lastrowid


def _update(hid, *, add_created=None, add_attempts=0, add_round=False, last_error=None, event=None, status=None):
    now = time.time()
    with _lock, _conn() as con:
        r = con.execute("SELECT created_json, events_json, status FROM hunts WHERE id=?", (hid,)).fetchone()
        if not r:
            return
        created = json.loads(r["created_json"] or "[]")
        if add_created:
            have = {c["id"] for c in created}
            created += [c for c in add_created if c["id"] not in have]
        events = json.loads(r["events_json"] or "[]")
        if event:
            events.append({"at": now, "msg": event[:300]})
            events = events[-MAX_EVENTS:]
        sets = ["created_json=?", "events_json=?", "attempts=attempts+?", "rounds=rounds+?", "updated_at=?"]
        vals = [json.dumps(created), json.dumps(events, ensure_ascii=False), int(add_attempts), 1 if add_round else 0, now]
        if last_error is not None:
            sets.append("last_error=?")
            vals.append(last_error[:500])
        if status and r["status"] == "running":
            sets += ["status=?", "finished_at=?"]
            vals += [status, now if status != "running" else None]
        con.execute(f"UPDATE hunts SET {', '.join(sets)} WHERE id=?", (*vals, hid))


# ---------------- 执行 ----------------

def _code(e):
    return (getattr(e, "response", None) or {}).get("Error", {}).get("Code", "") or type(e).__name__


def _short(e):
    msg = (getattr(e, "response", None) or {}).get("Error", {}).get("Message", "") or str(e)
    return f"{_code(e)}：{msg}"[:300]


def classify(e):
    code = _code(e)
    if any(c in code for c in CAPACITY_CODES):
        return "capacity"
    if code in THROTTLE_CODES:
        return "throttle"
    if code in QUOTA_CODES:
        return "quota"
    if code in UNSUPPORTED_CODES:
        return "unsupported"
    return "fatal"


def _reconcile(h):
    """按 dcv:hunt 标签找回本任务已创建的实例（平台在 RunInstances 返回后、写库前重启时不会漏记）。"""
    with aws_service.use_region(h["region"]):
        pages = aws_service.ec2.get_paginator("describe_instances").paginate(Filters=[
            {"Name": f"tag:{HUNT_TAG_KEY}", "Values": [str(h["id"])]},
            {"Name": "instance-state-name", "Values": ["pending", "running", "stopping", "stopped"]}])
        found = [{"id": i["InstanceId"], "az": i["Placement"]["AvailabilityZone"], "at": i["LaunchTime"].timestamp()}
                 for p in pages for res in p["Reservations"] for i in res["Instances"]]
    have = {c["id"] for c in h["created"]}
    new = [c for c in found if c["id"] not in have]
    if new:
        _update(h["id"], add_created=new, event=f"对账：找回 {len(new)} 台已创建的服务器")
    return new


def _seq_names(h, n_new, start):
    base = h["name"]
    if h["target"] == 1:
        return [base]
    return [f"{base}-{k:02d}" for k in range(start + 1, start + n_new + 1)]


def _after_launch(h, items):
    """新服务器：逐台命名、写审计。失败不影响抢机本身。"""
    start = len(get(h["id"])["created"]) - len(items)
    names = _seq_names(h, len(items), start)
    with aws_service.use_region(h["region"]):
        for c, nm in zip(items, names):
            try:
                aws_service.ec2.create_tags(Resources=[c["id"]], Tags=[{"Key": "Name", "Value": nm}])
            except Exception:  # noqa: BLE001
                log.exception("抢机 #%s 重命名 %s 失败", h["id"], c["id"])
    p = h["params"]
    tpl = store.get_template(p["template_id"]) if p.get("template_id") else None
    for c, nm in zip(items, names):
        db.add_audit(c["id"], "launch", h["operator"],
                     f"持续创建任务 #{h['id']}：来自快照 {h['image_id']}（{h['region']}），机型 {h['instance_type']}，"
                     f"可用区 {c['az']}，名称 {nm}"
                     + (f"，开机后自动应用模板「{tpl['name']}」" if tpl else ""))


def _sleep(hid, sec):
    ev = _stop_flags.get(hid)
    if ev:
        ev.wait(sec)
    else:
        time.sleep(sec)


def _stopped(hid):
    ev = _stop_flags.get(hid)
    return bool(ev and ev.is_set())


def run_round(h, rcfg, bdm, zone_subnets, skip_zones):
    """执行一轮：依次尝试各可用区。返回 (新创建列表, 尝试次数, 本轮结论, 说明)。

    结论：done 已凑满 / retry 容量不足等下一轮 / throttle 限流 / stop 需停止（配额、参数等）。
    """
    remaining = h["target"] - h["count"]
    created, notes = [], []
    attempts = 0
    extra = aws_service.mgmt_tag_list(h["params"].get("mgmt")) + [{"Key": HUNT_TAG_KEY, "Value": str(h["id"])}]

    def call(sub, n):
        nonlocal attempts
        attempts += 1
        resp = aws_service.ec2.run_instances(**aws_service._run_args(
            h["image_id"], h["instance_type"], sub, rcfg, bdm, h["name"], extra, max_count=n))
        return [{"id": i["InstanceId"], "az": i["Placement"]["AvailabilityZone"], "at": time.time()}
                for i in resp["Instances"]]

    verdict = "retry"
    for az, sub in zone_subnets:
        if remaining <= 0:
            break
        if az in skip_zones:
            continue
        try:
            got = call(sub, remaining)
        except Exception as e:  # noqa: BLE001
            kind = classify(e)
            if kind == "quota" and remaining > 1:
                # 一次请求多台时整体超出配额：改为只要 1 台再试，之后本轮结束
                try:
                    got = call(sub, 1)
                except Exception as e2:  # noqa: BLE001
                    e, kind = e2, classify(e2)
                else:
                    created += got
                    remaining -= len(got)
                    notes.append(f"{az} 创建 {len(got)} 台（配额接近上限，已改为逐台）")
                    break
            if kind == "capacity":
                notes.append(f"{az} 无容量")
                continue
            if kind == "unsupported":
                skip_zones.add(az)
                notes.append(f"{az} 不提供该机型，已跳过")
                continue
            if kind == "throttle":
                notes.append(f"{az} 被限流")
                verdict = "throttle"
                break
            prefix = "配额不足：" if kind == "quota" else ""
            return created, attempts, "stop", "；".join(notes + [prefix + _short(e)])
        created += got
        remaining -= len(got)
        notes.append(f"{az} 创建 {len(got)} 台")
    if remaining <= 0:
        verdict = "done"
    return created, attempts, verdict, "；".join(notes)


def _loop(hid):
    try:
        _loop_body(hid)
    finally:
        with _threads_lock:
            _threads.pop(hid, None)
            _stop_flags.pop(hid, None)


def _loop_body(hid):
    h = get(hid)
    try:
        with aws_service.use_region(h["region"]):
            rcfg = config.region_cfg(h["region"])
            if not rcfg["subnet_ids"] or not rcfg["security_group_id"]:
                raise ValueError("该区域尚未完成网络设置，请先在「系统设置」中配置")
            bdm, _, _ = aws_service._root_block_device(h["image_id"])
        import network_service
        subs = network_service.launch_subnets(h["region"])
        zones = h["params"].get("zones") or list(subs)
        zone_subnets = [(az, subs[az]) for az in zones if az in subs]
        if not zone_subnets:
            raise ValueError("所选可用区都没有可用于创建服务器的子网")
        recovered = _reconcile(h)
        if recovered:
            _after_launch(get(hid), recovered)
    except Exception as e:  # noqa: BLE001
        log.exception("抢机 #%s 初始化失败", hid)
        _update(hid, last_error=str(e), event=f"无法开始：{e}", status="failed")
        return
    interval = max(MIN_INTERVAL_SEC, int(h["params"].get("interval_sec") or 15))
    deadline = h["params"].get("deadline") or 0
    skip, backoff = set(), interval
    while True:
        h = get(hid)
        if not h or h["status"] != "running":
            return
        if h["count"] >= h["target"]:
            _update(hid, event=f"已创建满 {h['target']} 台", status="success")
            break
        if _stopped(hid):
            _update(hid, event=f"已手动停止，共创建 {h['count']}/{h['target']} 台", status="stopped")
            break
        if deadline and time.time() > deadline:
            _update(hid, event=f"已到截止时间，共创建 {h['count']}/{h['target']} 台", status="expired")
            break
        if len(skip) >= len(zone_subnets):
            _update(hid, last_error="所选可用区都不提供该机型", event="所选可用区都不提供该机型，停止", status="failed")
            break
        try:
            with aws_service.use_region(h["region"]):
                created, attempts, verdict, note = run_round(h, rcfg, bdm, zone_subnets, skip)
        except Exception as e:  # noqa: BLE001
            log.exception("抢机 #%s 本轮异常", hid)
            created, attempts, verdict, note = [], 0, "retry", f"本轮异常：{e}"
        _update(hid, add_created=created, add_attempts=attempts, add_round=True,
                last_error=None if created else note, event=note if (created or verdict != "retry") else None)
        if created:
            aws_service.invalidate_cache()
            try:
                _after_launch(h, created)
            except Exception:  # noqa: BLE001
                log.exception("抢机 #%s 收尾失败", hid)
        if verdict == "stop":
            _update(hid, event="停止：" + note, status="failed")
            break
        if verdict == "done":
            continue  # 下一次循环判定为成功
        if verdict == "throttle":
            backoff = min(backoff * 2, 300)
        else:
            backoff = interval
        _sleep(hid, backoff)


def _spawn(hid):
    with _threads_lock:
        if hid in _threads and _threads[hid].is_alive():
            return
        _stop_flags[hid] = threading.Event()
        t = threading.Thread(target=_loop, args=(hid,), name=f"hunt-{hid}", daemon=True)
        _threads[hid] = t
        t.start()


def start(image_id, instance_type, target, name, operator, zones=None, interval_sec=15, max_hours=0,
          mgmt=None, template_id=None):
    if instance_type not in config.ALLOWED_INSTANCE_TYPES:
        raise ValueError(f"不支持的机型: {instance_type}")
    target = int(target)
    if not 1 <= target <= config.MAX_HUNT_COUNT:
        raise ValueError(f"目标台数需在 1–{config.MAX_HUNT_COUNT} 之间")
    if not (name or "").strip():
        raise ValueError("名称不能为空")
    interval_sec = int(interval_sec or 15)
    if interval_sec < MIN_INTERVAL_SEC:
        raise ValueError(f"重试间隔不能小于 {MIN_INTERVAL_SEC} 秒")
    region = aws_service.image_region(image_id)
    params = {"zones": list(zones or []), "interval_sec": interval_sec,
              "deadline": time.time() + float(max_hours) * 3600 if max_hours and float(max_hours) > 0 else 0,
              "max_hours": float(max_hours or 0), "mgmt": mgmt or {}, "template_id": template_id}
    hid = _create(region, image_id, instance_type, target, name.strip(), params, operator)
    _update(hid, event=f"开始：目标 {target} 台 {instance_type}，"
                       f"可用区 {'、'.join(params['zones']) if params['zones'] else '全部'}，每 {interval_sec} 秒一轮")
    _spawn(hid)
    return hid


def stop(hid):
    h = get(hid)
    if not h:
        raise ValueError("任务不存在")
    if h["status"] != "running":
        return h
    ev = _stop_flags.get(hid)
    if ev:
        ev.set()
    else:  # 线程不在（理论上不会出现），直接标记
        _update(hid, event=f"已手动停止，共创建 {h['count']}/{h['target']} 台", status="stopped")
    return h


def resume_all():
    """平台启动时继续未完成的任务。"""
    with _conn() as con:
        ids = [r[0] for r in con.execute("SELECT id FROM hunts WHERE status='running'").fetchall()]
    for hid in ids:
        _update(hid, event="平台重启，继续执行")
        _spawn(hid)
    return ids
