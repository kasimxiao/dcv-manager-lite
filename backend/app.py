"""DCV 企业管理平台 - FastAPI 后端入口。

角色（Cognito 用户组）：
  desktop  桌面用户：只能查看分配给自己的服务器，并对其开机、重启
  lead     项目负责人：只能看到和管理自己负责项目（服务器标签 dcv:project）下的服务器——开关机、巡检、
           应用模板/自定义权限、标签、改机型、快照、从快照创建（只能建到自己的项目）、持续创建、
           重置 DCV 密码、把本项目服务器分配给桌面用户
  admin    管理员：全部服务器 + 用户与角色、负责人的项目、权限模板编辑、删除/迁移服务器、删除/复制快照、系统设置
"""
import os
import json
import time
import secrets
import logging
import datetime as dt
from typing import Optional, Dict, List

from fastapi import FastAPI, HTTPException, Depends, Header
from fastapi.responses import FileResponse
from pydantic import BaseModel

import config
import db
import store
import aws_service
import dcv_service
import network_service
import history_service
import inspect_service
import jobs
import hunt_service
from dcv_features import FEATURE_GROUPS, DEFAULT_SPEC, ALL_FEATURE_KEYS, RULE_DESC

if config.cognito_enabled():
    import cognito_auth
else:
    cognito_auth = None

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
log = logging.getLogger("dcv.app")

app = FastAPI(title="DCV 企业管理平台", version="2.0")
FRONTEND_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "frontend")

ROLE_RANK = {"desktop": 0, "lead": 1, "admin": 2}
ROLE_ZH = {"desktop": "桌面用户", "lead": "项目负责人", "admin": "管理员"}

# ---------------- 鉴权 ----------------
_tokens: Dict[str, float] = {}
_TOKEN_TTL = 12 * 3600


def _auth(authorization: Optional[str] = Header(None), x_auth_token: Optional[str] = Header(None)) -> dict:
    # 经 CloudFront 访问时 Authorization 头可能不转发到源站，前端同时在 X-Auth-Token 中携带令牌
    if authorization and authorization.startswith("Bearer "):
        tok = authorization[7:]
    elif x_auth_token:
        tok = x_auth_token
    else:
        raise HTTPException(status_code=401, detail="未登录")
    if cognito_auth:
        try:
            claims = cognito_auth.verify(tok)
        except Exception as e:  # noqa: BLE001
            log.info("令牌校验失败: %s: %s", type(e).__name__, e)
            raise HTTPException(status_code=401, detail="令牌无效或已过期")
        return {"username": claims.get("cognito:username") or "unknown", "role": cognito_auth.role_from_claims(claims)}
    exp = _tokens.get(tok)
    if not exp or time.time() > exp:
        _tokens.pop(tok, None)
        raise HTTPException(status_code=401, detail="令牌无效或已过期")
    return {"username": "admin", "role": "admin"}


def role(min_role: str):
    def dep(user=Depends(_auth)):
        if ROLE_RANK[user["role"]] < ROLE_RANK[min_role]:
            raise HTTPException(status_code=403, detail=f"权限不足：该操作需要「{ROLE_ZH[min_role]}」及以上角色")
        return user
    return dep


DESKTOP, LEAD, ADMIN = role("desktop"), role("lead"), role("admin")


# ---------------- 项目范围 ----------------
def _projects(user):
    """None = 不限（管理员）；否则为该负责人可管理的项目列表。"""
    if user["role"] == "admin":
        return None
    if user["role"] == "lead":
        return store.lead_projects(user["username"])
    return []


def _in_scope(user, inst, projects="_"):
    projects = _projects(user) if projects == "_" else projects
    return projects is None or (inst.get("project") or "") in projects


def _scoped_instances(user, use_cache=True):
    insts = aws_service.list_instances(use_cache=use_cache)
    projects = _projects(user)
    return [i for i in insts if _in_scope(user, i, projects)]


def _require(user, instance_ids, live=True):
    """要求所有服务器都在用户的项目范围内；返回 {实例 ID: 实例}。live=True 时以 EC2 实时标签为准。"""
    ids = list(dict.fromkeys(instance_ids or []))
    if not ids:
        raise HTTPException(status_code=400, detail="请至少选择一台服务器")
    allx = {i["instance_id"]: i for i in aws_service.list_instances(use_cache=not live)}
    projects = _projects(user)
    bad = [x for x in ids if x not in allx or not _in_scope(user, allx[x], projects)]
    if bad:
        raise HTTPException(status_code=403, detail="以下服务器不存在或不属于你负责的项目：" + "、".join(bad))
    return {x: allx[x] for x in ids}


def _require_project(user, project):
    """负责人创建/修改服务器时，项目必须是自己负责的项目。"""
    projects = _projects(user)
    if projects is None:
        return
    if not project or project not in projects:
        raise HTTPException(status_code=403, detail="项目必须是你负责的项目之一：" + ("、".join(projects) or "（尚未分配项目，请联系管理员）"))


def _fail(prefix, e, code=500):
    if isinstance(e, HTTPException):
        raise e
    if isinstance(e, (ValueError, jobs.BusyError)):
        raise HTTPException(status_code=409 if isinstance(e, jobs.BusyError) else 400, detail=str(e))
    log.exception(prefix)
    raise HTTPException(status_code=code, detail=f"{prefix}: {e}")


def _audit(target, action, user, detail=""):
    db.add_audit(target or "-", action, user["username"], detail)


# ---------------- 请求模型 ----------------
class LoginReq(BaseModel):
    username: Optional[str] = None
    password: str


class NewPasswordReq(BaseModel):
    username: str
    session: str
    new_password: str


class UserReq(BaseModel):
    username: str
    password: str
    email: Optional[str] = ""
    role: str = "desktop"


class UserPasswordReq(BaseModel):
    password: str


class UserEnableReq(BaseModel):
    enabled: bool


class UserRoleReq(BaseModel):
    role: str


class DcvPasswordReq(BaseModel):
    password: str
    username: Optional[str] = None


class MyPasswordReq(BaseModel):
    old_password: str
    new_password: str


class PowerReq(BaseModel):
    action: str


class PermReq(BaseModel):
    spec: Dict[str, str]
    owner: Optional[str] = None


class BatchReq(BaseModel):
    instance_ids: List[str]


class BatchPowerReq(BatchReq):
    action: str


class MigrateReq(BatchReq):
    target_zone: str = "auto"
    instance_type: Optional[str] = None
    delete_old: bool = True
    keep_stopped: bool = False


class ChangeTypeReq(BaseModel):
    instance_type: str


class BatchTemplateReq(BatchReq):
    template_id: int
    owner: Optional[str] = None


class TagsReq(BatchReq):
    project: Optional[str] = None
    assignee: Optional[str] = None
    department: Optional[str] = None
    note: Optional[str] = None


class RenameReq(BaseModel):
    name: str


