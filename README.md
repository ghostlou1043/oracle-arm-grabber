# Oracle Cloud 抢机脚本（oracle-grabber）

用于解决创建 Oracle Cloud Always Free ARM 实例时反复出现的 **"Out of host capacity"（没货）** 错误：通过 OCI 官方 API 自动反复尝试创建实例，直到成功为止，成功后立即停止、不再重试。

- 只用官方 `oci` SDK，不模拟浏览器、不碰控制台、不绕过任何限额。
- 基础重试间隔在 **8 ~ 13 分钟** 之间均匀随机；每次失败后有 **10%** 概率额外休息 **15 ~ 45 分钟**（节奏可全部通过环境变量改）。
- 多可用域（AD）轮询，提高中签率。
- **多档规格轮换**（`SPEC_ROTATION`）：每次尝试依次切换「OCPU / 内存 / 引导盘」组合（如 1C6G/50G → 2C12G/50G → 4C24G/100G），某一档没货也不耽误试下一档。
- **已有实例抢升配**（`MODE=resize`）：支持给已抢到的小规格 ARM（如 `1C1G`）循环抢升配到目标规格（如 `3C22G`），可选直达模式或 `RESIZE_STEPS` 阶梯爬坡（每轮从大到小轮换），内置防降配与状态机保护。
- **一键列出可选镜像**（`LIST_IMAGES=1` 或 `--list-images`）：不用去控制台翻，直接从输出里挑 OCID 填进 `IMAGE_ID`。
- 区分错误：没货/限流/网络抖动 → 继续重试；认证失败/配额用满/OCID 写错 → 立即停止并说明原因。
- 抢到后自动等实例 RUNNING、抓公网 IP、写入结果文件，然后退出。
- Docker 镜像内置 `curl` / `wget` 等工具，方便测试容器出口 IP。

## 目录结构

```
├── grabber.py                  # 统一入口、配置校验、抢新机（MODE=launch）与镜像发现
├── resizer.py                  # 抢升配模式（MODE=resize）：直达 & 阶梯爬坡
├── oci_common.py               # 公共层：短连接客户端、看门狗、错误分类、退避与落盘
├── requirements.txt
├── Dockerfile                  # 含 curl/wget/ca-certificates 等工具
├── docker-compose.yml          # 部署示例
├── .env.example                # 全部配置项（带注释）
├── .github/workflows/build.yml # GitHub Actions：构建并推送到 GHCR（amd64 + arm64）
├── .dockerignore
└── .gitignore
```

## 使用流程

### 第 1 步：准备 OCI 凭据与实例参数

在 OCI 控制台准备以下内容（都填进 `.env`）：

| 项目 | 在哪里找 |
|---|---|
| 租户 OCID | 右上角头像 → `Tenancy: xxx` |
| 用户 OCID | 右上角头像 → `My Profile` |
| API 密钥指纹 + 私钥文件 | `My Profile` → `API keys` → `Add API key`，下载私钥，记下 fingerprint |
| region | 你的主区域（home region） |
| 子网 OCID | `Networking` → `VCN` → `Subnets`（选**公有**子网） |
| 镜像 OCID | 可留空自动选（默认 `Canonical Ubuntu 24.04` aarch64）；手动选则在 `Compute` → `Images` |
| SSH 公钥 | 你本机 `~/.ssh/*.pub` 的内容 |

> Always Free 实例只能在你的 **home region** 创建，`OCI_REGION` 务必填对。

### 第 2 步：本地文件准备

```bash
cp .env.example .env          # 填好 .env
mkdir -p keys data
cp /path/to/oci_api_key.pem  keys/api_key.pem
cp ~/.ssh/id_ed25519.pub     keys/ssh_public_key.pub
```

### 第 3 步：构建并推送镜像（GitHub）

1. 把这个目录推到一个 GitHub 仓库（默认分支 `main`）：

   ```bash
   git init && git add . && git commit -m "init"
   git remote add origin git@github.com:你的用户名/仓库名.git
   git push -u origin main
   ```

2. 推送后，`.github/workflows/build.yml` 会自动构建 **amd64 + arm64** 镜像并推送到
   `ghcr.io/你的用户名/仓库名:latest`（无需任何 Secrets，用内置 `GITHUB_TOKEN`）。
   在仓库 **Actions** 页面可查看进度。

3. 如果仓库是私有的，拉取前需要先登录 GHCR：

   ```bash
   echo "$GITHUB_TOKEN" | docker login ghcr.io -u 你的用户名 --password-stdin
   ```

### 第 4 步：docker compose 部署

把 `docker-compose.yml` 里的 `image` 改成你的镜像地址，然后：

