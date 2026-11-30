#!/usr/bin/env bash
# DCV 管理平台精简版：部署到「已有的 EC2 服务器」（幂等，重复执行即更新代码）
#
# 用法：
#   ./deploy/deploy-existing.sh --region eu-central-1 --instance i-0123456789abcdef0
# 选项：
#   --region R          服务器所在区域（必填）
#   --instance ID       已有 EC2 实例 ID（必填）
#   --port N            平台服务监听端口（默认 8080；只对 CloudFront 开放）
#   --stack NAME        堆栈名（默认 dcv-lite-<实例 ID>）
#   --admin NAME        初始管理员用户名（默认 admin）
#   --admin-email EMAIL 管理员邮箱（可选）
#   --yes               不询问确认
#
# 对服务器的要求：
#   - Linux（Amazon Linux 2023 / Amazon Linux 2 / Ubuntu 20.04+ / RHEL 系），能访问互联网（安装 Python 依赖、调用 AWS API）
#   - 位于私有子网（CloudFront VPC 源站的要求），所在 VPC 挂有互联网网关
#   - 已接入 SSM（实例角色带 AmazonSSMManagedInstanceCore，SSM Agent 在线）
#   - 实例角色名不能以 dcv- 开头（平台可以管理 dcv-* 角色，否则它能修改自身权限）
#
# 脚本会做的改动（执行前会列出并要求确认）：
#   1. 新建 CloudFormation 堆栈：Cognito 用户池、CloudFront 分发与 VPC 源站、只放行 CloudFront 的安全组，
#      以及附加到该服务器实例角色上的内联策略 dcv-lite-platform（平台最小权限）
#   2. 把上述安全组「追加」到服务器主网卡（原有安全组保留）
#   3. 通过 SSM 在服务器上安装：/opt/dcv-lite、/var/lib/dcv-lite、/etc/dcv-lite、systemd 服务 dcv-lite、系统用户 dcvlite
# 依赖：aws CLI v2（已配置凭证）、tar、python3、curl
set -euo pipefail

REGION=""; IID=""; PORT=8080; STACK=""; ADMIN=admin; ADMIN_EMAIL=""; YES=""
while [ $# -gt 0 ]; do
  case "$1" in
    --region) REGION="$2"; shift 2;;
    --instance) IID="$2"; shift 2;;
    --port) PORT="$2"; shift 2;;
    --stack) STACK="$2"; shift 2;;
    --admin) ADMIN="$2"; shift 2;;
    --admin-email) ADMIN_EMAIL="$2"; shift 2;;
    --yes) YES=1; shift;;
    -h|--help) sed -n '2,27p' "$0"; exit 0;;
    *) echo "未知参数：$1"; exit 2;;
  esac
done
say() { printf '\n\033[1;36m== %s\033[0m\n' "$*"; }
die() { printf '\033[1;31m错误：%s\033[0m\n' "$*" >&2; exit 1; }
[ -n "${REGION}" ] && [ -n "${IID}" ] || die "必须指定 --region 和 --instance（--help 查看用法）"
case "${PORT}" in ''|*[!0-9]*) die "--port 必须是数字";; esac
[ "${PORT}" -ge 1 ] && [ "${PORT}" -le 65535 ] || die "--port 超出范围"
STACK=${STACK:-dcv-lite-${IID}}
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
AWS="aws --region ${REGION}"