class TemplateReq(BaseModel):
    name: str
    description: Optional[str] = ""
    level: Optional[str] = "中"
    spec: Dict[str, str]


class SnapshotReq(BaseModel):
    name: str
    description: Optional[str] = ""
    no_reboot: bool = True


class LaunchReq(BaseModel):
    instance_type: str
    name: str
    count: int = 1
    project: Optional[str] = ""
    assignee: Optional[str] = ""
    department: Optional[str] = ""
    template_id: Optional[int] = None
    zone: str = "auto"          # auto 按顺序尝试各可用区 / spread 多可用区均衡 / 具体可用区名


# ---------------- 生命周期 ----------------
@app.on_event("startup")
def _startup():
    db.init_db()
    store.init()
    hunt_service.init()
    store.mark_stale_jobs()
    try:
        import pricing_service
        pricing_service.warm()
    except Exception:  # noqa: BLE001
        log.exception("预热价格失败")
    jobs.start_background_inspection(config.INSPECT_INTERVAL_MIN)
    jobs.start_pending_template_watcher()
    try:
        resumed = hunt_service.resume_all()
        if resumed:
            log.info("继续未完成的持续创建任务：%s", resumed)
    except Exception:  # noqa: BLE001
        log.exception("恢复持续创建任务失败")
    if not cognito_auth and config.ADMIN_PASSWORD == "changeme":
        log.warning("⚠️  正在使用默认管理口令 'changeme'，请通过环境变量 DCV_ADMIN_PASSWORD 修改！")


# ---------------- 认证 ----------------
@app.post("/api/login")
def login(req: LoginReq):
    if cognito_auth:
        if not req.username:
            raise HTTPException(status_code=400, detail="请输入用户名")
        try:
            res = cognito_auth.login(req.username, req.password)
        except Exception:  # noqa: BLE001
            raise HTTPException(status_code=401, detail="用户名或口令错误")
        if res.get("challenge"):
            return res  # 首次登录：需要设置新密码
        db.add_audit("-", "login", req.username, "登录平台")
        return res
    if not secrets.compare_digest(req.password, config.ADMIN_PASSWORD):
        raise HTTPException(status_code=401, detail="口令错误")
    tok = secrets.token_urlsafe(32)
    _tokens[tok] = time.time() + _TOKEN_TTL
    return {"token": tok, "username": "admin", "role": "admin"}


@app.post("/api/login/new-password")
def login_new_password(req: NewPasswordReq):
    """首次登录（临时密码）后设置新密码并完成登录。"""
    if not cognito_auth:
        raise HTTPException(status_code=400, detail="未启用 Cognito")
    try:
        res = cognito_auth.complete_new_password(req.username, req.session, req.new_password)
    except Exception as e:  # noqa: BLE001
        msg = str(e)
        if "InvalidPasswordException" in msg or "Password does not conform" in msg:
            raise HTTPException(status_code=400, detail="新密码不符合要求：至少 12 位，包含大小写字母、数字和符号")
        raise HTTPException(status_code=400, detail="设置新密码失败，请重新登录后再试")
    db.add_audit("-", "login", req.username, "首次登录并设置新密码")
    return res


@app.get("/api/me")
def me(user=Depends(DESKTOP)):
    return {**user, **({"projects": _projects(user)} if user["role"] == "lead" else {})}


@app.post("/api/me/password")
def change_my_password(req: MyPasswordReq, user=Depends(DESKTOP)):
    if not cognito_auth:
        raise HTTPException(status_code=400, detail="未启用 Cognito，请通过环境变量修改管理口令")
    try:
        cognito_auth.change_own_password(user["username"], req.old_password, req.new_password)
    except Exception as e:  # noqa: BLE001
        _fail("修改失败", e)
    _audit("-", "user", user, "修改了自己的登录密码")
    return {"ok": True}


# ---------------- 元数据 ----------------
@app.get("/api/features")
def features(_=Depends(LEAD)):
    return {"groups": FEATURE_GROUPS, "default_spec": DEFAULT_SPEC, "rule_desc": RULE_DESC}


@app.get("/api/config")
def get_cfg(_=Depends(LEAD)):
    return {
        "region": config.HOME_REGION,
        "regions": config.REGIONS,
        "region_errors": aws_service.list_errors(),
        "tag": f"{config.DCV_TAG_KEY}={config.DCV_TAG_VALUE}",
        "dcv_port": config.DCV_PORT,
        "cognito": config.cognito_enabled(),
        "inspect_interval_min": config.INSPECT_INTERVAL_MIN,
        "idle_hours": config.IDLE_HOURS,
        "max_launch_count": config.MAX_LAUNCH_COUNT,
        "max_hunt_count": config.MAX_HUNT_COUNT,
        "volume_gb": config.LAUNCH_VOLUME_GB,
        "allowed_types": config.ALLOWED_INSTANCE_TYPES,
        "supported_types": config.SUPPORTED_TYPES,
        "setup_saved": bool(config.SETTINGS),
    }


# ---------------- 服务器列表（聚合巡检、模板、合规与健康） ----------------
_INSP_FIELDS = ["dcv_service", "session_owner", "connections", "cpu", "mem_total_mb", "mem_free_mb",
                "gpu_util", "gpu_mem_used", "gpu_mem_total", "disk_total_gb", "disk_free_gb",
                "owner_is_admin", "dcv_version", "license", "boot_time", "last_disconnect", "error"]


def _iso_ts(s):
    try:
        return dt.datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except (ValueError, AttributeError):
        return None


def _enriched(insts):
    insps = store.all_inspections()
    binds = store.all_bindings()
    specs = store.all_specs()
    busy = store.running_jobs_for([i["instance_id"] for i in insts])
    now = time.time()
    out = []
    for inst in insts:
        iid = inst["instance_id"]
        insp = insps.get(iid)
        stale = False
        if insp:
            boot = _iso_ts(inst.get("running_since")) if inst.get("running_since") else None
            # 巡检早于本次开机，或机器已关机：旧数据不再代表当前状态
            if inst["state"] != "running" or (boot and insp["checked_at"] < boot):
                stale = True
        spec, owner = specs.get(iid, (None, None))
        b = binds.get(iid)
        if b and b.get("template_id"):
            # 以内容而非版本号比较：模板改了又改回时不应提示重新应用
            tspec = b.get("template_spec") or {}
            b["outdated"] = any((spec or {}).get(k, "allow") != tspec.get(k, "allow") for k in ALL_FEATURE_KEYS)
        ev = inspect_service.evaluate(inst, None if stale else insp, spec, owner or config.DCV_DEFAULT_OWNER, b)
        idle = bool(ev["idle_since"] and now - ev["idle_since"] > config.IDLE_HOURS * 3600)
        tpl = None
        if b and b.get("template_id"):
            tpl = {"id": b["template_id"], "name": b.get("template_name"), "level": b.get("template_level"),
                   "version": b.get("template_version"), "current_version": b.get("current_version"),
                   "outdated": b["outdated"],
                   "applied_at": b.get("applied_at"), "applied_by": b.get("applied_by")}
        restricted = [k for k in ALL_FEATURE_KEYS if spec and spec.get(k, "allow") != "allow"]
        out.append({
            **inst,
            "template": tpl,
            "perm_mode": "template" if tpl else ("custom" if spec else "none"),
            "restricted": restricted,
            "owner": owner,
            "inspection": ({k: insp.get(k) for k in _INSP_FIELDS} | {"checked_at": insp["checked_at"], "stale": stale})
            if insp else None,
            **ev,
            "idle": idle,
            "busy": iid in busy,
        })
    return out


