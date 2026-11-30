"""全局配置。

优先级：控制台「系统设置」保存的 settings.json > 环境变量 > 默认值。
settings.json 只保存资源标识（区域、VPC、子网、安全组、角色等），不保存任何密钥。
修改后平台自动重启生效。
"""
import os
import json
import secrets

SETTINGS_PATH = os.getenv("DCV_SETTINGS_PATH", os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "settings.json"))


def load_settings():
    try:
        with open(SETTINGS_PATH, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


SETTINGS = load_settings()


def _get(key, env, default):
    if key in SETTINGS and SETTINGS[key] not in (None, "", []):
        return SETTINGS[key]
    return os.getenv(env, default) if env else default


# AWS 区域
AWS_REGION = _get("region", "AWS_REGION", "eu-central-1")
os.environ["AWS_REGION"] = AWS_REGION
os.environ["AWS_DEFAULT_REGION"] = AWS_REGION

# 纳管标签：给 EC2 实例打上该标签即被识别为 DCV 主机
DCV_TAG_KEY = os.getenv("DCV_TAG_KEY", "dcv")
DCV_TAG_VALUE = os.getenv("DCV_TAG_VALUE", "true")

# DCV 默认参数
DCV_PORT = int(os.getenv("DCV_PORT", "8443"))
# 默认会话属主（当无法从实例探测到时使用）
DCV_DEFAULT_OWNER = os.getenv("DCV_DEFAULT_OWNER", "dcvuser")
# DCV Server 可执行文件路径（Windows）
DCV_EXE = os.getenv("DCV_EXE", r"C:\Program Files\NICE\DCV\Server\bin\dcv.exe")
# 权限文件在实例上的存放路径
DCV_PERM_PATH = os.getenv("DCV_PERM_PATH", r"C:\dcv\console.perm")

# 管理界面登录口令（务必通过环境变量覆盖默认值）
ADMIN_PASSWORD = os.getenv("DCV_ADMIN_PASSWORD", "changeme")

# 数据库路径
DB_PATH = os.getenv("DCV_DB_PATH", os.path.join(os.path.dirname(os.path.dirname(__file__)), "data.db"))

# 会话签名密钥（进程级随机；重启后需重新登录）
SESSION_SECRET = os.getenv("DCV_SESSION_SECRET", secrets.token_hex(32))

# SSM 命令轮询超时（秒）
SSM_TIMEOUT = int(os.getenv("DCV_SSM_TIMEOUT", "60"))

# ---------------- 快照(AMI)与从快照启动实例 ----------------
# 平台创建的 AMI 会打上该标签，用于在"快照"列表中筛选
SNAPSHOT_TAG_KEY = os.getenv("DCV_SNAPSHOT_TAG_KEY", "dcv-snapshot")
SNAPSHOT_TAG_VALUE = os.getenv("DCV_SNAPSHOT_TAG_VALUE", "true")

# 从快照启动实例时的默认网络/角色/密钥（按环境覆盖）
# ---------------- 多区域 ----------------
# settings.json 的 regions：{区域: {vpc_id, subnet_ids, security_group_id, key_name}}，按区域保存网络与密钥；
# 实例角色、机型、巡检设置等为全局设置。旧版单区域设置（顶层 vpc_id/subnet_ids…）自动视为主区域的配置。
_REGION_KEYS = ("vpc_id", "subnet_ids", "security_group_id", "key_name")


def _regions_from(settings):
    regs = {r: dict(v) for r, v in (settings.get("regions") or {}).items()}
    if not regs:
        legacy = {k: settings[k] for k in _REGION_KEYS if settings.get(k)}
        regs[AWS_REGION] = legacy
    return regs


REGION_SETTINGS = _regions_from(SETTINGS)
# 主区域：平台默认区域（未指定区域的接口）；必须在已管理区域中
HOME_REGION = AWS_REGION if AWS_REGION in REGION_SETTINGS else next(iter(REGION_SETTINGS))
REGIONS = [HOME_REGION] + sorted(r for r in REGION_SETTINGS if r != HOME_REGION)
# 没有任何默认资源：全新部署时为空，需在「系统设置」中初始化（也可用环境变量预置）
_ENV_DEFAULTS = {"subnet_ids": [x for x in (os.getenv("DCV_LAUNCH_SUBNETS") or os.getenv("DCV_LAUNCH_SUBNET", "")).split(",") if x],
                 "security_group_id": os.getenv("DCV_LAUNCH_SG", ""),
                 "key_name": os.getenv("DCV_LAUNCH_KEY", ""), "vpc_id": ""}


def region_cfg(region):
    """某个区域的网络与密钥配置；主区域未保存的项回退到环境变量（兼容旧部署）。"""
    r = dict(REGION_SETTINGS.get(region) or {})
    if region == HOME_REGION:
        for k, v in _ENV_DEFAULTS.items():
            if not r.get(k):
                r[k] = v
    for k in _REGION_KEYS:
        r.setdefault(k, [] if k == "subnet_ids" else "")
    return r


def region_of_az(az):
    """可用区名 → 区域名（eu-central-1a → eu-central-1）。"""
    return az[:-1] if az and az[-1].isalpha() else az


# 兼容：主区域的配置（旧代码路径与单区域部署）
_home = region_cfg(HOME_REGION)
LAUNCH_SUBNETS = list((REGION_SETTINGS.get(HOME_REGION) or {}).get("subnet_ids") or [])
LAUNCH_SUBNET = _home["subnet_ids"][0] if _home["subnet_ids"] else ""
VPC_ID = _home["vpc_id"]
LAUNCH_SG = _home["security_group_id"]
LAUNCH_PROFILE = _get("instance_profile", "DCV_LAUNCH_PROFILE", "")
LAUNCH_KEY = _home["key_name"]
LAUNCH_VOLUME_GB = int(_get("volume_gb", "DCV_LAUNCH_VOLUME_GB", "60"))

# 允许的机型：本版本固定为这两种，不能在设置中扩展；平台从不自动更改服务器机型
SUPPORTED_TYPES = ["g6f.xlarge", "g6f.2xlarge"]
ALLOWED_INSTANCE_TYPES = [t for t in (SETTINGS.get("allowed_types") or SUPPORTED_TYPES) if t in SUPPORTED_TYPES] or list(SUPPORTED_TYPES)

# ---------------- 运行历史 ----------------
# EventBridge 规则 dcv-instance-state-change 将 EC2 状态变更写入该日志组
STATE_LOG_GROUP = os.getenv("DCV_STATE_LOG_GROUP", "/aws/events/dcv-instance-state")

# ---------------- 巡检 ----------------
# 后台自动巡检间隔（分钟）；0 表示关闭
INSPECT_INTERVAL_MIN = int(_get("inspect_interval_min", "DCV_INSPECT_INTERVAL_MIN", "10"))
# 运行中但无人连接超过该时长（小时）标记为"闲置"，用于提醒关机节省费用
IDLE_HOURS = float(_get("idle_hours", "DCV_IDLE_HOURS", "2"))
# 单次批量从快照创建实例的上限
MAX_LAUNCH_COUNT = int(os.getenv("DCV_MAX_LAUNCH_COUNT", "20"))
# 持续创建（抢机）任务的目标台数上限
MAX_HUNT_COUNT = int(os.getenv("DCV_MAX_HUNT_COUNT", "100"))

# ---------------- 用户管理：AWS Cognito ----------------
# 配置了 POOL 与 CLIENT 即启用 Cognito 认证；否则回退到简单口令认证
COGNITO_USER_POOL_ID = os.getenv("COGNITO_USER_POOL_ID", "")
COGNITO_CLIENT_ID = os.getenv("COGNITO_CLIENT_ID", "")
# 用户池所在区域由用户池 ID 前缀决定（与服务器所在区域无关，切换区域不影响登录）
COGNITO_REGION = os.getenv("COGNITO_REGION") or (COGNITO_USER_POOL_ID.split("_")[0] if "_" in COGNITO_USER_POOL_ID else AWS_REGION)


def cognito_enabled() -> bool:
    return bool(COGNITO_USER_POOL_ID and COGNITO_CLIENT_ID)

# ---------------- 服务器实例角色 ----------------
# 服务器实例角色名（其实例配置文件由 LAUNCH_PROFILE 指定）；DCV 授权读取策略附加到该角色
INSTANCE_ROLE_NAME = _get("instance_role", "DCV_INSTANCE_ROLE", "")
