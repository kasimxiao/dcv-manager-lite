# DCV 管理平台（精简版）

统一管理 AWS 上的 Amazon DCV Windows GPU 云桌面：开关机、权限模板、快照批量交付、持续创建（GPU 紧张时循环创建直至凑满）、跨可用区迁移、巡检、多区域、按项目分权的用户体系与审计。

本项目由完整版 `dcv-manager` 精简而来，主要变化：

| | 完整版 | 精简版 |
|------|------|------|
| 定时开关机（EventBridge Scheduler） | 有 | **删除** |
| S3 共享盘 | 有 | **删除** |
| 容量检测（容量预留实测、CloudTrail 失败记录、Spot 分数） | 有 | **删除** |
| 开机容量不足自动换备选机型（托管开机 Lambda） | 有 | **删除**，机型永不自动更改 |
| 机型 | g6f / g4dn / g5 等，可在设置中扩展 | **只有 g6f.xlarge、g6f.2xlarge** |
| 角色 | 管理员 / 运维 / 只读 / 桌面用户 | **管理员 / 项目负责人 / 桌面用户** |
| 桌面用户 | 开机、关机、重启 | **只能开机、重启** |
| 部署方式 | 新建平台服务器（新建 VPC / 已有 VPC） | 保留这两种，**新增：部署到已有服务器** |

---

