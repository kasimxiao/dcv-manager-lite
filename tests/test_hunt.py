"""持续创建（抢机）：固定机型循环创建直至凑满；容量不足重试、配额/参数错误停止、重启后按标签对账。"""
import os
import sys
import time

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "backend"))
os.environ.setdefault("AWS_REGION", "eu-central-1")
os.environ.setdefault("AWS_DEFAULT_REGION", "eu-central-1")

import config  # noqa: E402
import db  # noqa: E402
import aws_service  # noqa: E402
import hunt_service as hs  # noqa: E402


def err(code):
    class E(Exception):
        response = {"Error": {"Code": code, "Message": code}}
    return E(code)


class FakeEC2:
    """script: 每次 run_instances 调用依次取一个结果：整数=最多给几台，字符串=错误码。用完后一直无容量。"""

    def __init__(self, script, reconcile=()):
        self.script = list(script)
        self.calls = []
        self.tags = []
        self.n = 0
        self.reconcile = list(reconcile)

    def describe_images(self, **kw):
        return {"Images": [{"RootDeviceName": "/dev/sda1",
                            "BlockDeviceMappings": [{"DeviceName": "/dev/sda1", "Ebs": {"VolumeSize": 60}}]}]}

    def run_instances(self, **kw):
        sub = kw["NetworkInterfaces"][0]["SubnetId"]
        self.calls.append((sub, kw["InstanceType"], kw["MaxCount"], kw["MinCount"]))
        tags = {t["Key"]: t["Value"] for t in kw["TagSpecifications"][0]["Tags"]}
        assert tags["dcv"] == "true" and hs.HUNT_TAG_KEY in tags
        r = self.script.pop(0) if self.script else "InsufficientInstanceCapacity"
        if isinstance(r, str):
            raise err(r)
        k = min(r, kw["MaxCount"])
        out = []
        for _ in range(k):
            self.n += 1
            out.append({"InstanceId": f"i-{self.n}", "Placement": {"AvailabilityZone": "az-" + sub[-1]}})
        return {"Instances": out}

    def create_tags(self, **kw):
        self.tags.append((kw["Resources"][0], kw["Tags"][0]["Value"]))

    def get_paginator(self, name):
        rec = self.reconcile

        class P:
            def paginate(self, **kw):
                import datetime as dt
                return [{"Reservations": [{"Instances": [
                    {"InstanceId": i, "Placement": {"AvailabilityZone": "az-a"}, "LaunchTime": dt.datetime.now()} for i in rec]}]}]
        return P()


@pytest.fixture()
def env(monkeypatch, tmp_path):
    path = str(tmp_path / "t.db")
    monkeypatch.setattr(config, "DB_PATH", path)
    monkeypatch.setattr(db, "DB_PATH", path)
    db.init_db()
    import store
    store.init()
    hs.init()
    monkeypatch.setattr(config, "region_cfg", lambda r: {"vpc_id": "v", "subnet_ids": ["sa"], "security_group_id": "sg", "key_name": ""})
    monkeypatch.setattr(aws_service, "image_region", lambda i: "eu-central-1")
    monkeypatch.setattr(aws_service, "invalidate_cache", lambda: None)
    import network_service
    monkeypatch.setattr(network_service, "launch_subnets", lambda r=None: {"az-a": "sa", "az-b": "sb"})
    monkeypatch.setattr(hs, "MIN_INTERVAL_SEC", 0)
    monkeypatch.setattr(hs, "_sleep", lambda hid, sec: None)

    def use(script, reconcile=()):
        e = FakeEC2(script, reconcile)
        monkeypatch.setattr(aws_service, "ec2", e)
        return e
    return use


def run_sync(hid):
    hs._stop_flags[hid] = __import__("threading").Event()
    hs._loop(hid)
    return hs.get(hid)


def new(target=3, zones=None, max_hours=0):
    hid = hs._create("eu-central-1", "ami-1", "g6f.xlarge", target, "dcv",
                     {"zones": zones or [], "interval_sec": 0, "deadline": time.time() + max_hours * 3600 if max_hours else 0,
                      "mgmt": {"project": "设计"}, "template_id": None}, "admin")
    return hid


def test_keeps_retrying_until_target_and_never_changes_type(env):
    # 前 5 次都没容量，然后 az-a 给 1 台、az-b 给 2 台
    e = env(["InsufficientInstanceCapacity"] * 5 + [1, 2])
    h = run_sync(new(3))
    assert h["status"] == "success" and h["count"] == 3
    assert {c[1] for c in e.calls} == {"g6f.xlarge"}          # 从不换机型
    assert all(c[3] == 1 for c in e.calls)                    # MinCount=1：能开几台收几台
    assert e.calls[5][2] == 3 and e.calls[6][2] == 2          # 每次请求剩余台数
    assert h["rounds"] == 4 and h["attempts"] == 7
    assert sorted(n for _, n in e.tags) == ["dcv-01", "dcv-02", "dcv-03"]