@app.get("/api/instances")
def instances(user=Depends(LEAD)):
    try:
        items = _enriched(_scoped_instances(user))
    except Exception as e:  # noqa: BLE001
        _fail("查询服务器失败", e)
    summary = {
        "total": len(items),
        "running": sum(i["state"] == "running" for i in items),
        "stopped": sum(i["state"] == "stopped" for i in items),
        "transition": sum(i["state"] in ("pending", "stopping", "shutting-down") for i in items),
        "connections": sum((i["inspection"] or {}).get("connections") or 0 for i in items
                           if i["inspection"] and not i["inspection"]["stale"]),
        "critical": sum(i["health"] == "critical" for i in items),
        "warn": sum(i["health"] == "warn" for i in items),
        "drift": sum(i["compliance"] == "drift" for i in items),
        "unmanaged": sum(i["compliance"] == "unmanaged" for i in items),
        "outdated": sum(bool(i["template"] and i["template"]["outdated"]) for i in items),
        "idle": sum(i["idle"] for i in items),
        "projects": sorted({i["project"] for i in items if i["project"]} | set(_projects(user) or [])),
        "my_projects": _projects(user),
        "departments": sorted({i["department"] for i in items if i["department"]}),
        "regions": {r: {"total": sum(1 for i in items if i.get("region") == r),
                        "running": sum(1 for i in items if i.get("region") == r and i["state"] == "running")} for r in config.REGIONS},
    }
    return {"instances": items, "summary": summary, "generated_at": time.time(), "region_errors": aws_service.list_errors()}


@app.post("/api/instances/refresh")
def refresh(_=Depends(LEAD)):
    aws_service.invalidate_cache()
    return {"ok": True}


@app.post("/api/instances/tags")
def set_tags(req: TagsReq, user=Depends(LEAD)):
    vals = {k: getattr(req, k) for k in ("project", "assignee", "department", "note") if getattr(req, k) is not None}
    if not vals:
        raise HTTPException(status_code=400, detail="没有要修改的字段")
    _require(user, req.instance_ids)
    if "project" in vals:
        vals["project"] = vals["project"].strip()
        _require_project(user, vals["project"])
    try:
        aws_service.set_mgmt_tags(req.instance_ids, vals)
    except Exception as e:  # noqa: BLE001
        _fail("设置标签失败", e)
    zh = {"project": "项目", "assignee": "使用人", "department": "部门", "note": "备注"}
    desc = "，".join(f"{zh[k]}={v or '（清空）'}" for k, v in vals.items())
    for iid in req.instance_ids:
        _audit(iid, "tags", user, desc)
    return {"ok": True, "count": len(req.instance_ids)}


@app.post("/api/instances/{instance_id}/rename")
def rename(instance_id: str, req: RenameReq, user=Depends(LEAD)):
    _require(user, [instance_id])
    if not req.name.strip():
        raise HTTPException(status_code=400, detail="名称不能为空")
    try:
        aws_service.rename_instance(instance_id, req.name)
    except Exception as e:  # noqa: BLE001
        _fail("重命名失败", e)
    _audit(instance_id, "rename", user, f"重命名为 {req.name.strip()}")
    return {"ok": True}


@app.post("/api/instances/{instance_id}/power")
def power(instance_id: str, req: PowerReq, user=Depends(LEAD)):
    _require(user, [instance_id])
    try:
        jid = jobs.start_power([instance_id], req.action, user["username"])
    except Exception as e:  # noqa: BLE001
        _fail("电源操作失败", e)
    return {"ok": True, "job_id": jid}


# ---------------- 桌面用户自助（只能对分配给自己的服务器开机、重启） ----------------
_MY_FIELDS = ["instance_id", "name", "state", "instance_type", "gpu", "region", "az", "public_ip",
              "dcv_url", "running_since"]
_MY_ACTIONS = {"start", "reboot"}


def _my_instances(username, use_cache=True):
    return [i for i in aws_service.list_instances(use_cache=use_cache) if i.get("portal_user") == username]


@app.get("/api/my/instances")
def my_instances(user=Depends(DESKTOP)):
    try:
        mine = _my_instances(user["username"])
        busy = store.running_jobs_for([i["instance_id"] for i in mine])
    except Exception as e:  # noqa: BLE001
        _fail("查询服务器失败", e)
    return {"instances": [{k: i.get(k) for k in _MY_FIELDS} | {"busy": i["instance_id"] in busy} for i in mine],
            "cognito": bool(cognito_auth), "generated_at": time.time()}


@app.post("/api/my/instances/{instance_id}/power")
def my_power(instance_id: str, req: PowerReq, user=Depends(DESKTOP)):
    if req.action not in _MY_ACTIONS:
        raise HTTPException(status_code=400, detail="桌面用户只能开机或重启")
    # 授权以 EC2 上的实时标签为准，避免缓存中刚被收回的分配仍然有效
    if not any(i["instance_id"] == instance_id for i in _my_instances(user["username"], use_cache=False)):
        raise HTTPException(status_code=403, detail="这台服务器没有分配给你")
    try:
        jid = jobs.start_power([instance_id], req.action, user["username"])
    except Exception as e:  # noqa: BLE001
        _fail("电源操作失败", e)
    return {"ok": True, "job_id": jid}


@app.get("/api/instances/{instance_id}/history")
def history(instance_id: str, days: int = 30, user=Depends(LEAD)):
    _require(user, [instance_id], live=False)
    try:
        return history_service.get_history(instance_id, days)
    except Exception as e:  # noqa: BLE001
        _fail("读取运行历史失败", e)


@app.post("/api/instances/{instance_id}/dcv/password")
def reset_dcv_password(instance_id: str, req: DcvPasswordReq, user=Depends(LEAD)):
    _require(user, [instance_id])
    if not aws_service.is_ssm_online(instance_id):
        raise HTTPException(status_code=409, detail="实例未运行或 SSM 未上线，无法重置密码（请先开机）")
    try:
        res = dcv_service.reset_password(instance_id, req.password, req.username)
    except Exception as e:  # noqa: BLE001
        _fail("重置失败", e)
    if not res["ok"]:
        raise HTTPException(status_code=500, detail=f"重置失败: {res['error']}")
    _audit(instance_id, "reset_password", user, f"用户 {res['username']}")
    return {"ok": True, "username": res["username"]}