say "检查服务器 ${IID}"
ACCOUNT=$(${AWS} sts get-caller-identity --query Account --output text) || die "AWS 凭证不可用"
D=$(${AWS} ec2 describe-instances --instance-ids "${IID}" --output json 2>/dev/null) || die "${REGION} 中找不到实例 ${IID}"
q() { python3 -c "import json,sys; d=json.load(sys.stdin)['Reservations'][0]['Instances'][0]; print(eval(sys.argv[1]) or '')" "$1" <<<"${D}"; }
STATE=$(q "d['State']['Name']"); VPC=$(q "d.get('VpcId')"); SUBNET=$(q "d.get('SubnetId')")
DNS=$(q "d.get('PrivateDnsName')"); PROFILE_ARN=$(q "d.get('IamInstanceProfile',{}).get('Arn','')")
ENI=$(q "next(n['NetworkInterfaceId'] for n in d['NetworkInterfaces'] if n['Attachment']['DeviceIndex']==0)")
CUR_SGS=$(q "' '.join(g['GroupId'] for g in next(n for n in d['NetworkInterfaces'] if n['Attachment']['DeviceIndex']==0)['Groups'])")
NAME=$(q "next((t['Value'] for t in d.get('Tags',[]) if t['Key']=='Name'), '')")
[ "${STATE}" = running ] || die "实例当前状态为 ${STATE}，需要运行中"
[ -n "${PROFILE_ARN}" ] || die "实例没有实例配置文件（IAM 角色），无法接入 SSM 与调用 AWS API"
PROFILE=${PROFILE_ARN##*/}
ROLE=$(${AWS} iam get-instance-profile --instance-profile-name "${PROFILE}" --query 'InstanceProfile.Roles[0].RoleName' --output text)
[ -n "${ROLE}" ] && [ "${ROLE}" != None ] || die "实例配置文件 ${PROFILE} 中没有角色"
case "${ROLE}" in dcv-*) die "实例角色 ${ROLE} 以 dcv- 开头：平台可以管理 dcv-* 角色，会导致它能修改自身权限。请换一个角色名";; esac
PING=$(${AWS} ssm describe-instance-information --filters Key=InstanceIds,Values="${IID}" --query 'InstanceInformationList[0].[PingStatus,PlatformType,PlatformName,PlatformVersion]' --output text 2>/dev/null || true)
case "${PING}" in Online*Linux*) ;; *) die "实例未通过 SSM 在线（${PING:-无记录}）或不是 Linux。请确认 SSM Agent 运行、实例角色带 AmazonSSMManagedInstanceCore";; esac
IGW=$(${AWS} ec2 describe-internet-gateways --filters Name=attachment.vpc-id,Values="${VPC}" --query 'length(InternetGateways)' --output text)
[ "${IGW}" -ge 1 ] || die "${VPC} 没有互联网网关（CloudFront VPC 源站要求 VPC 挂有互联网网关）"
RT=$(${AWS} ec2 describe-route-tables --filters Name=association.subnet-id,Values="${SUBNET}" --query 'RouteTables[0].Routes[?DestinationCidrBlock==`0.0.0.0/0`]|[0].[GatewayId,NatGatewayId,TransitGatewayId]' --output text)
if [ "${RT}" = "None" ] || [ -z "${RT}" ]; then
  RT=$(${AWS} ec2 describe-route-tables --filters Name=vpc-id,Values="${VPC}" Name=association.main,Values=true --query 'RouteTables[0].Routes[?DestinationCidrBlock==`0.0.0.0/0`]|[0].[GatewayId,NatGatewayId,TransitGatewayId]' --output text)
fi
case "${RT}" in
  igw-*) die "${SUBNET} 是公有子网（默认路由到互联网网关）。CloudFront VPC 源站只支持私有子网中的实例";;
  *nat-*|*tgw-*) ;;
  *) die "${SUBNET} 没有到互联网的默认路由，服务器无法安装依赖和调用 AWS API";;
esac
PL=$(${AWS} ec2 describe-managed-prefix-lists --filters Name=prefix-list-name,Values=com.amazonaws.global.cloudfront.origin-facing --query 'PrefixLists[0].PrefixListId' --output text)
[ "${PL}" != "None" ] || die "未找到 CloudFront 源站前缀列表"
EXISTS=$(${AWS} cloudformation describe-stacks --stack-name "${STACK}" --query 'Stacks[0].StackStatus' --output text 2>/dev/null || echo NONE)
echo "账号 ${ACCOUNT}，服务器 ${NAME:-${IID}}（$(echo ${PING})），VPC ${VPC}，私有子网 ${SUBNET}"
echo "实例角色 ${ROLE}；现有安全组 ${CUR_SGS}"

if [ "${EXISTS}" = NONE ] && [ -z "${YES}" ]; then
  cat <<EOF

将对该服务器所在账号与服务器本身做以下改动：
  · 实例角色 ${ROLE} 附加内联策略 dcv-lite-platform（管理 DCV 服务器所需的 EC2 / SSM / IAM 等权限）
    ⚠ 这台服务器上的其他程序也能使用这些权限；请确认这台服务器只运行可信的软件
  · 新建安全组（端口 ${PORT}，只放行 CloudFront 源站地址段）并追加到主网卡 ${ENI}，原有安全组保留
  · 新建 CloudFront 分发、VPC 源站、Cognito 用户池（堆栈 ${STACK}）
  · 在服务器上安装 /opt/dcv-lite、/var/lib/dcv-lite、/etc/dcv-lite、systemd 服务 dcv-lite（端口 ${PORT}），系统用户 dcvlite
