#!/usr/bin/env bash
# 在已有 Linux 服务器上安装 / 更新 DCV 管理平台精简版（由 deploy-existing.sh 通过 SSM 以 root 执行，也可手工执行）。
#
# 必需环境变量：
#   APP_DIR      解压后的代码目录（含 backend/ frontend/ requirements.txt）
#   APP_PORT     监听端口（只应对 CloudFront 开放）
#   AWS_REGION   平台所在区域
#   COGNITO_USER_POOL_ID / COGNITO_CLIENT_ID
#
# 安装位置（与服务器上的其他软件隔离）：
#   /opt/dcv-lite/{app,venv}   代码与 Python 虚拟环境
#   /var/lib/dcv-lite          数据（SQLite、设置），仅服务账号可读写
#   /etc/dcv-lite/env          环境变量
#   dcv-lite.service           systemd 服务，以系统用户 dcvlite 运行
# 重复执行即更新代码，数据保留。
set -euo pipefail
: "${APP_DIR:?}" "${APP_PORT:?}" "${AWS_REGION:?}" "${COGNITO_USER_POOL_ID:?}" "${COGNITO_CLIENT_ID:?}"
[ "$(id -u)" = 0 ] || { echo "需要以 root 执行"; exit 1; }
[ -f "${APP_DIR}/requirements.txt" ] || { echo "代码目录不正确：${APP_DIR}"; exit 1; }

log() { echo "[install] $*"; }

# ---- 端口检查：已被其他程序占用则停止（本服务自身占用时视为更新）
if command -v ss >/dev/null 2>&1; then
  OWNER=$(ss -ltnpH "sport = :${APP_PORT}" 2>/dev/null | head -1 || true)
  if [ -n "${OWNER}" ] && ! systemctl is-active --quiet dcv-lite; then
    echo "端口 ${APP_PORT} 已被占用：${OWNER}"; echo "请用 --port 换一个端口"; exit 3
  fi
fi

# ---- Python 3.9+（优先使用已有版本，没有则按发行版安装）
find_py() {
  for p in python3.12 python3.11 python3.10 python3.9 python3; do
    if command -v "$p" >/dev/null 2>&1 && "$p" -c 'import sys,venv; sys.exit(0 if sys.version_info >= (3, 9) else 1)' 2>/dev/null; then
      command -v "$p"; return 0
    fi
  done
  return 1
}
PY=$(find_py || true)
if [ -z "${PY}" ]; then
  log "未找到 Python 3.9+，开始安装"
  if command -v dnf >/dev/null 2>&1; then dnf install -y python3.11 python3.11-pip
  elif command -v yum >/dev/null 2>&1; then yum install -y python3.11 || { amazon-linux-extras enable python3.8 >/dev/null 2>&1 || true; yum install -y python3.11 python3.9 || true; }
  elif command -v apt-get >/dev/null 2>&1; then DEBIAN_FRONTEND=noninteractive apt-get update -y && DEBIAN_FRONTEND=noninteractive apt-get install -y python3 python3-venv
  else echo "无法识别包管理器，请先手工安装 Python 3.9+"; exit 4; fi
  PY=$(find_py) || { echo "安装 Python 3.9+ 失败"; exit 4; }
fi
# Debian/Ubuntu 的 python3 默认不带 venv/ensurepip
if ! "${PY}" -c 'import ensurepip' 2>/dev/null && command -v apt-get >/dev/null 2>&1; then
  V=$("${PY}" -c 'import sys;print(f"{sys.version_info[0]}.{sys.version_info[1]}")')
  DEBIAN_FRONTEND=noninteractive apt-get install -y "python${V}-venv" || DEBIAN_FRONTEND=noninteractive apt-get install -y python3-venv
fi
log "Python：${PY}（$("${PY}" -V 2>&1)）"
command -v curl >/dev/null 2>&1 || { echo "需要 curl"; exit 4; }

# ---- 账号与目录
id dcvlite >/dev/null 2>&1 || useradd --system --home-dir /var/lib/dcv-lite --shell /sbin/nologin dcvlite 2>/dev/null \
  || useradd --system --home-dir /var/lib/dcv-lite --shell /usr/sbin/nologin dcvlite
install -d -o dcvlite -g dcvlite -m 700 /var/lib/dcv-lite
install -d -m 755 /opt/dcv-lite /etc/dcv-lite
umask 077
cat > /etc/dcv-lite/env <<EOF
AWS_REGION=${AWS_REGION}
AWS_DEFAULT_REGION=${AWS_REGION}
COGNITO_USER_POOL_ID=${COGNITO_USER_POOL_ID}
COGNITO_CLIENT_ID=${COGNITO_CLIENT_ID}
DCV_TAG_KEY=dcv
DCV_TAG_VALUE=true
DCV_DB_PATH=/var/lib/dcv-lite/data.db
DCV_SETTINGS_PATH=/var/lib/dcv-lite/settings.json
EOF
chmod 644 /etc/dcv-lite/env
umask 022

# ---- 代码与依赖（先装到新目录，成功后再切换，失败时原版本不受影响）
[ -x /opt/dcv-lite/venv/bin/python ] && /opt/dcv-lite/venv/bin/python -c 'import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)' \
  || { rm -rf /opt/dcv-lite/venv; "${PY}" -m venv /opt/dcv-lite/venv; }
/opt/dcv-lite/venv/bin/pip install --quiet --upgrade pip
/opt/dcv-lite/venv/bin/pip install --quiet -r "${APP_DIR}/requirements.txt"
rm -rf /opt/dcv-lite/app.new
mkdir -p /opt/dcv-lite/app.new
cp -a "${APP_DIR}/backend" "${APP_DIR}/frontend" "${APP_DIR}/requirements.txt" /opt/dcv-lite/app.new/
rm -rf /opt/dcv-lite/app.old
[ -d /opt/dcv-lite/app ] && mv /opt/dcv-lite/app /opt/dcv-lite/app.old
mv /opt/dcv-lite/app.new /opt/dcv-lite/app

# ---- systemd 服务
CAP=""
[ "${APP_PORT}" -lt 1024 ] && CAP="AmbientCapabilities=CAP_NET_BIND_SERVICE"
cat > /etc/systemd/system/dcv-lite.service <<EOF
[Unit]
Description=DCV lite platform
After=network-online.target
Wants=network-online.target
[Service]
User=dcvlite
EnvironmentFile=/etc/dcv-lite/env
WorkingDirectory=/opt/dcv-lite/app/backend
ExecStart=/opt/dcv-lite/venv/bin/uvicorn app:app --host 0.0.0.0 --port ${APP_PORT} --proxy-headers --forwarded-allow-ips=*
${CAP}
Restart=always
RestartSec=3
NoNewPrivileges=true
ProtectSystem=strict
ReadWritePaths=/var/lib/dcv-lite
ProtectHome=true
PrivateTmp=true
[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable dcv-lite >/dev/null 2>&1
systemctl restart dcv-lite
for i in $(seq 1 30); do
  if curl -fsS -o /dev/null "http://127.0.0.1:${APP_PORT}/health"; then
    log "服务已启动（端口 ${APP_PORT}）"; echo "INSTALL_OK"; exit 0
  fi
  sleep 2
done
echo "服务未能启动"; journalctl -u dcv-lite -n 60 --no-pager || true
if [ -d /opt/dcv-lite/app.old ]; then
  log "回退到上一个版本"; rm -rf /opt/dcv-lite/app && mv /opt/dcv-lite/app.old /opt/dcv-lite/app && systemctl restart dcv-lite || true
fi
exit 1