@app.get("/api/instances/{instance_id}/dcv/status")
def dcv_status(instance_id: str, user=Depends(LEAD)):
    _require(user, [instance_id], live=False)
    if not aws_service.is_ssm_online(instance_id):
        return {"online": False, "message": "实例未通过 SSM 上线（可能已关机或未装 SSM Agent）"}
    return {"online": True, **dcv_service.get_live_status(instance_id)}


@app.get("/api/instances/{instance_id}/dcv/permissions")
def get_perms(instance_id: str, user=Depends(LEAD)):
    _require(user, [instance_id], live=False)
    spec = db.get_permission_spec(instance_id) or dict(DEFAULT_SPEC)
    meta = db.get_meta(instance_id) or {}
    return {"spec": spec, "owner": meta.get("owner")}


@app.post("/api/instances/{instance_id}/dcv/permissions")
def set_perms(instance_id: str, req: PermReq, user=Depends(LEAD)):
    _require(user, [instance_id])
    if store.running_jobs_for([instance_id]):
        raise HTTPException(status_code=409, detail="该服务器有未完成的任务，请稍后再试")
    if not aws_service.is_ssm_online(instance_id):
        raise HTTPException(status_code=409, detail="实例未通过 SSM 上线，无法下发权限（请先开机）")
    try:
        result = dcv_service.apply_permissions(instance_id, req.spec, req.owner)
    except Exception as e:  # noqa: BLE001
        _fail("下发权限失败", e)
    if not result["ok"]:
        raise HTTPException(status_code=500, detail=f"下发失败: {result.get('error') or result.get('status')}")
    store.unbind_template(instance_id, user["username"])
    denied = [k for k, v in req.spec.items() if v != "allow"]
    _audit(instance_id, "permissions", user, "自定义权限，受限：" + ("、".join(denied) if denied else "无"))
    try:
        store.save_inspection(instance_id, inspect_service.inspect_many([instance_id])[instance_id])
    except Exception:  # noqa: BLE001
        log.exception("下发后巡检失败")
    return result


# ---------------- 批量任务 ----------------
@app.post("/api/jobs/power")
def job_power(req: BatchPowerReq, user=Depends(LEAD)):
    _require(user, req.instance_ids)
    try:
        return {"job_id": jobs.start_power(req.instance_ids, req.action, user["username"])}
    except Exception as e:  # noqa: BLE001
        _fail("创建任务失败", e)


@app.post("/api/jobs/migrate")
def job_migrate(req: MigrateReq, user=Depends(ADMIN)):
    if req.instance_type and req.instance_type not in config.ALLOWED_INSTANCE_TYPES:
        raise HTTPException(status_code=400, detail=f"不支持的机型：{req.instance_type}")
    insts = {i["instance_id"]: i for i in aws_service.list_instances(use_cache=False)}
    running = [insts[i]["name"] or i for i in req.instance_ids if i in insts and insts[i]["state"] != "stopped"]
    if running:
        raise HTTPException(status_code=400, detail=f"迁移前请先关机：{'、'.join(running)}")
    try:
        return {"job_id": jobs.start_migrate(req.instance_ids, user["username"], req.target_zone, req.instance_type,
                                             req.delete_old, req.keep_stopped)}
    except Exception as e:  # noqa: BLE001
        _fail("创建迁移任务失败", e)


class TerminateReq(BatchReq):
    backup: bool = False
    force_connected: bool = False   # 有用户正在连接时仍然删除


@app.post("/api/jobs/terminate")
def job_terminate(req: TerminateReq, user=Depends(ADMIN)):
    """删除服务器（终止实例，不可恢复）。正在连接的服务器默认拒绝，需显式确认。"""
    if not req.instance_ids:
        raise HTTPException(status_code=400, detail="请至少选择一台服务器")
    insts = {i["instance_id"]: i for i in aws_service.list_instances(use_cache=False)}
    insps = store.all_inspections()
    missing = [i for i in req.instance_ids if i not in insts]
    if missing:
        raise HTTPException(status_code=400, detail=f"以下服务器不存在或未纳管：{'、'.join(missing)}")
    connected = [insts[i]["name"] or i for i in req.instance_ids
                 if insts[i]["state"] == "running" and ((insps.get(i) or {}).get("connections") or 0) > 0]
    if connected and not req.force_connected:
        raise HTTPException(status_code=409, detail=f"以下服务器有用户正在连接：{'、'.join(connected)}。确认要中断并删除时请勾选「仍然删除」")
    try:
        jid = jobs.start_terminate(req.instance_ids, user["username"], req.backup)
    except Exception as e:  # noqa: BLE001
        _fail("创建删除任务失败", e)
    _audit("-", "terminate", user, f"删除服务器 {len(req.instance_ids)} 台：{'、'.join(insts[i]['name'] or i for i in req.instance_ids)}"
           + ("（先备份）" if req.backup else "（不备份）") + (f"；其中 {len(connected)} 台有用户连接" if connected else ""))
    return {"job_id": jid}


@app.post("/api/jobs/apply-template")
def job_apply(req: BatchTemplateReq, user=Depends(LEAD)):
    _require(user, req.instance_ids)
    try:
        return {"job_id": jobs.start_apply_template(req.instance_ids, req.template_id, user["username"], req.owner)}
    except Exception as e:  # noqa: BLE001
        _fail("创建任务失败", e)


@app.post("/api/jobs/inspect")
def job_inspect(req: BatchReq, user=Depends(LEAD)):
    _require(user, req.instance_ids)
    try:
        return {"job_id": jobs.start_inspect(req.instance_ids, user["username"])}
    except Exception as e:  # noqa: BLE001
        _fail("创建任务失败", e)


@app.get("/api/jobs")
def list_jobs(limit: int = 50, user=Depends(LEAD)):
    items = store.list_jobs(min(max(limit, 1), 200))
    if _projects(user) is not None:
        # 负责人只看到全部服务器都在自己项目内的任务
        mine = {i["instance_id"] for i in _scoped_instances(user)}
        ids = store.job_instance_ids([j["id"] for j in items])
        items = [j for j in items if ids.get(j["id"]) and ids[j["id"]] <= mine]
    return {"jobs": items}


@app.get("/api/jobs/{job_id}")
def get_job(job_id: int, user=Depends(LEAD)):
    j = store.get_job(job_id)
    if not j:
        raise HTTPException(status_code=404, detail="任务不存在")
    if _projects(user) is not None:
        mine = {i["instance_id"] for i in _scoped_instances(user)}
        if not {x["instance_id"] for x in j["items"]} <= mine:
            raise HTTPException(status_code=404, detail="任务不存在")
    return j


# ---------------- 权限模板 ----------------
def _clean_spec(spec):
    bad = [k for k, v in spec.items() if k not in ALL_FEATURE_KEYS or v not in ("allow", "disallow", "deny")]
    if bad:
        raise HTTPException(status_code=400, detail=f"非法的权限项：{', '.join(bad)}")
    return {k: spec.get(k, "allow") for k in ALL_FEATURE_KEYS}