```bash
# 先做一次只读校验，确认配置没问题、能列出可用域（不会真正开机器）
DRY_RUN=1 docker compose run --rm oracle-grabber

# 列出当前 region 的可选镜像（不创建实例），挑中后把 OCID 填进 .env 的 IMAGE_ID
# 过滤条件：SHAPE + IMAGE_OS + IMAGE_OS_VERSION；把 IMAGE_OS 留空可列出全部系统
LIST_IMAGES=1 docker compose run --rm oracle-grabber

# 正式开抢
docker compose up -d
```

查看日志：

```bash
docker compose logs -f oracle-grabber
```

抢到后脚本退出，结果保存在 `./data/snatched.json`（含公网 IP、实例 OCID）。

### 多档规格轮换（可选）

想让脚本在几档「OCPU / 内存 / 引导盘」组合之间逐次轮换，在 `.env` 里设置 `SPEC_ROTATION`（格式 `OCPU:内存GB:引导盘GB`，逗号分隔）：

```env
SPEC_ROTATION=1:6:50,2:12:50,4:24:100
```

- 第 1 次尝试用 `1C6G/50G`，第 2 次 `2C12G/50G`，第 3 次 `4C24G/100G`，第 4 次回到第一档；多可用域（AD）下每轮规格轮完后 AD 起点顺移一位，保证所有「AD × 规格」组合都能覆盖到。
- 留空则保持原行为：固定使用 `OCPUS` / `MEMORY_GB` / `BOOT_VOLUME_GB` 单档配置。
- 成功时 `snatched.json` 记录的 `ocpus` / `memory_gb` / `boot_volume_gb` 是实际中签的那一档。
- 注意：`4C24G` 需要账号 A1 配额足够（见常见问题里的 `LimitExceeded`）；引导盘总和也受 200 GB 免费块存储额度约束。

### 已有实例抢升配（`MODE=resize`）

如果已经抢到一台小规格 ARM（例如 `1C1G`），想在线等待容量升配到目标规格（例如 `3C22G`），只需在 `.env` 里切到 `MODE=resize` 并填入目标实例 OCID（**不需要** `SUBNET_ID` / `IMAGE_ID` / SSH 公钥）：

**直达模式**（只盯 `3C22G`，成功仅重启 1 次）：

```env
MODE=resize
INSTANCE_ID=ocid1.instance.oc1.ap-osaka-1.xxxx
OCPUS=3
MEMORY_GB=22
RESIZE_STEPS=
```

**阶梯爬坡模式**（`RESIZE_STEPS` 格式 `OCPU:内存GB`，每轮按资源**从大到小**轮换高于当前配置的档位）：

```env
MODE=resize
INSTANCE_ID=ocid1.instance.oc1.ap-osaka-1.xxxx
RESIZE_STEPS=2:12,2:16,3:22
```

- 假设当前是 `1C1G`：每轮依次尝试 `3C/22G → 2C/16G → 2C/12G`（若直接有 `3C22G` 现货则一步到位）；如果中间档 `2C/12G` 先中，实例重启确认后自动抬升基线、记录阶段进度，继续在 `3C/22G → 2C/16G` 之间冲刺，直到 `3C/22G` 达成后写入 `./data/resized.json` 并退出。
- **自动向上保底不降配**：若某中间档的 CPU 或内存低于实例当前规格，脚本会自动按当前规格向上保底（去重后再从大到小轮换）。例如当前已是 `3C3G`、配置 `RESIZE_STEPS=1:6,2:12,3:22` 时，会自动按 `3C/22G → 3C/12G → 3C/6G` 爬坡，保住 3C 不降配。
- **先跑一次只读预检**：`DRY_RUN=1 docker compose run --rm oracle-grabber`，会校验实例存在性、Flex 机型比例、防降配护栏并打印爬坡顺序，不会修改实例。
- **注意事项**：
  - 升配成功时 OCI 会自动停机→迁移→重启实例（通常 1~5 分钟），原公网 IP、引导盘和 OCID 均保留；没货时直接报错重试，不会中断现有实例。
  - **不要手动先关机再抢升配**（关机可能释放当前 1C1G 占用的槽位）；脚本默认在实例 `STOPPED` 时只告警不操作（除非显式设 `ALLOW_RESIZE_WHEN_STOPPED=1`）。
  - 抢升配只调整 OCPU 与内存，不改引导盘大小（引导盘扩容无容量紧缺问题，可在控制台直接扩）。

## 测试容器出口 IP

镜像内置了 `curl` / `wget`：

```bash
docker exec -it oracle-grabber curl -s ifconfig.me
docker exec -it oracle-grabber wget -qO- ifconfig.me
docker exec -it oracle-grabber curl -s https://api.ipify.org
```

## 配置项速查（详见 `.env.example`）

**重试节奏**

