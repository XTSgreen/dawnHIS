# Dawn HIS

[![CI](https://github.com/XTSgreen/dawnHIS/actions/workflows/ci.yml/badge.svg)](https://github.com/XTSgreen/dawnHIS/actions/workflows/ci.yml)
[![License](https://img.shields.io/badge/License-Apache%202.0-blue.svg)](LICENSE)
![Python](https://img.shields.io/badge/Python-3.13-3776AB.svg)
![Vue](https://img.shields.io/badge/Vue-3.5-42B883.svg)
![PostgreSQL](https://img.shields.io/badge/PostgreSQL-17-336791.svg)

Dawn HIS 是面向医院信息科与开发者的开源 AI-Native 医院信息系统（HIS）内核，采用 [Apache License 2.0](LICENSE) 发布。项目以可审计、可回退、可离线交付为设计约束，提供从挂号、门诊、住院、医嘱、药房、医技、收费到科研、运营与安全审计的可运行参考实现。

> 本仓库仅包含软件代码、部署编排与合成演示数据。软件定位、临床安全红线与上线验收责任见 [MEDICAL_DISCLAIMER.md](MEDICAL_DISCLAIMER.md)。

## 界面预览

### 门诊医生工作台与临床微插件沙箱

![门诊医生与临床微插件](assets/screenshots/opd-plugin.png)

### 自助挂号机（`hw_bridge_v1` 外设桥接）

![自助挂号机](assets/screenshots/kiosk.png)

<details>
<summary>展开更多工作站截图（登录 / 药房 / 收费）</summary>

#### 统一登录与分角色入口
![统一登录](assets/screenshots/login.png)

#### 药房处方审方与发药
![药房工作台](assets/screenshots/pharmacy.png)

#### 收费结算、医保对账与班次日结
![收费工作台](assets/screenshots/cashier.png)

</details>

## 业务流转与架构

```mermaid
flowchart LR
    Kiosk["自助挂号机 / 候诊大屏 / 取药大屏"] --> Edge["Nginx 统一入口"]
    Client["10 角色临床与管理工作站 (Vue 3)"] --> Edge
    Edge --> API["Django REST / FHIR R4"]
    Edge --> RT["Uvicorn SSE 实时网关"]
    API --> PG["PostgreSQL 17 (双时态 + Outbox + 审计链)"]
    API --> Plugin["声明式微插件沙箱 (AI_HITL)"]
    PG -. "LISTEN / NOTIFY" .-> Worker["dawn_worker (即时投影 + 仿真回收)"]
    Worker --> RT
```

## 技术栈与运行规格

| 维度 | 选型与实测指标 |
| --- | --- |
| 后端内核 | Python 3.13、Django 5.2、DRF、Gunicorn、Uvicorn、SimPy、PyJWT、cryptography |
| 前端工作站 | Vue 3.5、TypeScript、Pinia、Element Plus（按需分包）、Vite 6 |
| 存储与实时总线 | PostgreSQL 17 原生 `LISTEN/NOTIFY` + Outbox（**零 Redis / Kafka / Elasticsearch**） |
| 轻量部署占用 | 6 容器全栈常驻内存约 **380 MiB**，支持单机 Docker 启动与医院内网断网交付 |

## 1. 项目定位

- **面向医院信息科的开放式底座**：核心业务可在无商业扩展的情况下独立运行，便于院内二次开发、集成验证与离线部署。
- **面向开发者的 AI-Native 参考实现**：将双时态事件、临床安全护栏、声明式微插件、外设桥接、密码抽象与离线发布工具整合为可测试的工程基线。
- **明确的工程边界**：核心采用单向依赖与统一 facade 契约；商业合规能力、院内真机适配与知识服务作为可选扩展交付。

## 2. 核心能力

- **10 角色临床与运营闭环**：系统管理员、安全审计员、前台收费、门诊医生、住院医生、护士、药师、医技、运营总监、科研人员十类岗位拥有独立菜单、路由、RBAC 权限与审计边界，覆盖挂号、门诊、住院、医嘱、药房、医技、收费、科研、运营与审计全流程。
- **双时态与审计基线**：事件追加、状态投影与哈希链审计支持历史时刻重建、受控修订、破窗调阅留痕与可验证的数据完整性。
- **PG 原生 `LISTEN/NOTIFY` 实时数据流**：通过 Outbox、Worker 与 Uvicorn ASGI 实时服务推送 SSE，无需 Redis 或 Kafka 等外部消息中间件；支持公共屏脱敏事件与断线补拉。
- **AI-Native 安全护栏**：AI 节点遵循 `DecisionPort → SafetyGuard → ExecutionPort` 链路，支持 `MANUAL / RULE_ENGINE / AI_SHADOW / AI_HITL / AI_AUTO` 模式切换、熔断降级、人工确认与审计；高风险临床动作强制降级到人工在环。
- **医生自然语言声明式安全微插件沙箱**：医生用自然语言提出需求，服务端仅生成 `micro_plugin_dsl_v1` 声明式 JSON（白名单标签、指标卡片、趋势表、提示条与候选草稿），经字段白名单、注入扫描、表达式白名单与 AST 深度限制校验后，在合成脱敏样例上试运行；不支持任意代码、SQL、网络或文件访问。
- **统一本地外设桥协议 `hw_bridge_v1`**：面向读卡器、扫码枪、打印机、语音播报与 UKey 签名等本机外设，约束仅回环监听、Host/Origin 严校验、短时一次性配对令牌、请求幂等与统一动作集（`card.read_id`、`card.read_medicare`、`barcode.scan`、`printer.print_receipt`、`printer.print_label`、`tts.speak`、`ukey.sign`）。
- **可插拔密码抽象**：`CryptoProvider` 按用途拆分 Token 签名、字段加密、摘要与密钥环；内置标准算法套件（HS256、Ed25519、AES-256-GCM、SHA-256），并提供国密 SM2/SM3/SM4 插件接口与可注册 SM2 驱动适配层。
- **断网气隙与零 PII 复现**：`airgap_manifest_v1` 支持 base/app/ai_knowledge/model_weights 四轨差分包、Ed25519 签名、发布序号单调防降级、断电恢复与受控回退令牌；`dawn_repro_export` 可导出局部重编号、相对时间、字段白名单和泄露扫描阻断的 `repro_bundle_v1` 零 PII 复现包。
- **互联互通与可插拔业务**：提供 FHIR R4 受控适配、HL7 v2.5.1 入站、SimPy 温启动数字孪生、科研队列与双人审批脱敏导出等工程组件。

## 3. 30 秒快速启动

### 3.1 前置条件

- Docker Engine 24+ 与 Docker Compose v2
- 建议 4 核 CPU / 8 GB 内存 / 10 GB 可用磁盘

### 3.2 启动

```bash
# 可选：复制环境变量示例并按需调整（不复制也可使用开发默认值）
cp .env.example .env

# 一键构建并启动全部服务
docker compose up -d --build
```

首次启动时 `init` 容器会执行数据库迁移并初始化合成演示数据。启动完成后访问：

**<http://localhost:8080>**

默认编排包含以下服务：

| 服务 | 作用 |
| --- | --- |
| `db` | PostgreSQL 17，开启 `track_commit_timestamp` 支持时态与事件溯源 |
| `init` | 一次性执行迁移与幂等演示种子初始化 |
| `api` | Django REST API（Gunicorn），承载 `/api/v3/` 与 `/fhir/` |
| `worker` | 事件投影与后台回收双环，支持 PostgreSQL 通知唤醒 |
| `realtime` | Uvicorn ASGI 实时推送服务，提供 SSE 长连接 |
| `edge` | Nginx 统一入口，托管前端构建产物并反向代理后端服务 |
| `sim` | 外部系统与本地模型模拟器，仅开发/演示环境启用 |

### 3.3 默认演示入口

| 入口 | 地址 | 说明 |
| --- | --- | --- |
| 统一工作站 | <http://localhost:8080/login> | 10 角色登录与分站工作台 |
| Swagger UI | <http://localhost:8080/api/v3/docs/> | 在线浏览与调试 REST API |
| OpenAPI Schema | <http://localhost:8080/api/v3/schema/> | 机器可读接口契约 |
| 健康检查 | <http://localhost:8080/api/v3/health> | 服务与数据库连通性探针 |
| FHIR R4 网关 | <http://localhost:8080/fhir/r4/> | 受控 FHIR 资源读写与搜索 |
| 自助挂号机 | <http://localhost:8080/kiosk/register> | 公共端挂号演示入口 |
| 候诊大屏 | <http://localhost:8080/screens/queue> | 公共候诊队列展示（零 PII） |
| 取药大屏 | <http://localhost:8080/screens/pharmacy> | 公共取药队列展示（零 PII） |
| 外部系统模拟器 | <http://localhost:8080/sim/> | 仅开发/演示环境，生产编排不启动 |

演示种子创建 10 个合成账号，统一初始口令为 **`DawnHis@2026`**：

| 用户名 | 角色 |
| --- | --- |
| `sysadmin` | 系统管理员 |
| `secauditor` | 安全审计员 |
| `frontdesk` | 前台收费 |
| `outpatientdoc` | 门诊医生 |
| `inpatientdoc` | 住院医生 |
| `nurse` | 责任护士 |
| `pharmacist` | 药师 |
| `technician` | 医技 |
| `opsdirector` | 运营总监 |
| `researcher` | 科研人员 |

### 3.4 生产部署安全提示

- 使用 `docker-compose.prod.yml` 叠加启动，关闭 `sim`、启用 HTTPS（8443）并由外部注入 TLS 证书。
- 替换 `SECRET_KEY`、`JWT_SECRET_KEY`、`POSTGRES_PASSWORD`、`RESEARCH_PSEUDO_SALT`、EMPI 密钥与渠道 HMAC 密钥，禁止使用仓库默认值。
- 设置 `DEMO_MODE=false`、`DAWN_DEMO_MODE=false`、`SKIP_DEMO_SEED=1`，停用或改密全部演示账号。
- 将 `SIM_BASE_URL` 与 `AI_DEFAULT_BASE_URL` 指向院内集成平台或自建推理服务；生产模式会拒绝模拟器地址与弱密钥启动。
- 生产上线前完成真实外设适配、接口联调、备份恢复演练、等保测评与临床安全评审；禁止向任何公开环境导入真实患者数据。

## 4. 架构与目录结构

```text
.
├── backend/
│   ├── dawn_his/            # Django 配置、路由、WSGI/ASGI 入口
│   └── apps/                # 10 个后端业务与运行时模块
├── frontend/                # Vue 3 + TypeScript 多角色工作站与公共大屏
├── simulator/               # LIS/PACS/医保/OpenAI-Compatible 模拟器（仅开发演示）
├── deploy/nginx/            # 开发与生产 TLS 反向代理配置
├── scripts/                 # 门禁检查、四轨气隙打包、离线导出与压测/验收工具
├── .github/                 # CI 工作流、Issue 与 PR 模板
├── docker-compose*.yml      # 开发、生产与内网离线编排及院内 LLM 示例
├── Makefile                 # 常用启动、测试与导出命令入口
└── LICENSE / NOTICE / 合规文档
```

后端由 10 个模块组成，保持严格单向 DAG，跨模块只允许导入目标模块的 `facade`、`dto`、`exceptions`：

| 模块 | 主要职责 | 允许依赖 |
| --- | --- | --- |
| `kernel` | 身份认证、RBAC、事件内核、审计哈希链、密码抽象 | — |
| `realtime` | PostgreSQL `LISTEN/NOTIFY` 唤醒、SSE 推送与终端会话 | `kernel` |
| `patient_resource` | 患者主索引、就诊、挂号、分诊、床位与排班 | `kernel` |
| `emr` | 病历、会诊、质控、院感与归档 | `kernel`、`patient_resource` |
| `orders_med` | 医嘱、审方、护理执行、药房发药与库存 | `kernel`、`patient_resource`、`emr` |
| `diagnostics` | 标本、检验、影像、危急值与报告 | `kernel`、`patient_resource`、`emr`、`orders_med` |
| `billing` | 收费、退费、医保结算、预交金、班次与日结 | `kernel`、`patient_resource`、`orders_med`、`diagnostics` |
| `ai_twin` | AI 插槽、护栏、熔断、微插件 DSL、SimPy 数字孪生 | `kernel`、`patient_resource`、`orders_med` |
| `interop_research` | FHIR R4、HL7 v2.5.1、科研队列与脱敏导出 | `kernel`、`patient_resource`、`emr`、`orders_med`、`diagnostics` |
| `gateway` | 组合根，编排跨模块用例、Outbox Worker 与种子数据 | 各模块 `facade`（唯一豁免导入源） |

## 5. Open-Core 与商业扩展边界

| 范围 | Core 开源内核（Apache 2.0） | Enterprise 商业扩展（独立授权） |
| --- | --- | --- |
| 临床与运营 | 十角色闭环、门诊/住院/医嘱/药房/医技/收费/科研/运营/审计 | 医院特定流程定制与深度实施服务 |
| 实时与集成 | PG 原生实时流、FHIR R4 受控适配、HL7 入站、统一事件与 Outbox | 区域平台/院内集成平台定制适配、专有接口网关 |
| AI 与插件 | 安全护栏、插槽运行模式、声明式微插件 DSL 与合成样例验证 | 院内知识库、专有规则包、模型微调与运营服务 |
| 外设与密码 | `hw_bridge_v1` 协议、密码抽象与国密插件接口 | 院内真机驱动适配、CA/HSM 硬件集成与现场验证 |
| 合规与交付 | 审计链、权限基线、四轨签名气隙包、零 PII 复现包 | 等保/密评咨询、医保国标接口与专项合规交付 |

扩展只能通过 `facade / dto / exceptions` 与版本化契约接入；Core 禁止反向导入或探测任何商业扩展路径，缺失扩展时自动走确定性回退。

请求链路保持清晰：浏览器经 `edge` 进入前端静态资源与反向代理，REST 请求转发至 `api`，SSE 长连接转发至 `realtime`；业务写入通过事件、Outbox 与审计链保持一致，外部系统通过 `sim`（仅演示）或院内集成端点接入。门禁脚本会静态校验模块依赖方向、文件规模与扩展隔离边界。

## 6. 开发与校验命令

```bash
# 5 项架构与安全硬门禁：450 行红线、DAG/Facade、许可证与免责声明、
# Core/Enterprise 隔离、微插件 DSL 安全扫描
python3 scripts/check_v3_gates.py

# 四轨气隙包端到端自测
python3 scripts/airgap_pack.py --verify-self-test

# 后端迁移一致性检查与全量 SQLite 单测
cd backend && python3 manage.py makemigrations --check --dry-run
cd backend && DAWN_DB_ENGINE=sqlite pytest -q

# PostgreSQL 17 回归（需可用的数据库）
cd backend && DAWN_DB_ENGINE=postgresql \
  DATABASE_URL=postgres://dawn:dawn@127.0.0.1:5432/dawn_his_test pytest -q

# 前端类型检查与生产构建
cd frontend && npm run typecheck && npm run build

# 导出零 PII 合成复现包（在受控环境执行，提交前须人工复核）
cd backend && python3 manage.py dawn_repro_export \
  --request-id <X-Request-Id> -o repro.json

# 可选：导出医院内网离线交付包（镜像 tar + 部署文件）
bash scripts/export-offline-bundle.sh
```

公开 Issue 仅接受合成数据与脱敏后的复现包；安全漏洞请勿公开提交，按 [SECURITY.md](SECURITY.md) 私密上报。

GitHub Actions 持续集成包含两个任务：后端任务在真实 PostgreSQL 17 服务容器上运行硬门禁、气隙自测、迁移一致性检查与全量测试；前端任务在 Node 22 上执行类型检查、生产构建以及零 `<style>`/`v-html` 检查。本地提交前建议运行与 CI 相同的命令列表。

## 7. 开源许可与合规链接

| 文件 | 说明 |
| --- | --- |
| [LICENSE](LICENSE) | Apache License 2.0 全文 |
| [NOTICE](NOTICE) | 商标声明与第三方组件致谢 |
| [MEDICAL_DISCLAIMER.md](MEDICAL_DISCLAIMER.md) | 非医疗器械声明、人工在环红线与上线验收责任 |
| [SECURITY.md](SECURITY.md) | 医疗软件安全漏洞私密上报流程 |
| [CONTRIBUTING.md](CONTRIBUTING.md) | 贡献流程、Open-Core 边界与本地校验要求 |
| [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md) | 社区行为准则（Contributor Covenant 2.1） |
| [.github/ISSUE_TEMPLATE/bug_report.md](.github/ISSUE_TEMPLATE/bug_report.md) | 零 PII 缺陷反馈模板 |
| [.github/PULL_REQUEST_TEMPLATE.md](.github/PULL_REQUEST_TEMPLATE.md) | PR 说明与隐私红线检查清单 |