@app.get("/api/templates")
def list_templates(_=Depends(LEAD)):
    return {"templates": store.list_templates()}


@app.post("/api/templates")
def create_template(req: TemplateReq, user=Depends(ADMIN)):
    if not req.name.strip():
        raise HTTPException(status_code=400, detail="模板名称不能为空")
    try:
        tid = store.create_template(req.name.strip(), req.description, req.level, _clean_spec(req.spec), user["username"])
    except Exception as e:  # noqa: BLE001
        _fail("创建模板失败", e, 400)
    _audit("-", "template", user, f"创建模板「{req.name.strip()}」")
    return store.get_template(tid)


@app.put("/api/templates/{tid}")
def update_template(tid: int, req: TemplateReq, user=Depends(ADMIN)):
    old = store.get_template(tid)
    if not old:
        raise HTTPException(status_code=404, detail="模板不存在")
    store.update_template(tid, req.name.strip() or old["name"], req.description, req.level, _clean_spec(req.spec), user["username"])
    new = store.get_template(tid)
    changed = [k for k in ALL_FEATURE_KEYS if old["spec"].get(k) != new["spec"].get(k)]
    _audit("-", "template", user, f"修改模板「{new['name']}」至 v{new['version']}，变更项：{'、'.join(changed) or '仅描述'}")
    return new


@app.delete("/api/templates/{tid}")
def delete_template(tid: int, user=Depends(ADMIN)):
    t = store.get_template(tid)
    if not t:
        raise HTTPException(status_code=404, detail="模板不存在")
    if t["builtin"]:
        raise HTTPException(status_code=400, detail="内置模板不能删除，可复制后修改")
    store.delete_template(tid)
    _audit("-", "template", user, f"删除模板「{t['name']}」（{t['instance_count']} 台服务器转为自定义权限）")
    return {"ok": True}


# ---------------- 可用区（创建服务器时选择） ----------------
@app.get("/api/zones")
def zones(region: str = "", instance_type: str = "", _=Depends(LEAD)):
    region = region or config.HOME_REGION
    if region not in config.REGIONS:
        raise HTTPException(status_code=400, detail=f"{region} 不是平台管理的区域")
    try:
        return {"region": region, "zones": network_service.zones(region, instance_type or None)}
    except Exception as e:  # noqa: BLE001
        _fail("读取可用区失败", e)


@app.post("/api/instances/{instance_id}/type")
def change_type(instance_id: str, req: ChangeTypeReq, user=Depends(LEAD)):
    _require(user, [instance_id])
    if store.running_jobs_for([instance_id]):
        raise HTTPException(status_code=409, detail="该服务器有未完成的任务，请稍后再试")
    try:
        old = aws_service.change_instance_type(instance_id, req.instance_type)
    except Exception as e:  # noqa: BLE001
        _fail("修改机型失败", e, 400)
    _audit(instance_id, "change_type", user, f"机型 {old} → {req.instance_type}")
    return {"ok": True, "old": old}


# ---------------- 快照 (AMI) ----------------
@app.get("/api/images")
def list_images(_=Depends(LEAD)):
    try:
        return {"images": aws_service.list_images(), "allowed_types": aws_service.allowed_types_with_specs()}
    except Exception as e:  # noqa: BLE001
        _fail("读取快照失败", e)


@app.post("/api/instances/{instance_id}/snapshot")
def create_snapshot(instance_id: str, req: SnapshotReq, user=Depends(LEAD)):
    _require(user, [instance_id])
    try:
        image_id = aws_service.create_image(instance_id, req.name, req.description or "")
    except Exception as e:  # noqa: BLE001
        _fail("创建快照失败", e)
    _audit(instance_id, "snapshot", user, f"{req.name}（{image_id}）")
    return {"ok": True, "image_id": image_id}


@app.post("/api/images/{image_id}/launch")
def launch_image(image_id: str, req: LaunchReq, user=Depends(LEAD)):
    if not 1 <= req.count <= config.MAX_LAUNCH_COUNT:
        raise HTTPException(status_code=400, detail=f"数量需在 1–{config.MAX_LAUNCH_COUNT} 之间")
    if not req.name.strip():
        raise HTTPException(status_code=400, detail="名称不能为空")
    if req.instance_type not in config.ALLOWED_INSTANCE_TYPES:
        raise HTTPException(status_code=400, detail=f"只支持以下机型：{'、'.join(config.ALLOWED_INSTANCE_TYPES)}")
    project = (req.project or "").strip()
    _require_project(user, project)
    tpl = store.get_template(req.template_id) if req.template_id else None
    if req.template_id and not tpl:
        raise HTTPException(status_code=400, detail="模板不存在")
    region = aws_service.image_region(image_id)
    subs = network_service.launch_subnets(region)
    if not subs:
        raise HTTPException(status_code=400, detail=f"{region} 尚未完成网络设置，请先在「系统设置」中配置该区域")
    if req.zone not in ("auto", "spread"):
        if req.zone not in subs:
            raise HTTPException(status_code=400, detail=f"可用区 {req.zone} 没有可用于创建服务器的公有子网")
        order = [req.zone]
    else:
        try:
            off = network_service.offerings(config.ALLOWED_INSTANCE_TYPES, region)
            order = [az for az in sorted(subs) if (az, req.instance_type) in off]
        except Exception:  # noqa: BLE001
            log.exception("读取机型供应失败，按子网顺序尝试")
            order = sorted(subs)
        if not order:
            raise HTTPException(status_code=400, detail=f"{region} 已配置的可用区都不提供 {req.instance_type}")
    if req.zone == "spread" and len(order) > 1:
        plan = [[subs[order[(n + k) % len(order)]] for k in range(len(order))] for n in range(req.count)]
    else:
        plan = [[subs[a] for a in order]] * req.count  # 依次尝试，某个可用区没有容量自动换下一个
    try:
        ids, placed, errs = aws_service.launch_from_image(
            image_id, req.instance_type, req.name.strip(),
            {"project": project, "assignee": req.assignee, "department": req.department,
             "pending_template": str(tpl["id"]) if tpl else ""}, req.count, plan, region=region)
    except Exception as e:  # noqa: BLE001
        if aws_service.is_capacity_error(e):
            raise HTTPException(status_code=409, detail=f"创建失败：{'、'.join(order)} 均暂无 {req.instance_type} 容量。"
                                                        "可改用「持续创建直至凑满」，或稍后重试")
        _fail("创建失败", e, 400)
    for iid in ids:
        _audit(iid, "launch", user, f"来自快照 {image_id}（{region}），机型 {req.instance_type}，可用区 {placed[ids.index(iid)]}"
               + (f"，项目 {project}" if project else "")
               + (f"，开机后自动应用模板「{tpl['name']}」" if tpl else ""))
    from collections import Counter
    return {"ok": True, "instance_ids": ids, "region": region, "zones": dict(Counter(placed)), "requested": req.count,
            "warning": (f"仅创建成功 {len(ids)}/{req.count} 台，其余因容量不足失败" if len(ids) < req.count else "")}