| 变量 | 默认 | 说明 |
|---|---|---|
| `RETRY_MIN_MINUTES` | 8 | 基础间隔下限（分钟） |
| `RETRY_MAX_MINUTES` | 13 | 基础间隔上限（分钟） |
| `EXTRA_REST_PROBABILITY` | 0.10 | 额外休息概率 |
| `EXTRA_REST_MIN_MINUTES` | 15 | 额外休息下限（分钟） |
| `EXTRA_REST_MAX_MINUTES` | 45 | 额外休息上限（分钟） |

**OCI 凭据**：`OCI_TENANCY`、`OCI_USER`、`OCI_FINGERPRINT`、`OCI_KEY_FILE`、`OCI_REGION`

**实例**：`SUBNET_ID`、`IMAGE_ID`（可留空自动选）、`IMAGE_OS`、`IMAGE_OS_VERSION`、`AVAILABILITY_DOMAINS`、`SHAPE`、`OCPUS`（默认 2）、`MEMORY_GB`（默认 12）、`DISPLAY_NAME`、`BOOT_VOLUME_GB`（默认 100）、`BOOT_VOLUME_VPUS_PER_GB`（默认 120）、`SPEC_ROTATION`（规格轮换，可选）、`ASSIGN_PUBLIC_IP`、`SSH_PUBLIC_KEY_FILE`/`SSH_PUBLIC_KEY`

**模式与升配**：`MODE`（`launch` / `resize`，默认 `launch`）、`INSTANCE_ID`（`resize` 必填）、`RESIZE_STEPS`（`resize` 阶梯爬坡，可选）、`ALLOW_RESIZE_WHEN_STOPPED`（默认 `0`）

**运行**：`DRY_RUN`、`LIST_IMAGES`、`WAIT_RUNNING_TIMEOUT`、`FATAL_MAX_RETRIES`、`REQUEST_TIMEOUT`、`WATCHDOG_TIMEOUT`、`RESULT_FILE`、`LOG_LEVEL`、`EGRESS_IP_URL`、`EGRESS_IP_TIMEOUT`

## 常见问题

- **一直报 `Out of host capacity`**：正常，脚本在正常工作，放货时间没规律（常在半夜）。多配几个 `AVAILABILITY_DOMAINS` 可提高中签率。
- **容器还在 `Up`，但日志停在 `第 N 次尝试...` 不动了**：通常是家用网络/NAT 环境下长时间挂机，底层 TCP 连接半开或 DNS/TLS 阻塞导致单次请求卡死。现在每次尝试都会新建并关闭独立 HTTP 连接、强制 `REQUEST_TIMEOUT`（默认 60 秒）超时，并配有后台 `WATCHDOG_TIMEOUT`（默认 180 秒）看门狗——万一连底层超时都失效，也会主动退出由 `restart: on-failure` 拉起继续抢。
- **跑久了突然报致命错误停止**：先看日志确认是哪种错误。OCI 在高峰期偶尔会**瞬时误报** 401/403/404，这种抖动不代表配置有问题。脚本默认容忍连续 `FATAL_MAX_RETRIES`（5）次致命类错误才停止；`docker-compose.yml` 里 `restart: on-failure` 还会在真停止后自动重启容器，两层兜底基本可以做到挂机不中断。若确属配置错误，日志会连续报同样的问题——改好 `.env` 再重启即可。
- **`LimitExceeded` 重试几次后停止**：免费额度用完了（当前 Always Free A1 为 **2 核 / 12 GB** 总配额，默认会重试 5 次才认命）。降低 `OCPUS`/`MEMORY_GB`，或删除已有 A1 实例再试。
- **`NotAuthenticated`**：私钥 / 指纹 / 用户 OCID / region 不匹配。
- **`NotAuthorizedOrNotFound`**：`COMPARTMENT_ID`/`SUBNET_ID`/`IMAGE_ID` 里有 OCID 和 region 对不上。
- **别把重试间隔调成几秒**：不会更快抢到，只会被 429 限流，之后反而更难抢。

## 参照项目

- [deeplabua/oci-arm-catcher](https://github.com/deeplabua/oci-arm-catcher)（错误分类与多 AD 轮询）
- [lucasforster1108-boop/oracle-snatch](https://github.com/lucasforster1108-boop/oracle-snatch)（Python + oci SDK 范式）
- [FBX-Dev/oracle-cloud-a1-grab](https://github.com/FBX-Dev/oracle-cloud-a1-grab)（三可用域轮询）
- [Nyamort/oracle-freetier-instance-creation](https://github.com/Nyamort/oracle-freetier-instance-creation)（Docker 部署范式）

## 免责声明

本项目只调用 Oracle 官方 OCI API，用你自己的密钥、在礼貌的间隔上重试，与在控制台手动操作无异。请自行遵守 Oracle 的服务条款与免费额度限制。MIT License。
