#!/usr/bin/env bash
# 从已有服务器上卸载 DCV 管理平台精简版（deploy-existing.sh 部署的）
#
# 用法：
#   ./deploy/destroy-existing.sh --region eu-central-1 --instance i-0123456789abcdef0
# 选项：
#   --stack NAME   堆栈名（默认 dcv-lite-<实例 ID>）
#   --keep-data    保留服务器上的平台数据 /var/lib/dcv-lite（默认一并删除）
#   --yes          不询问确认
#
# 会做的事：停止并删除服务器上的 dcv-lite 服务、程序与系统用户 → 从主网卡移除平台安全组 →
# 删除堆栈（CloudFront、VPC 源站、Cognito 用户池、安全组、实例角色上的 dcv-lite-platform 内联策略）→ 删除部署包。
# 服务器本身、其实例角色和原有安全组都保留。平台在「系统设置」中创建的 DCV 资源（DCV 服务器、网络、dcv-* 角色）不删除。
set -euo pipefail
REGION=""; IID=""; STACK=""; KEEP=""; YES=""
while [ $# -gt 0 ]; do
  case "$1" in
    --region) REGION="$2"; shift 2;;
    --instance) IID="$2"; shift 2;;
    --stack) STACK="$2"; shift 2;;
    --keep-data) KEEP=1; shift;;
    --yes) YES=1; shift;;
    -h|--help) sed -n '2,14p' "$0"; exit 0;;
    *) echo "未知参数：$1"; exit 2;;
  esac
done
[ -n "${REGION}" ] && [ -n "${IID}" ] || { echo "必须指定 --region 和 --instance"; exit 2; }
STACK=${STACK:-dcv-lite-${IID}}
AWS="aws --region ${REGION}"
ACCOUNT=$(${AWS} sts get-caller-identity --query Account --output text)
BUCKET="dcv-lite-deploy-${ACCOUNT}-${REGION}"
${AWS} cloudformation describe-stacks --stack-name "${STACK}" >/dev/null 2>&1 || { echo "堆栈 ${STACK} 不存在"; exit 1; }
SG=$(${AWS} cloudformation describe-stacks --stack-name "${STACK}" --query "Stacks[0].Outputs[?OutputKey=='PlatformSgId'].OutputValue" --output text)
echo "将卸载：服务器 ${IID} 上的 dcv-lite 服务$([ -z "${KEEP}" ] && echo '及其数据')，堆栈 ${STACK}（${REGION}）"
if [ -z "${YES}" ]; then read -r -p "输入 yes 确认：" A; [ "${A}" = yes ] || { echo "已取消"; exit 1; }; fi

echo "== 停止并删除服务器上的平台服务"
RM_DATA=$([ -z "${KEEP}" ] && echo "rm -rf /var/lib/dcv-lite; userdel dcvlite 2>/dev/null || true" || echo "echo 保留 /var/lib/dcv-lite")
CMD=$(python3 -c 'import json,sys; print(json.dumps({"commands": [sys.argv[1]]}))' \
  "systemctl disable --now dcv-lite 2>/dev/null || true; rm -f /etc/systemd/system/dcv-lite.service; systemctl daemon-reload; rm -rf /opt/dcv-lite /etc/dcv-lite; ${RM_DATA}; echo UNINSTALL_OK")
if CID=$(${AWS} ssm send-command --instance-ids "${IID}" --document-name AWS-RunShellScript --comment "dcv-lite uninstall" \
     --parameters "${CMD}" --query Command.CommandId --output text 2>/dev/null); then
  for i in $(seq 1 30); do
    ST=$(${AWS} ssm get-command-invocation --command-id "${CID}" --instance-id "${IID}" --query Status --output text 2>/dev/null || echo Pending)
    case "${ST}" in Success) echo "服务已删除"; break;; Failed|Cancelled|TimedOut) echo "卸载命令失败（${ST}），请登录服务器手工检查";  break;; esac
    sleep 3
  done
else
  echo "无法通过 SSM 下发卸载命令（服务器可能已关机），跳过"
fi

echo "== 从主网卡移除平台安全组 ${SG}"
ENI=$(${AWS} ec2 describe-instances --instance-ids "${IID}" --query 'Reservations[0].Instances[0].NetworkInterfaces[?Attachment.DeviceIndex==`0`]|[0].NetworkInterfaceId' --output text 2>/dev/null || echo None)
if [ "${ENI}" != None ] && [ -n "${SG}" ]; then
  REST=$(${AWS} ec2 describe-network-interfaces --network-interface-ids "${ENI}" --query "NetworkInterfaces[0].Groups[?GroupId!='${SG}'].GroupId" --output text)
  CUR=$(${AWS} ec2 describe-network-interfaces --network-interface-ids "${ENI}" --query "length(NetworkInterfaces[0].Groups[?GroupId=='${SG}'])" --output text)
  if [ "${CUR}" != 0 ]; then
    [ -n "${REST}" ] || { echo "网卡上只剩平台安全组，无法移除（网卡至少要有一个安全组），请先手工添加其他安全组"; exit 1; }
    ${AWS} ec2 modify-network-interface-attribute --network-interface-id "${ENI}" --groups ${REST}
    echo "网卡安全组恢复为：${REST}"
  fi
fi

echo "== 删除堆栈 ${STACK}（CloudFront 删除较慢，约 10–20 分钟）"
${AWS} cloudformation delete-stack --stack-name "${STACK}"
${AWS} cloudformation wait stack-delete-complete --stack-name "${STACK}" && echo "堆栈已删除"

echo "== 删除部署包"
python3 - "${BUCKET}" "${REGION}" "dcv-lite/existing/${IID}/" <<'PY' || true
import sys, json, subprocess
b, r, prefix = sys.argv[1:]
out = json.loads(subprocess.check_output(["aws", "--region", r, "s3api", "list-object-versions", "--bucket", b, "--prefix", prefix, "--output", "json"]) or b"{}")
objs = [{"Key": o["Key"], "VersionId": o["VersionId"]} for k in ("Versions", "DeleteMarkers") for o in out.get(k) or []]
if objs:
    subprocess.check_call(["aws", "--region", r, "s3api", "delete-objects", "--bucket", b, "--delete", json.dumps({"Objects": objs, "Quiet": True})])
print(f"已删除 {len(objs)} 个对象版本")
PY
echo "完成。服务器、其实例角色与原有安全组已保留。"