## 目录
1. [角色与权限](#1-角色与权限)
2. [功能说明](#2-功能说明)
3. [架构](#3-架构)
4. [部署](#4-部署)
5. [配置项](#5-配置项)
6. [平台权限（最小权限）](#6-平台权限最小权限)
7. [代码结构](#7-代码结构)
8. [运维与已知限制](#8-运维与已知限制)

---

## 1. 角色与权限

三个角色对应 Cognito 用户组 `admin`、`lead`、`desktop`。没有分组的用户按权限最小的桌面用户处理。

| 能力 | 管理员 | 项目负责人 | 桌面用户 |
|------|:---:|:---:|:---:|
| 可见的服务器 | 全部 | **自己负责项目下的** | 分配给自己的 |
| 开机 / 重启 | ✓ | ✓ | ✓ |
| 关机 | ✓ | ✓ | ✗ |
| 巡检、应用权限模板、自定义 DCV 权限、重置 DCV 密码 | ✓ | ✓ | |
| 修改项目 / 使用人 / 部门 / 备注、重命名、改机型 | ✓ | ✓（项目只能改成自己负责的项目） | |
| 创建快照 | ✓ | ✓（只能对本项目的服务器） | |
| 从快照创建服务器、持续创建 | ✓ | ✓（只能建到自己负责的项目） | |
| 把服务器分配给桌面用户 | ✓ | ✓（只能分配本项目的服务器） | |
| 任务中心、操作审计 | 全部 | 只看本项目服务器的记录和自己的操作 | |
| 编辑权限模板、删除 / 迁移服务器、删除 / 复制快照 | ✓ | | |
| 用户与角色、给负责人分配项目、系统设置 | ✓ | | |

**项目**：服务器上的「项目」字段，保存为 EC2 标签 `dcv:project`。管理员在「用户与角色」中给项目负责人设置一个或多个负责的项目（保存在平台数据库），立即生效。所有针对服务器的接口都在服务端按 EC2 实时标签校验项目归属，前端只是隐藏无权操作的按钮。

**桌面用户**：管理员或负责人在「用户与角色」中把服务器分配给桌面用户（标签 `dcv:user`）。桌面用户登录后只看到「我的云桌面」，只能开机和重启；关机由负责人或管理员操作。一台服务器只分配给一个用户。

### 界面预览
| | |
|------|------|
| 管理员：全部服务器 ![](docs/screenshots/01-admin-servers.png) | 项目负责人：只看到「设计中心」项目 ![](docs/screenshots/02-lead-servers.png) |
| 负责人创建服务器：项目必选，机型只有两种 ![](docs/screenshots/03-lead-launch.png) | 管理员：给负责人设置项目、给桌面用户分配服务器 ![](docs/screenshots/04-admin-users.png) |
| 负责人：只能分配本项目服务器给桌面用户 ![](docs/screenshots/05-lead-users.png) | 桌面用户：只有开机、重启 ![](docs/screenshots/06-desktop.png) |

（截图使用本地模拟数据。）

---

## 2. 功能说明

### 2.1 服务器纳管与批量任务
- 带标签 `dcv=true` 的 EC2 实例自动纳管。项目、使用人、部门、备注保存为 EC2 标签（`dcv:project` 等），在 AWS 控制台和成本分摊报表中同样可用。
- 批量操作（开关机、应用模板、巡检、迁移、删除）作为**任务**执行，逐台记录结果，可重试失败项。同一台服务器同时只允许一个未完成的任务。
- **机型永不自动更改**：开机时容量不足，任务记为失败并提示原因；需要时由负责人手动改机型（只能在 g6f.xlarge / g6f.2xlarge 之间）后再开机。

### 2.2 从快照创建服务器
- **立即创建**：从快照（AMI）一次创建最多 20 台。可用区可选：自动（按顺序尝试各可用区，某个没有容量时换下一个）、多可用区均衡分布、指定可用区。容量不足时立即返回，并提示改用持续创建。
- **持续创建（抢机）**：GPU 紧张时使用。指定机型、目标台数（最多 100）、要尝试的可用区（默认全部）、重试间隔（默认 15 秒，最少 5 秒）和最长持续时间（默认不限时），后台循环调用 `RunInstances`：
  - 每一轮依次尝试所选可用区，每次请求「剩余台数」（`MinCount=1`），能开出几台收几台；全都没有容量则等一个间隔再试下一轮。
  - 机型固定，不会换成其他机型。
  - 被限流时间隔加倍（最长 5 分钟），不会停；配额不足时先改成只要 1 台再试一次，仍不行就停止并显示原因；参数错误（如快照不存在）直接停止。
  - 新实例带标签 `dcv:hunt=<任务号>`。平台重启后自动继续未完成的任务，先按标签找回已创建的实例，再只请求剩余台数，不会多开。
  - 进度、每轮结果、已创建的实例显示在「快照与镜像」页上方；可随时停止，已创建的服务器保留。
- 新服务器按 `名称-01`、`名称-02`… 命名，开机且 SSM 上线后自动应用指定的权限模板。
- 快照可以「复制到区域」（管理员），在其他区域交付相同环境。

### 2.3 DCV 权限管控
- 5 个内置模板（标准办公、设计、研发、外包、高安全涉密），也可自定义；按内容比对判断服务器是否需要重新应用。
- 平台通过 SSM 写入 `C:\dcv\console.perm` 和开机会话配置，下发后读取主机上的实际文件核对。会话属主 `dcvuser` 是标准用户，不能自行修改；后台巡检发现被改会标记为「配置偏离」。

### 2.4 跨可用区迁移（管理员）
某可用区长期缺货时，把已关机的服务器整机迁移到其他可用区：制作含全部磁盘的镜像 → 在目标可用区按原配置重建（没有容量时依次尝试下一个可用区；全部没有则删除镜像，原服务器不变）→ 检查 SSM 和 DCV → 迁移模板绑定、权限、弹性 IP 等平台数据 → 删除原服务器。每台约 10–30 分钟，迁移镜像保留为备份。

### 2.5 删除服务器（管理员）
终止实例，可选先做含全部磁盘的备份快照（快照完成后才删除）。有用户连接时默认拒绝，需勾选「仍然删除」。同步清理模板绑定、自定义权限、备注、巡检记录，解除弹性 IP 关联（地址保留）。

### 2.6 巡检、运行历史与审计
- 后台每 10 分钟巡检：DCV 服务、会话属主、连接数、授权、CPU / 内存 / 显存 / 磁盘、权限文件、显卡驱动；运行超过 2 小时无人连接会提示闲置。
- 运行历史综合 EventBridge 状态日志（初始化时部署的规则 `dcv-instance-state-change`）、CloudTrail 和平台审计。
- 所有平台操作写入审计。

### 2.7 多区域与机型单价
- 系统设置中可新增区域，每个区域单独配置网络、安全组、密钥对；所有针对服务器的操作自动在其所在区域执行。
- 通过 Price List API 显示 Windows 按需单价（缓存 24 小时）。参考（法兰克福）：g6f.xlarge 约 $0.481/小时，g6f.2xlarge 约 $0.962/小时。

---

## 3. 架构

```
浏览器 ──HTTPS──▶ CloudFront ──VPC 源站（私网）──▶ 平台服务（FastAPI + 单文件 React，SQLite）
                                                     │  实例角色（最小权限）
                                                     ├─▶ EC2 / SSM / IAM / CloudWatch Logs / CloudTrail / Pricing
                                                     └─▶ Cognito（登录与角色）
用户 ──DCV 8443 TCP/UDP──▶ Windows GPU 云桌面（不经过平台）
```

- **入口**：只能通过 CloudFront 的 HTTPS 访问；平台服务器在私有子网、没有公网 IP，安全组只放行 CloudFront 源站地址段（托管前缀列表 `com.amazonaws.global.cloudfront.origin-facing`）。
- **登录**：Cognito 用户名密码，密码至少 12 位且含大小写、数字、符号；只有管理员能创建用户；首次登录强制改密；令牌 8 小时。
- **主机操作**：权限下发、巡检、改密、显卡自检全部经 SSM Run Command 以 SYSTEM 身份执行，不需要开放 RDP。

---

## 4. 部署

三种方式，任选其一：

| 方式 | 脚本 | 平台服务器 | 适合 |
|------|------|------|------|
| A. 新建 VPC + 新建平台服务器 | `deploy/deploy.sh` | 新建 t4g.small（Amazon Linux 2023） | 全新环境 |
| B. 已有 VPC + 新建平台服务器 | `deploy/deploy.sh --vpc … --subnet …` | 新建 t4g.small，放在你指定的私有子网 | 已有网络规划 |
| C. **部署到已有服务器** | `deploy/deploy-existing.sh` | 使用你已有的 Linux EC2 | 已有可用的管理服务器，不想再开新机器 |

### 4.1 前提条件
- AWS 账号，部署人具有管理员权限（需要创建 IAM 策略 / 角色、CloudFront、Cognito 等）。
- 本机：AWS CLI v2（已配置凭证）、`bash`、`tar`、`python3`、`curl`。
- 一个 DCV 服务器镜像（AMI），要求见 [4.1.1](#411-镜像ami的要求)。
- 目标区域需有 G 系列 vCPU 配额：g6f.xlarge 每台 4 vCPU，g6f.2xlarge 每台 8 vCPU。

### 4.1.1 镜像（AMI）的要求
平台只在「快照与镜像」中列出、并只从满足以下条件的镜像创建服务器：

| 条件 | 说明 |
|------|------|
| 标签 `dcv-snapshot=true` | **必需**。平台按这个标签筛选镜像（可用环境变量 `DCV_SNAPSHOT_TAG_KEY` / `DCV_SNAPSHOT_TAG_VALUE` 修改）。平台自己创建的快照会自动打上 |
| 属于本账号 | 只列出本账号拥有的镜像。别人共享给你的 AMI 要先 `copy-image` 复制一份到本账号，再打标签 |
| 在平台管理的区域 | 镜像是区域级资源。要在其他区域使用，用「复制到区域」（管理员） |
| 镜像内容 | Windows Server（2019/2022）、NVIDIA **GRID** 驱动（g6f 的分片显卡只支持 GRID 驱动）、Amazon DCV Server（默认安装路径）、SSM Agent、标准用户 `dcvuser` 及开机自动 console 会话。`provisioning/dcv-bootstrap.ps1` 会自动装好这些 |
| 系统盘 | 新服务器的系统盘取「设置中的默认大小（60 GB）」与「镜像快照大小」中较大的一个 |

给已有镜像打标签：
```bash
aws ec2 create-tags --region eu-central-1 --resources ami-xxxxxxxx \
  --tags Key=dcv-snapshot,Value=true Key=Name,Value=DCV标准镜像
```

获取镜像的两种方式：
1. 用 `provisioning/dcv-bootstrap.ps1`（见 `provisioning/README.md`）从 Windows 基础镜像新建一台 DCV 服务器，装好业务软件，给它打上 `dcv=true` 纳管后，在平台「运维操作 → 创建快照」生成。
2. 已有装好 DCV 的镜像：确认满足上表后打上 `dcv-snapshot=true` 标签。

> 用同一镜像创建的服务器，`dcvuser` 和 Administrator 密码都相同。创建后请在平台中逐台「重置 DCV 登录密码」。

### 4.1.2 EC2 被平台纳管的条件
平台从快照创建的服务器会自动满足以下条件。**手工创建或已有的 EC2** 要纳管，需要逐项满足：

**① 标签（必需）**

| 标签 | 必需 | 作用 |
|------|:---:|------|
| `dcv=true` | **是** | 平台只发现、只能操作带这个标签的实例（平台角色的 IAM 策略也以此为条件）。可用 `DCV_TAG_KEY` / `DCV_TAG_VALUE` 修改 |
| `dcv:project` | 否 | 所属项目。**不设置则只有管理员能看到**，项目负责人看不到 |
| `dcv:user` | 否 | 分配给哪个桌面用户（平台登录名），一般在平台「用户与角色」中设置 |
| `Name` / `dcv:assignee` / `dcv:department` / `dcv:note` | 否 | 名称、使用人、部门、备注，可在平台中修改 |

```bash
aws ec2 create-tags --region eu-central-1 --resources i-xxxxxxxx \
  --tags Key=dcv,Value=true Key=dcv:project,Value=设计中心
```
打上 `dcv=true` 后刷新服务器列表即可看到（实例需在平台管理的区域内）。

**② 主机与网络**

| 条件 | 说明 | 不满足时 |
|------|------|------|
| Windows + Amazon DCV Server | DCV 安装在默认路径 `C:\Program Files\NICE\DCV\Server`，监听 8443 | 巡检显示 DCV 服务异常 |
| **SSM Agent 已安装且在线** | AWS 官方 Windows AMI 已预装。需要实例角色带 `AmazonSSMManagedInstanceCore`，且主机能访问 SSM 服务（出站 443；私有子网无 NAT 时需建 `ssm`、`ssmmessages`、`ec2messages` 三个 VPC 终端节点）。服务器详情中「SSM 代理」应显示「在线」 | 只能开关机、改机型、改标签；**DCV 权限下发、巡检、重置 DCV 密码、开机自动应用模板、显卡自检全部不可用** |
| 实例角色可读 DCV 授权 | EC2 上 DCV 免费授权，但角色需能读取 `s3:GetObject arn:aws:s3:::dcv-license.<区域>/*`。初始化向导新建的 `dcv-instance-role` 已带；用自己的角色需手工添加 | 巡检显示授权异常，客户端连接受限 |
| 会话属主是标准用户 | 默认 `dcvuser`（`DCV_DEFAULT_OWNER`），**不能是管理员**，否则用户可以自行改掉 DCV 权限 | 巡检告警「会话属主为管理员」 |
| NVIDIA GRID 驱动 | 从 `s3://ec2-windows-nvidia-drivers` 获取 | 巡检显示显卡异常 |
| 安全组 | 入站 8443 TCP + UDP（来源建议限定为公司出口 IP）；出站 443（SSM、AWS API、DCV 授权）。不需要开放 RDP | 客户端连不上 / SSM 离线 |
| 公网 IP | 平台按公网 IP 生成连接地址 `https://<公网IP>:8443`。只走内网（VPN / 专线）时连接地址不显示，需用户自行使用私网 IP | 「连接」按钮不显示 |
| 机型 | 平台只允许改成 / 新建 g6f.xlarge、g6f.2xlarge。其他机型的已有实例也能纳管和开关机，但改机型时只能选这两种 | — |

> 平台的 IAM 权限只能管理名称以 `dcv-` 开头的实例角色。用初始化向导新建的 `dcv-instance-role` 最省事；用其他名称的已有角色时，DCV 授权策略要自己添加，向导也会把它标记为不符合条件。

### 4.2 方式 A / B：新建平台服务器
```bash
# A. 新建 VPC（公有子网 + NAT 网关 + 私有子网）
./deploy/deploy.sh --region eu-central-1

# B. 使用已有 VPC 的私有子网（子网需经 NAT 或中转网关访问互联网；VPC 需挂有互联网网关）
./deploy/deploy.sh --region eu-central-1 --vpc vpc-xxxxxxxx --subnet subnet-xxxxxxxx

# 其他选项：--stack NAME（默认 dcv-lite）  --vpc-cidr CIDR  --instance-type TYPE（默认 t4g.small）
#           --admin NAME（默认 admin）  --admin-email EMAIL
```
脚本会创建部署存储桶并上传代码、创建 CloudFormation 堆栈（首次约 15–25 分钟）、创建管理员并检查访问，最后输出平台地址和管理员临时密码（只显示一次）。

### 4.3 方式 C：部署到已有服务器
```bash
./deploy/deploy-existing.sh --region eu-central-1 --instance i-0123456789abcdef0
# 可选：--port 8080（平台监听端口，默认 8080）  --stack NAME（默认 dcv-lite-<实例 ID>）
#       --admin NAME  --admin-email EMAIL  --yes（跳过确认）
```

**对服务器的要求**（脚本会逐项检查，不满足时给出原因并退出，不做任何改动）：
- Linux（Amazon Linux 2023 / Amazon Linux 2 / Ubuntu 20.04+ / RHEL 系），运行中，能访问互联网（安装 Python 依赖、调用 AWS API）。
- 位于**私有子网**（CloudFront VPC 源站只支持私有子网中的实例），所在 VPC 挂有互联网网关。
- 已接入 SSM：实例角色带 `AmazonSSMManagedInstanceCore`，SSM Agent 在线。
- 实例角色名**不能以 `dcv-` 开头**（平台可以管理 `dcv-*` 角色，否则它能修改自身权限）。
- 所选端口未被其他程序占用。

**脚本会做的改动**（首次执行前列出并要求输入 `yes` 确认）：
1. 创建 CloudFormation 堆栈 `dcv-lite-<实例 ID>`：Cognito 用户池、CloudFront 分发与 VPC 源站、只放行 CloudFront 的安全组，以及附加到该服务器**实例角色**上的内联策略 `dcv-lite-platform`（内容与方式 A/B 的平台角色完全相同）。
2. 把上述安全组**追加**到服务器主网卡（原有安全组保留）。
3. 经 SSM 在服务器上安装（与服务器上的其他软件隔离）：
   - `/opt/dcv-lite/{app,venv}`：代码与独立的 Python 虚拟环境（需要 Python 3.9+，没有时按发行版自动安装）
   - `/var/lib/dcv-lite`：数据（SQLite、设置），只有服务账号可读写
   - `/etc/dcv-lite/env`：环境变量
   - systemd 服务 `dcv-lite`，以系统用户 `dcvlite` 运行，开启 `ProtectSystem=strict` 等加固选项
4. 创建管理员并检查访问。

代码包通过 15 分钟有效的预签名链接下载，服务器不需要 S3 权限或 AWS CLI。安装失败时自动回退到上一个版本。

> ⚠ **安全提示**：平台权限附加在已有服务器的实例角色上，这台服务器上的**其他程序也能使用这些权限**（管理带 `dcv=true` 标签的 EC2、对其执行 SSM 命令、管理 `dcv-*` 角色等）。请只在运行可信软件的服务器上使用方式 C；否则请用方式 A / B 部署一台专用平台服务器。

### 4.4 首次使用
1. 打开平台地址，用 `admin` 和临时密码登录，按提示设置新密码。
2. 「系统设置 → 开始初始化」：选择区域、网络（已有 VPC 或新建）、安全组（新建时只放行 DCV 8443 TCP+UDP，来源建议填公司出口 IP）、实例角色（新建的 `dcv-instance-role`）、密钥对、允许的机型（g6f.xlarge / g6f.2xlarge），并部署运行历史记录规则。
3. 「用户与角色」：创建项目负责人和桌面用户，给负责人设置负责的项目。
4. 「快照与镜像 → 创建服务器」：选择项目创建服务器；GPU 紧张时选「持续创建直至凑满」。
5. 「用户与角色」：把服务器分配给桌面用户。

### 4.5 更新与删除
```bash
# 更新代码（数据与设置保留）
./deploy/deploy.sh --region eu-central-1                                   # 方式 A / B
./deploy/deploy-existing.sh --region eu-central-1 --instance i-xxxxxxxx    # 方式 C

# 删除方式 A / B 的平台：堆栈（平台服务器、CloudFront、Cognito、平台 VPC）和部署存储桶
./deploy/destroy.sh --region eu-central-1
#   追加 --purge-dcv eu-central-1,eu-west-2 同时删除这些区域中的 DCV 服务器（标签 dcv=true）、运行历史规则、
#   向导新建的 VPC / 安全组和全部 dcv-* 角色（同账号中如有其他平台共用这些标签 / 角色，也会被删除）

# 卸载方式 C：删除服务上的程序与数据（--keep-data 保留数据）、移除网卡上的平台安全组、删除堆栈（含实例角色上的内联策略）
./deploy/destroy-existing.sh --region eu-central-1 --instance i-xxxxxxxx
#   服务器本身、其实例角色和原有安全组保留
```
> 删除 Cognito 用户池会删除所有平台账号。平台数据库在平台服务器的 `/var/lib/dcv-lite/`，如需保留请先备份。

### 4.6 与完整版共存
精简版自身的资源统一使用 `dcv-lite` 前缀（堆栈 `dcv-lite`、平台角色 `dcvlite-platform-<区域>`、用户池、CloudFront 源站、部署存储桶 `dcv-lite-deploy-*`、服务器上的目录与服务），可以和完整版部署在同一账号同一区域。但两者都按 `dcv=true` 标签纳管 DCV 服务器、都使用 `dcv-*` 角色：同一账号中两个平台会看到并管理同一批服务器。如需隔离，请在其中一个平台的 `/etc/dcv-lite/env` 中改用不同的 `DCV_TAG_KEY` / `DCV_TAG_VALUE`（平台角色策略中的 `aws:ResourceTag/dcv` 条件也需相应修改）。

### 4.7 本地开发
```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m pytest -q tests          # 单元测试（不访问 AWS）
DCV_ADMIN_PASSWORD='本地口令' ./run.sh        # 本地启动 http://127.0.0.1:8000（未配置 Cognito 时使用单一口令、管理员身份）
```

---

## 5. 配置项
环境变量由部署脚本写入 `/etc/dcv-lite/env`；资源配置由「系统设置」保存在 `/var/lib/dcv-lite/settings.json`。优先级：`settings.json` > 环境变量 > 默认值。

| 环境变量 | 说明 | 默认 |
|------|------|------|
| `AWS_REGION` | 主区域 | 部署区域 |
| `COGNITO_USER_POOL_ID` / `COGNITO_CLIENT_ID` | Cognito 用户池与应用客户端 | 部署时自动设置 |
| `DCV_DB_PATH` / `DCV_SETTINGS_PATH` | 数据库与设置文件路径 | `/var/lib/dcv-lite/` |
| `DCV_TAG_KEY` / `DCV_TAG_VALUE` | 纳管标签 | `dcv` / `true` |
| `DCV_INSPECT_INTERVAL_MIN` | 后台巡检间隔（分钟，0 为关闭） | `10` |
| `DCV_IDLE_HOURS` | 闲置提醒时长（小时） | `2` |
| `DCV_MAX_LAUNCH_COUNT` | 单次立即创建上限 | `20` |
| `DCV_MAX_HUNT_COUNT` | 持续创建目标台数上限 | `100` |

机型固定为 g6f.xlarge、g6f.2xlarge（`backend/config.py` 的 `SUPPORTED_TYPES`），设置中只能在两者中勾选，不能扩展。

---

## 6. 平台权限（最小权限）

权限定义在 `deploy/platform.yaml` 的平台角色中；`python deploy/render_policy.py` 会据此生成 `deploy/platform-role-policy.json`（手工建角色时使用），并同步到 `deploy/platform-existing.yaml`（方式 C 的内联策略）。单元测试会检查三处一致。

| 功能 | 授权范围 |
|------|------|
| 服务器管理（电源、改机型、快照、删除、标签） | 只能操作带 `dcv=true` 标签的实例；新建实例必须带该标签 |
| 远程命令（权限下发、巡检、改密、显卡自检） | `ssm:SendCommand` 只能发给带 `dcv=true` 标签的实例，且只能用 `AWS-RunPowerShellScript` |
| 改密中转参数 | 只能写入和删除 `/dcv-manager/*` 参数 |
| 快照 | 创建与跨区域复制；只能注销带 `dcv-snapshot=true` 标签的镜像 |
| 初始化向导 | 新建 VPC、子网、网关、路由表、安全组、密钥对；只能修改向导新建（带 `dcv:managed-by` 标签）的安全组规则 |
| IAM | 只能创建和修改 `dcv-*` 角色与实例配置文件；只能附加 `AmazonSSMManagedInstanceCore`；只能把 `dcv-*` 角色传递给 EC2 |
| 运行历史 | 事件规则 `dcv-*`、日志组 `/aws/events/dcv-*` |
| 其他只读 | CloudTrail 事件查询、价格接口、配额查询；只能操作本平台的 Cognito 用户池 |

相比完整版删除了：Spot 放置分数、容量预留、共享盘存储桶与 IAM 策略、Lambda、EventBridge Scheduler 相关权限。

---

## 7. 代码结构

```
dcv-manager-lite/
├── backend/
│   ├── app.py                 # HTTP 接口、三种角色与项目范围校验
│   ├── config.py              # 配置；机型固定为 SUPPORTED_TYPES
│   ├── aws_service.py         # EC2/SSM 访问（按区域路由）、服务器发现、电源、快照、创建服务器
│   ├── network_service.py     # 各可用区用于创建服务器的子网、机型供应
│   ├── hunt_service.py        # 持续创建（抢机）
│   ├── jobs.py                # 批量任务、后台巡检、新服务器自动应用模板、显卡自检部署
│   ├── store.py / db.py       # SQLite：模板、任务、巡检、负责人项目、审计
│   ├── dcv_service.py / inspect_service.py / templates_builtin.py / dcv_features.py
│   ├── migrate_service.py / terminate_service.py / gpu_guard.py
│   ├── history_service.py / pricing_service.py / setup_service.py / cognito_auth.py
├── frontend/index.html        # 单文件前端（React 18 + Tailwind）
├── deploy/
│   ├── platform.yaml          # 方式 A/B 的 CloudFormation 模板
│   ├── deploy.sh / destroy.sh
│   ├── platform-existing.yaml # 方式 C 的 CloudFormation 模板
│   ├── deploy-existing.sh / install-existing.sh / destroy-existing.sh
│   ├── platform-role-policy.json / render_policy.py
├── provisioning/dcv-bootstrap.ps1   # 全新安装 DCV 主机
├── tests/                     # 单元测试（不访问 AWS）
└── run.sh
```

主要接口：`/api/instances`（服务器）、`/api/jobs/*`（批量任务）、`/api/templates`、`/api/images`（含 `/{id}/launch`、`/{id}/hunt`）、`/api/hunts`、`/api/zones`、`/api/users`（含 `/{u}/instances`、`/{u}/projects`）、`/api/audit`、`/api/my/*`（桌面用户）、`/api/setup/*`。

---

## 8. 运维与已知限制
- **机型不会自动更改**：开机缺货时直接失败。可稍后重试、手动改成另一种机型，或迁移可用区；新建服务器缺货时用持续创建。
- **用同一镜像创建的服务器密码相同**：创建后请逐台「重置 DCV 登录密码」。快照未做 Sysprep 时计算机名也相同，加入 AD 域前请先 Sysprep。
- **只用 AWS 的 GRID 驱动**：g6f 的分片显卡只支持 GRID 驱动，升级请从 `s3://ec2-windows-nvidia-drivers` 下载。
- **角色变更在重新登录后生效**：角色记录在登录令牌中（Cognito 用户组），修改角色后用户需要重新登录。负责项目则在服务端每次请求时读取，修改后立即生效（负责人刷新页面即可看到）。
- **单台平台服务器**：故障时管理功能暂停，DCV 连接不受影响。数据库在平台服务器磁盘上，建议配置 AWS Backup 或定期快照。
- **公开的登录页**：任何人都能打开登录页，但必须登录才能使用。如需限制访问来源，可在 CloudFront 上加 WAF 的 IP 允许列表。