class HuntReq(BaseModel):
    instance_type: str
    name: str
    target: int
    zones: List[str] = []          # 空 = 该区域全部可用区
    interval_sec: int = 15
    max_hours: float = 0           # 0 = 不限时，直到创建满或手动停止
    project: Optional[str] = ""
    assignee: Optional[str] = ""
    department: Optional[str] = ""
    template_id: Optional[int] = None


@app.post("/api/images/{image_id}/hunt")
def start_hunt(image_id: str, req: HuntReq, user=Depends(LEAD)):
    """持续创建：固定机型，循环调用创建接口，直到达到目标台数。"""
    project = (req.project or "").strip()
    _require_project(user, project)
    tpl = store.get_template(req.template_id) if req.template_id else None
    if req.template_id and not tpl:
        raise HTTPException(status_code=400, detail="模板不存在")
    if req.max_hours < 0:
        raise HTTPException(status_code=400, detail="截止时长不能为负数")
    try:
        hid = hunt_service.start(
            image_id, req.instance_type, req.target, req.name, user["username"],
            zones=req.zones, interval_sec=req.interval_sec, max_hours=req.max_hours,
            mgmt={"project": project, "assignee": req.assignee if req.target == 1 else "", "department": req.department,
                  "pending_template": str(tpl["id"]) if tpl else ""},
            template_id=tpl["id"] if tpl else None)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:  # noqa: BLE001
        _fail("启动持续创建失败", e, 400)
    _audit("-", "hunt", user, f"持续创建任务 #{hid}：快照 {image_id}，{req.target} 台 {req.instance_type}，"
           f"可用区 {'、'.join(req.zones) or '全部'}，间隔 {req.interval_sec} 秒" + (f"，项目 {project}" if project else "")
           + (f"，最长 {req.max_hours:g} 小时" if req.max_hours else "，不限时"))
    return {"ok": True, "hunt_id": hid}


def _hunt_project(h):
    return ((h.get("params") or {}).get("mgmt") or {}).get("project") or ""


def _hunt_visible(user, h):
    projects = _projects(user)
    return projects is None or _hunt_project(h) in projects


@app.get("/api/hunts")
def list_hunts(limit: int = 30, user=Depends(LEAD)):
    return {"hunts": [h for h in hunt_service.list_hunts(min(max(limit, 1), 200)) if _hunt_visible(user, h)]}


@app.get("/api/hunts/{hid}")
def get_hunt(hid: int, user=Depends(LEAD)):
    h = hunt_service.get(hid)
    if not h or not _hunt_visible(user, h):
        raise HTTPException(status_code=404, detail="任务不存在")
    return h


@app.post("/api/hunts/{hid}/stop")
def stop_hunt(hid: int, user=Depends(LEAD)):
    h = hunt_service.get(hid)
    if not h or not _hunt_visible(user, h):
        raise HTTPException(status_code=404, detail="任务不存在")
    try:
        h = hunt_service.stop(hid)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    _audit("-", "hunt", user, f"停止持续创建任务 #{hid}（已创建 {h['count']}/{h['target']} 台）")
    return {"ok": True}


@app.delete("/api/images/{image_id}")
def delete_image(image_id: str, region: str = "", user=Depends(ADMIN)):
    region = region or aws_service.image_region(image_id)
    try:
        aws_service.delete_image(image_id, region)
    except Exception as e:  # noqa: BLE001
        _fail("删除失败", e, 400)
    _audit("-", "snapshot", user, f"删除快照 {image_id}（{region}）")
    return {"ok": True}


class CopyImageReq(BaseModel):
    regions: List[str]


@app.post("/api/images/{image_id}/copy")
def copy_image(image_id: str, req: CopyImageReq, user=Depends(ADMIN)):
    """把快照复制到其他管理区域，用于在那里批量创建相同环境的服务器。"""
    src = aws_service.image_region(image_id)
    out, errs = [], []
    for r in dict.fromkeys(req.regions):
        try:
            new = aws_service.copy_image(image_id, src, r)
            out.append({"region": r, "image_id": new})
            _audit("-", "snapshot", user, f"复制快照 {image_id}（{src}）到 {r}：{new}")
        except Exception as e:  # noqa: BLE001
            errs.append(f"{r}：{e}")
    if not out and errs:
        raise HTTPException(status_code=400, detail="；".join(errs))
    return {"ok": True, "copies": out, "errors": errs}


# ---------------- 用户与角色（Cognito） ----------------
def _cog():
    if not cognito_auth:
        raise HTTPException(status_code=400, detail="未启用 Cognito 用户管理")
    return cognito_auth


def _guard_last_admin(username, losing_admin: bool):
    if losing_admin and _cog().count_admins() <= 1:
        raise HTTPException(status_code=400, detail="至少需要保留一名启用状态的管理员")


def _find_user(username):
    cur = next((u for u in _cog().list_users() if u["username"] == username), None)
    if not cur:
        raise HTTPException(status_code=404, detail="用户不存在")
    return cur


@app.get("/api/users")
def list_users(user=Depends(LEAD)):
    """管理员：全部用户；项目负责人：只看到桌面用户，以及其中分配到自己项目服务器的情况。"""
    try:
        users = _cog().list_users()
        visible = {i["instance_id"] for i in _scoped_instances(user)}
        assigned = {}
        for i in aws_service.list_instances():
            if i.get("portal_user") and i["instance_id"] in visible:
                assigned.setdefault(i["portal_user"], []).append({"instance_id": i["instance_id"], "name": i["name"], "project": i.get("project", "")})
        leads = store.all_lead_projects() if user["role"] == "admin" and any(u["role"] == "lead" for u in users) else {}
        if user["role"] != "admin":
            users = [{k: u[k] for k in ("username", "role", "enabled", "status")} for u in users if u["role"] == "desktop"]
        for u in users:
            u["instances"] = assigned.get(u["username"], [])
            if u["role"] == "lead":
                u["projects"] = leads.get(u["username"], [])
        return {"users": users, "roles": [{"key": k, "name": ROLE_ZH[k]} for k in ROLE_RANK]}
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001
        _fail("读取用户失败", e)


class UserInstancesReq(BaseModel):
    instance_ids: List[str]


class UserProjectsReq(BaseModel):
    projects: List[str]