EOF
  read -r -p "输入 yes 继续：" A; [ "${A}" = yes ] || { echo "已取消"; exit 1; }
fi

say "打包并上传平台代码"
BUCKET="dcv-lite-deploy-${ACCOUNT}-${REGION}"
if ! ${AWS} s3api head-bucket --bucket "${BUCKET}" 2>/dev/null; then
  if [ "${REGION}" = us-east-1 ]; then ${AWS} s3api create-bucket --bucket "${BUCKET}" >/dev/null
  else ${AWS} s3api create-bucket --bucket "${BUCKET}" --create-bucket-configuration LocationConstraint="${REGION}" >/dev/null; fi
  ${AWS} s3api put-public-access-block --bucket "${BUCKET}" --public-access-block-configuration BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true
  ${AWS} s3api put-bucket-encryption --bucket "${BUCKET}" --server-side-encryption-configuration '{"Rules":[{"ApplyServerSideEncryptionByDefault":{"SSEAlgorithm":"AES256"}}]}'
  ${AWS} s3api put-bucket-versioning --bucket "${BUCKET}" --versioning-configuration Status=Enabled
  echo "已创建部署存储桶 ${BUCKET}"
fi
PKG=$(mktemp -t dcv-lite-XXXX).tar.gz
COPYFILE_DISABLE=1 tar -czf "${PKG}" -C "${ROOT}" --exclude='__pycache__' --exclude='*.pyc' --exclude='.DS_Store' \
  backend frontend requirements.txt deploy/install-existing.sh
KEY="dcv-lite/existing/${IID}/app.tar.gz"
${AWS} s3 cp "${PKG}" "s3://${BUCKET}/${KEY}" --only-show-errors
VER=$(date +%Y%m%d-%H%M%S); echo "代码包 $(du -h "${PKG}" | cut -f1)，版本 ${VER}"; rm -f "${PKG}"
# 预签名链接：服务器无需 S3 权限或 AWS CLI 即可下载（15 分钟有效）
PKG_URL=$(${AWS} s3 presign "s3://${BUCKET}/${KEY}" --expires-in 900)

say "创建或更新 CloudFormation 堆栈（首次约 10–20 分钟：CloudFront 与 VPC 源站较慢）"
case "${EXISTS}" in ROLLBACK_COMPLETE|ROLLBACK_FAILED) echo "上次创建失败（${EXISTS}），先删除"; ${AWS} cloudformation delete-stack --stack-name "${STACK}"; ${AWS} cloudformation wait stack-delete-complete --stack-name "${STACK}"; EXISTS=NONE;; esac
set +e
${AWS} cloudformation deploy --stack-name "${STACK}" --template-file "${ROOT}/deploy/platform-existing.yaml" \
  --capabilities CAPABILITY_NAMED_IAM --no-fail-on-empty-changeset \
  --parameter-overrides InstanceId="${IID}" InstanceRoleName="${ROLE}" InstancePrivateDns="${DNS}" VpcId="${VPC}" \
    AppPort="${PORT}" ArtifactBucket="${BUCKET}" CloudFrontPrefixListId="${PL}" \
  --tags dcv:managed-by=dcv-lite
RC=$?
set -e
if [ ${RC} -ne 0 ]; then
  echo "堆栈部署失败，最近的失败事件："
  ${AWS} cloudformation describe-stack-events --stack-name "${STACK}" --max-items 40 \
    --query 'StackEvents[?contains(ResourceStatus,`FAILED`)].[LogicalResourceId,ResourceStatusReason]' --output text | head -10
  exit 1
fi
out() { ${AWS} cloudformation describe-stacks --stack-name "${STACK}" --query "Stacks[0].Outputs[?OutputKey=='$1'].OutputValue" --output text; }
URL=$(out Url); POOL=$(out UserPoolId); CLIENT=$(out UserPoolClientId); SG=$(out PlatformSgId)

say "安全组 ${SG} 追加到主网卡 ${ENI}"
case " ${CUR_SGS} " in
  *" ${SG} "*) echo "已在网卡上";;
  *) ${AWS} ec2 modify-network-interface-attribute --network-interface-id "${ENI}" --groups ${CUR_SGS} "${SG}"
     echo "网卡安全组：${CUR_SGS} ${SG}";;
esac