def test_only_selected_zone(env):
    e = env(["InsufficientInstanceCapacity", 2])
    h = run_sync(new(2, zones=["az-b"]))
    assert h["status"] == "success" and {c[0] for c in e.calls} == {"sb"}


def test_fatal_error_stops(env):
    env(["InvalidAMIID.NotFound"])
    h = run_sync(new(2))
    assert h["status"] == "failed" and "InvalidAMIID" in h["events"][-1]["msg"]


def test_quota_falls_back_to_single_then_stops(env):
    # 一次要 3 台超配额 → 改要 1 台成功；下一轮再超配额且单台也超 → 停止
    e = env(["VcpuLimitExceeded", 1, "VcpuLimitExceeded", "VcpuLimitExceeded"])
    h = run_sync(new(3))
    assert h["count"] == 1 and h["status"] == "failed" and "配额" in h["events"][-1]["msg"]
    assert [c[2] for c in e.calls] == [3, 1, 2, 1]


def test_throttle_does_not_stop(env):
    env(["RequestLimitExceeded", 1])
    h = run_sync(new(1))
    assert h["status"] == "success"


def test_unsupported_zone_skipped(env):
    e = env(["Unsupported", 1, 1])
    h = run_sync(new(2))
    assert h["status"] == "success" and all(c[0] == "sb" for c in e.calls[1:])


def test_stop_flag(env, monkeypatch):
    env([])
    hid = new(2)
    hs._stop_flags[hid] = __import__("threading").Event()
    calls = {"n": 0}

    def sl(h, sec):
        calls["n"] += 1
        if calls["n"] == 3:
            hs._stop_flags[hid].set()
    monkeypatch.setattr(hs, "_sleep", sl)
    hs._loop(hid)
    h = hs.get(hid)
    assert h["status"] == "stopped" and h["count"] == 0


def test_deadline_expires(env):
    env([])
    hid = new(2)
    import json
    with db._conn() as con:
        con.execute("UPDATE hunts SET params_json=? WHERE id=?",
                    (json.dumps({"zones": [], "interval_sec": 0, "deadline": time.time() - 1, "mgmt": {}}), hid))
    h = run_sync(hid)
    assert h["status"] == "expired"


def test_restart_reconciles_by_tag_without_overlaunch(env):
    # 平台重启前已开出 2 台但未写库：按标签找回，只再要 1 台
    e = env([5], reconcile=["i-old1", "i-old2"])
    h = run_sync(new(3))
    assert h["status"] == "success" and h["count"] == 3
    assert e.calls[0][2] == 1


def test_start_validation(env):
    env([])
    with pytest.raises(ValueError):
        hs.start("ami-1", "p5.48xlarge", 2, "x", "admin")
    with pytest.raises(ValueError):
        hs.start("ami-1", "g6f.xlarge", 0, "x", "admin")
    with pytest.raises(ValueError):
        hs.start("ami-1", "g6f.xlarge", 2, "  ", "admin")


# ---------------- 接口 ----------------

@pytest.fixture()
def api(env, monkeypatch):
    from fastapi.testclient import TestClient
    import app as appmod
    st = {"user": {"username": "alice", "role": "desktop"}, "spawned": [], "audit": []}
    monkeypatch.setattr(hs, "_spawn", lambda hid: st["spawned"].append(hid))
    monkeypatch.setattr(hs, "MIN_INTERVAL_SEC", 5)
    monkeypatch.setattr(appmod, "_audit", lambda *a, **k: st["audit"].append(a))
    appmod.app.dependency_overrides[appmod._auth] = lambda: st["user"]
    try:
        yield TestClient(appmod.app), st
    finally:
        appmod.app.dependency_overrides.clear()


def test_api_start_list_stop_and_roles(api):
    c, st = api
    body = {"instance_type": "g6f.xlarge", "name": "dcv", "target": 30, "zones": ["az-a"], "interval_sec": 20}
    assert c.post("/api/images/ami-1/hunt", json=body).status_code == 403      # 桌面用户不能发起
    st["user"] = {"username": "admin", "role": "admin"}
    r = c.post("/api/images/ami-1/hunt", json=body)
    assert r.status_code == 200, r.text
    hid = r.json()["hunt_id"]
    assert st["spawned"] == [hid]
    h = c.get("/api/hunts").json()["hunts"][0]
    assert h["target"] == 30 and h["params"]["zones"] == ["az-a"] and h["status"] == "running"
    assert c.post(f"/api/hunts/{hid}/stop").status_code == 200
    assert hs.get(hid)["status"] == "stopped"
    assert c.post("/api/images/ami-1/hunt", json={**body, "target": 1000}).status_code == 400
    assert c.post("/api/images/ami-1/hunt", json={**body, "interval_sec": 1}).status_code == 400