def _assign_instances(username, instance_ids, within=None):
    """把服务器分配给用户（标签 dcv:user）：列表中的设为该用户，原先属于该用户但不在列表中的收回。

    within：只在这些服务器范围内调整（项目负责人只能动自己项目的服务器）；None 表示不限。
    一台服务器只分配给一个用户；已分配给他人的会改为该用户。返回 (新增, 收回, 实例表)。
    """
    insts = {i["instance_id"]: i for i in aws_service.list_instances(use_cache=False)}
    scope = set(insts) if within is None else set(within)
    unknown = [x for x in instance_ids if x not in insts or x not in scope]
    if unknown:
        raise HTTPException(status_code=403 if within is not None else 400,
                            detail=f"不是你可管理的服务器：{'、'.join(unknown)}")
    want = set(instance_ids)
    add = [x for x in want if insts[x].get("portal_user") != username]
    drop = [x for x, i in insts.items() if x in scope and i.get("portal_user") == username and x not in want]
    if add:
        aws_service.set_mgmt_tags(add, {"portal_user": username})
    if drop:
        aws_service.set_mgmt_tags(drop, {"portal_user": ""})
    return add, drop, insts


@app.put("/api/users/{username}/instances")
def set_user_instances(username: str, req: UserInstancesReq, user=Depends(LEAD)):
    """给桌面用户分配服务器。负责人只能分配/收回自己项目内的服务器。"""
    try:
        cur = _find_user(username)
        if cur["role"] != "desktop":
            raise HTTPException(status_code=400, detail="只能给桌面用户分配服务器")
        within = None if user["role"] == "admin" else [i["instance_id"] for i in _scoped_instances(user, use_cache=False)]
        add, drop, insts = _assign_instances(username, list(dict.fromkeys(req.instance_ids)), within)
    except Exception as e:  # noqa: BLE001
        _fail("分配服务器失败", e, 400)
    for iid in add:
        prev = insts[iid].get("portal_user")
        _audit(iid, "assign", user, f"分配给用户 {username}" + (f"（原属 {prev}）" if prev else ""))
    for iid in drop:
        _audit(iid, "assign", user, f"从用户 {username} 收回")
    return {"ok": True, "added": len(add), "removed": len(drop)}


@app.put("/api/users/{username}/projects")
def set_user_projects(username: str, req: UserProjectsReq, user=Depends(ADMIN)):
    """设置项目负责人负责的项目（项目 = 服务器标签 dcv:project 的值）。"""
    try:
        cur = _find_user(username)
        if cur["role"] != "lead":
            raise HTTPException(status_code=400, detail="只能给项目负责人分配项目")
        projects = store.set_lead_projects(username, req.projects, user["username"])
    except Exception as e:  # noqa: BLE001
        _fail("设置负责项目失败", e, 400)
    _audit("-", "user", user, f"项目负责人 {username} 负责项目：{'、'.join(projects) or '（无）'}")
    return {"ok": True, "projects": projects}


@app.post("/api/users")
def create_user(req: UserReq, user=Depends(ADMIN)):
    if req.role not in ROLE_RANK:
        raise HTTPException(status_code=400, detail="角色不合法")
    try:
        res = _cog().create_user(req.username.strip(), req.password, req.email or "", req.role)
    except Exception as e:  # noqa: BLE001
        _fail("创建用户失败", e, 400)
    _audit("-", "user", user, f"创建用户 {req.username.strip()}（{ROLE_ZH[req.role]}）")
    return res


@app.put("/api/users/{username}/role")
def set_user_role(username: str, req: UserRoleReq, user=Depends(ADMIN)):
    if req.role not in ROLE_RANK:
        raise HTTPException(status_code=400, detail="角色不合法")
    if username == user["username"] and req.role != "admin":
        raise HTTPException(status_code=400, detail="不能降低自己的角色")
    try:
        cur = _find_user(username)
        _guard_last_admin(username, cur["role"] == "admin" and req.role != "admin" and cur["enabled"])
        _cog().set_role(username, req.role)
        if req.role != "lead":
            store.delete_lead(username)
    except Exception as e:  # noqa: BLE001
        _fail("修改角色失败", e, 400)
    _audit("-", "user", user, f"用户 {username} 角色改为 {ROLE_ZH[req.role]}（重新登录后生效）")
    return {"ok": True}


@app.post("/api/users/{username}/password")
def reset_user_password(username: str, req: UserPasswordReq, user=Depends(ADMIN)):
    try:
        _cog().set_password(username, req.password)
    except Exception as e:  # noqa: BLE001
        _fail("重置口令失败", e, 400)
    _audit("-", "user", user, f"重置用户 {username} 的登录密码")
    return {"ok": True}


@app.post("/api/users/{username}/enabled")
def enable_user(username: str, req: UserEnableReq, user=Depends(ADMIN)):
    if username == user["username"] and not req.enabled:
        raise HTTPException(status_code=400, detail="不能禁用自己")
    try:
        if not req.enabled:
            cur = next((u for u in _cog().list_users() if u["username"] == username), None)
            _guard_last_admin(username, bool(cur and cur["role"] == "admin" and cur["enabled"]))
        _cog().set_enabled(username, req.enabled)
    except Exception as e:  # noqa: BLE001
        _fail("操作失败", e, 400)
    _audit("-", "user", user, f"{'启用' if req.enabled else '禁用'}用户 {username}")
    return {"ok": True}


@app.delete("/api/users/{username}")
def delete_user(username: str, user=Depends(ADMIN)):
    if username == user["username"]:
        raise HTTPException(status_code=400, detail="不能删除自己")
    try:
        cur = next((u for u in _cog().list_users() if u["username"] == username), None)
        _guard_last_admin(username, bool(cur and cur["role"] == "admin" and cur["enabled"]))
        _cog().delete_user(username)
        store.delete_lead(username)
    except Exception as e:  # noqa: BLE001
        _fail("删除用户失败", e, 400)
    try:
        _, dropped, _ = _assign_instances(username, [])
        extra = f"，收回 {len(dropped)} 台服务器" if dropped else ""
    except Exception as e:  # noqa: BLE001
        log.exception("收回用户 %s 的服务器失败", username)
        extra = f"；收回其服务器失败（{e}），请在服务器上清除标签 dcv:user"
    _audit("-", "user", user, f"删除用户 {username}{extra}")
    return {"ok": True}


# ---------------- 审计 ----------------
@app.get("/api/audit")
def audit(q: str = "", action: str = "", operator: str = "", days: int = 30,
          limit: int = 100, offset: int = 0, user=Depends(LEAD)):
    """负责人只看到自己项目服务器的记录和自己的操作。"""
    since = time.time() - max(1, min(days, 3650)) * 86400
    scope = None if _projects(user) is None else {"instance_ids": [i["instance_id"] for i in _scoped_instances(user)],
                                                   "operator": user["username"]}
    res = store.query_audit(q.strip(), action, operator, since, min(max(limit, 1), 500), max(offset, 0), scope)
    names = {i["instance_id"]: i["name"] for i in aws_service.list_instances()}
    for it in res["items"]:
        it["instance_name"] = names.get(it["instance_id"], "")
    return res


# ---------------- 前端 ----------------
@app.get("/")
def index():
    return FileResponse(os.path.join(FRONTEND_DIR, "index.html"))


@app.get("/health")
def health():
    return {"ok": True}