say "通过 SSM 在服务器上安装平台服务"
CMD=$(python3 - "${PKG_URL}" "${PORT}" "${REGION}" "${POOL}" "${CLIENT}" <<'PY'
import json, shlex, sys
url, port, region, pool, client = sys.argv[1:]
script = "\n".join([
    "set -euo pipefail",
    "T=$(mktemp -d)",
    f"curl -fsSL --retry 3 -o \"$T/app.tar.gz\" {shlex.quote(url)}",
    "mkdir -p \"$T/app\" && tar -xzf \"$T/app.tar.gz\" -C \"$T/app\"",
    f"APP_DIR=\"$T/app\" APP_PORT={shlex.quote(port)} AWS_REGION={shlex.quote(region)} "
    f"COGNITO_USER_POOL_ID={shlex.quote(pool)} COGNITO_CLIENT_ID={shlex.quote(client)} bash \"$T/app/deploy/install-existing.sh\"",
    "rc=$?; rm -rf \"$T\"; exit $rc",
])
print(json.dumps({"commands": [script], "executionTimeout": ["1800"]}))
PY
)
CID=$(${AWS} ssm send-command --instance-ids "${IID}" --document-name AWS-RunShellScript --comment "dcv-lite install ${VER}" \
  --parameters "${CMD}" --timeout-seconds 600 --query Command.CommandId --output text)
for i in $(seq 1 180); do
  ST=$(${AWS} ssm get-command-invocation --command-id "${CID}" --instance-id "${IID}" --query Status --output text 2>/dev/null || echo Pending)
  case "${ST}" in
    Success) ${AWS} ssm get-command-invocation --command-id "${CID}" --instance-id "${IID}" --query StandardOutputContent --output text | grep '^\[install\]' || true
             echo "已安装 / 更新到 ${VER}"; break;;
    Failed|Cancelled|TimedOut|Cancelling)
      ${AWS} ssm get-command-invocation --command-id "${CID}" --instance-id "${IID}" --query '[StandardOutputContent,StandardErrorContent]' --output text | tail -40
      die "安装失败（${ST}）";;
  esac
  sleep 5
done

say "初始化管理员"
if ${AWS} cognito-idp admin-get-user --user-pool-id "${POOL}" --username "${ADMIN}" >/dev/null 2>&1; then
  echo "管理员 ${ADMIN} 已存在（未修改其密码）"; TMP_PW=""
else
  TMP_PW=$(python3 -c "import secrets,string;a=string.ascii_letters+string.digits;p=[secrets.choice(string.ascii_uppercase),secrets.choice(string.ascii_lowercase),secrets.choice(string.digits),secrets.choice('#%+=@')]+[secrets.choice(a) for _ in range(12)];secrets.SystemRandom().shuffle(p);print(''.join(p))")
  if [ -n "${ADMIN_EMAIL}" ]; then
    ${AWS} cognito-idp admin-create-user --user-pool-id "${POOL}" --username "${ADMIN}" --temporary-password "${TMP_PW}" \
      --message-action SUPPRESS --user-attributes Name=email,Value="${ADMIN_EMAIL}" Name=email_verified,Value=true >/dev/null
  else
    ${AWS} cognito-idp admin-create-user --user-pool-id "${POOL}" --username "${ADMIN}" --temporary-password "${TMP_PW}" \
      --message-action SUPPRESS >/dev/null
  fi
  ${AWS} cognito-idp admin-add-user-to-group --user-pool-id "${POOL}" --username "${ADMIN}" --group-name admin
fi

say "检查访问"
for i in $(seq 1 60); do
  CODE=$(curl -s -o /dev/null -w '%{http_code}' "${URL}/" || true)
  [ "${CODE}" = 200 ] && break; sleep 10
done
API=$(curl -s -o /dev/null -w '%{http_code}' "${URL}/api/instances" || true)
echo "首页 ${CODE}，未登录访问接口 ${API}（应为 401）"

cat <<EOF

部署完成
  平台地址：${URL}
  管理员：  ${ADMIN}
EOF
if [ -n "${TMP_PW}" ]; then
  echo "  临时密码：${TMP_PW}     （仅显示这一次；首次登录时需设置新密码，7 天内有效）"
fi
cat <<EOF
  下一步：登录后进入「系统设置 → 开始初始化」，为 DCV 服务器配置网络、安全组和实例角色。
  更新代码：再次执行本脚本；卸载：./deploy/destroy-existing.sh --region ${REGION} --instance ${IID}
EOF