# ---------------- 初始化设置（管理员） ----------------
class SetupPlan(BaseModel):
    region: str
    network: Dict
    security_group: Dict
    access: Dict
    allowed_types: List[str]
    inspect_interval_min: Optional[int] = None
    idle_hours: Optional[float] = None
    volume_gb: Optional[int] = None
    deploy: bool = True
    home_region: Optional[str] = None


class RegionReq(BaseModel):
    region: str


class KeyReq(BaseModel):
    region: str
    name: str


@app.get("/api/setup/status")
def setup_status(_=Depends(ADMIN)):
    import setup_service
    try:
        regions = setup_service.check_all()
        home = config.HOME_REGION
        return {"identity": setup_service.identity(), "global": setup_service.global_settings(), "home_region": home,
                "regions": [{"region": r, **regions[r]} for r in config.REGIONS],
                # 兼容：主区域
                "plan": regions[home]["plan"], "checks": regions[home]["checks"]}
    except Exception as e:  # noqa: BLE001
        _fail("读取设置失败", e)


@app.get("/api/setup/regions")
def setup_regions(_=Depends(ADMIN)):
    import setup_service
    return {"regions": setup_service.regions()}


@app.get("/api/setup/network")
def setup_network(region: str, vpc_id: str = "", _=Depends(ADMIN)):
    import setup_service
    try:
        return setup_service.network(region, vpc_id or None)
    except Exception as e:  # noqa: BLE001
        _fail("读取网络失败", e, 400)


@app.get("/api/setup/access")
def setup_access(region: str, _=Depends(ADMIN)):
    import setup_service
    try:
        return setup_service.access(region)
    except Exception as e:  # noqa: BLE001
        _fail("读取角色与密钥失败", e, 400)


@app.post("/api/setup/key")
def setup_key(req: KeyReq, user=Depends(ADMIN)):
    import setup_service, re as _re
    if not _re.fullmatch(r"[A-Za-z0-9._-]{1,128}", req.name):
        raise HTTPException(status_code=400, detail="密钥名称只能包含字母、数字和 . _ -")
    try:
        pem = setup_service.create_key(req.region, req.name)
    except Exception as e:  # noqa: BLE001
        _fail("创建密钥对失败", e, 400)
    _audit("-", "setup", user, f"在 {req.region} 新建密钥对 {req.name}")
    return {"name": req.name, "private_key": pem}


@app.post("/api/setup/check")
def setup_check(req: SetupPlan, _=Depends(ADMIN)):
    """预检：只对选择「已有资源」的部分做检查；新建的部分在执行时创建。"""
    import setup_service
    errs = setup_service.validate(req.dict())
    plan = {"region": req.region, "vpc_id": req.network.get("vpc_id", ""), "subnet_ids": req.network.get("subnet_ids", []),
            "security_group_id": req.security_group.get("id", ""), "instance_profile": req.access.get("profile", ""),
            "instance_role": req.access.get("role", ""), "key_name": req.access.get("key_name", "")}
    checks = []
    try:
        checks = setup_service.check(plan)
    except Exception as e:  # noqa: BLE001
        errs.append(f"检查失败：{e}")
    skip = set()
    if req.network.get("mode") == "create":
        skip |= {"subnets"}
    if req.security_group.get("mode") == "create":
        skip |= {"sg"}
    if req.access.get("profile_mode") == "create":
        skip |= {"profile"}
    if req.deploy:
        skip |= {"history"}
    skip |= {"license"}  # 执行时自动为所有管理区域授权
    for x in checks:
        if x["key"] in skip:
            x.update(status="pending", detail="将在执行时创建或更新")
        if x["key"] == "profile" and x["status"] == "error" and "不一致" in x["detail"]:
            x.update(status="ok")  # 预检时角色名取自所选配置文件
    return {"errors": errs, "checks": checks}


@app.post("/api/setup/apply")
def setup_apply(req: SetupPlan, user=Depends(ADMIN)):
    import setup_service
    errs = setup_service.validate(req.dict())
    if errs:
        raise HTTPException(status_code=400, detail="；".join(errs))
    if any(t["status"] == "running" for t in setup_service.TASKS.values()):
        raise HTTPException(status_code=409, detail="已有初始化任务在执行")
    if store.running_jobs_for([i["instance_id"] for i in aws_service.list_instances()]):
        raise HTTPException(status_code=409, detail="有批量任务正在执行，请等待完成后再修改设置（平台需要重启）")
    tid = setup_service.apply(req.dict(), user["username"])
    _audit("-", "setup", user, f"{'更新' if req.region in config.REGIONS else '新增管理'}区域 {req.region}，网络{'新建' if req.network.get('mode') == 'create' else '已有 ' + req.network.get('vpc_id', '')}，"
           f"安全组{'新建' if req.security_group.get('mode') == 'create' else '已有 ' + req.security_group.get('id', '')}")
    return {"task_id": tid}


@app.get("/api/setup/tasks/{tid}")
def setup_task(tid: str, _=Depends(ADMIN)):
    import setup_service
    t = setup_service.TASKS.get(tid)
    if not t:
        raise HTTPException(status_code=404, detail="任务不存在（平台可能已重启，请刷新设置页查看结果）")
    return t


@app.post("/api/setup/regions/remove")
def setup_remove_region(req: RegionReq, user=Depends(ADMIN)):
    import setup_service
    n = sum(1 for i in aws_service.list_instances() if i.get("region") == req.region)
    if store.running_jobs_for([i["instance_id"] for i in aws_service.list_instances()]):
        raise HTTPException(status_code=409, detail="有批量任务正在执行，请等待完成后再修改设置（平台需要重启）")
    try:
        home = setup_service.remove_region(req.region, user["username"])
    except Exception as e:  # noqa: BLE001
        _fail("移除区域失败", e, 400)
    _audit("-", "setup", user, f"移除管理区域 {req.region}（该区域 {n} 台服务器不再显示，AWS 资源未删除）；主区域 {home}")
    return {"ok": True, "home_region": home, "restart": True}


@app.post("/api/setup/regions/home")
def setup_home_region(req: RegionReq, user=Depends(ADMIN)):
    import setup_service
    try:
        setup_service.set_home(req.region, user["username"])
    except Exception as e:  # noqa: BLE001
        _fail("设置主区域失败", e, 400)
    _audit("-", "setup", user, f"主区域改为 {req.region}")
    return {"ok": True, "restart": True}


@app.get("/api/prices")
def get_prices(refresh: bool = False, region: str = "", _=Depends(LEAD)):
    """各管理区域（或指定区域，用于新增区域向导）支持机型的按需单价（美元/小时，Windows）。"""
    import pricing_service
    regs = [region] if region else None
    try:
        if refresh:
            for r in regs or config.REGIONS:
                pricing_service.refresh(r, list(config.SUPPORTED_TYPES))
        return pricing_service.all_regions(wait=bool(region), regions=regs)
    except Exception as e:  # noqa: BLE001
        _fail("读取价格失败", e)
