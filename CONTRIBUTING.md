# Dawn HIS 开源贡献指南

感谢参与 Dawn HIS 开源内核建设。本项目采用 **Open-Core** 模式：开源内核（Core）必须能够脱离任何商业扩展独立编译、迁移、测试与运行。提交代码前请阅读本指南、`MEDICAL_DISCLAIMER.md`、`SECURITY.md` 与 `CODE_OF_CONDUCT.md`。

## 1. 参与方式与行为准则

- 提交 Issue 前先搜索是否已有相同问题；**严禁在任何公开 Issue、PR、评论、日志或截图中包含真实患者 PII/PHI、真实姓名、证件号、手机号、病历号、原始生产日志或数据库转储**。
- 故障反馈请使用 `.github/ISSUE_TEMPLATE/bug_report.md` 模板，并通过 `python3 manage.py dawn_repro_export --request-id <X-Request-Id> -o repro.json` 导出零 PII 合成复现包。
- 讨论技术方案时优先使用合成样例与最小复现；安全漏洞请按 `SECURITY.md` 走私密上报流程，切勿公开披露。
- 尊重临床安全：任何会削弱人工在环、审计链、权限隔离、签名校验或熔断机制的改动都不应合并。

## 2. Open-Core 架构铁律

### 2.1 Core 与 Enterprise 单向依赖

1. **只允许 `Enterprise → Core`**：商业扩展只能通过 Core 公开的 `facade / dto / exceptions / 版本化契约` 接入，禁止导入 Core 私有 `models / services / migrations`。
2. **Core 禁止反向依赖任何商业扩展**：`backend/apps` 与 `frontend/src` 中严禁出现 `enterprise`、`apps.enterprise`、`dawn_enterprise`、`commercial`、`vendor_*`、`insurance_national`、`gm_hsm` 等导入、动态 `importlib` 探测或硬编码路径。
3. **纯 Core 可独立运行**：移除全部商业扩展后，挂号/就诊 → 医嘱开立与安全审方 → 排程与给药 → 检验检查 → 收费与日结的临床闭环必须完整可跑通；缺失扩展时走确定性回退。
4. **扩展通过显式注册挂载**：通过 Gateway 组合根、事件订阅或扩展契约注册；扩展故障只能触发自身熔断，不得阻塞 Core 事务。

### 2.2 单向 DAG 与 Facade 边界

模块依赖遵循 `scripts/check_v3_gates.py` 中登记的严格单向 DAG：

`kernel → realtime / patient_resource / emr / orders_med / diagnostics / billing / ai_twin / interop_research`（各自仅依赖登记的上游模块）。

- 跨模块导入只允许目标模块的 `facade`、`dto`、`exceptions`；禁止导入其他模块的 `models`、`services`、`views` 或模块根。
- 新增业务模块目录前必须先更新门禁白名单并经过维护者评审；`backend/apps/gateway` 为唯一组合根，允许编排调用各模块 facade。
- 模块内测试放 `<module>/tests/`，集成测试放 `backend/apps/gateway/tests/`。

### 2.3 450 行硬红线

- 所有非迁移 `.py` / `.ts` / `.vue` 文件（含空行）**严格 ≤ 450 行**；`backend/apps/**/migrations/` 除外。
- 禁止用压缩多语句一行、丢弃空行或拆分无意义空壳规避红线；超限文件应合理拆分为 service/helper/dto/subcomponent，并保持单一职责。
- `scripts/check_v3_gates.py` 自身保持精炼（≤ 440 行）。

### 2.4 稳定契约

- 已冻结的 `event_v1`、`patient_context_v1`、`micro_plugin_dsl_v1`、`hw_bridge_v1`、`airgap_manifest_v1` 契约破坏性变更必须升级版本，并为旧版本保留兼容窗口。
- 非必要不改业务逻辑；提交应聚焦单一主题，附带单测与必要的契约说明。
- 严禁在代码、测试、脚本或配置中写入真实患者数据、真实密钥、内部路径或未脱敏日志。

## 3. 本地开发与 5 项硬门禁

### 3.1 环境准备

```bash
cd backend
python3 -m pip install -r requirements.txt
cd ../frontend && npm install
```

### 3.2 运行 5 项架构与安全硬门禁

```bash
# 在仓库根目录执行：必须 5 项全部 0 违规 PASS
python3 scripts/check_v3_gates.py
```

门禁内容：

1. **450 行红线**：扫描 `backend/apps`、`backend/dawn_his`、`frontend/src`（排除 `migrations/`）。
2. **单向 DAG + Facade 边界**：AST 扫描禁止跨模块越界导入与未登记模块。
3. **许可证与医疗免责声明**：校验根目录 `LICENSE`（Apache License 2.0）与 `MEDICAL_DISCLAIMER.md` 存在且非空。
4. **Core → Enterprise 反向导入扫描**：AST/源码扫描 `backend/apps` 与 `frontend/src`，禁止任何商业扩展包路径。
5. **微插件示例与种子 DSL 静态安全扫描**：加载 `DEMO_CARDIOLOGY_PLUGIN_DSL` 并扫描仓库内 `*plugin*.dsl.json`，校验字段白名单、注入标签、危险运算符/属性访问与 AST 深度 ≤ 8。

### 3.3 运行测试（SQLite 快速单测与 PG17 回归）

```bash
# SQLite 内存库快速单测（含门禁负例自测）
cd backend && DAWN_DB_ENGINE=sqlite pytest -q apps/gateway/tests/test_v31_gates.py

# 全量 SQLite 单测
cd backend && DAWN_DB_ENGINE=sqlite pytest -q

# PostgreSQL 17 回归（需可用的 PG17 测试库）
cd backend && DAWN_DB_ENGINE=postgresql \
  DATABASE_URL=postgres://dawn:dawn@127.0.0.1:5432/dawn_his_test \
  pytest -q

# 前端类型检查与生产构建
cd frontend && npm run typecheck && npm run build
```

CI 以 SQLite/PG17 测试、5 项硬门禁、前端类型检查与构建作为合并条件；新增依赖还须通过许可证兼容性核查（禁止 GPL/AGPL/SSPL 等强传染许可）。

## 4. 微插件贡献流程

1. **优先声明式 DSL**：微插件必须为 `micro_plugin_dsl_v1` JSON，仅使用白名单顶层字段、组件 `metric_card/trend_table/alert_banner/draft_action`、白名单表达式函数 `min/max/abs/round/count/latest/exists/coalesce/avg/sum/get`、安全运算符与 `draft_templates` 候选草稿。
2. **禁止能力**：禁止任意 JS/Python/SQL/HTML/网络/文件访问，禁用 `eval/exec/import/__proto__/../`，禁止内联 `<script>`/事件属性；AST 深度 ≤ 8，表达式长度/执行步数/集合长度/耗时/体积遵守 DSL 硬限。可疑表达式或危险输入会被 `validate_plugin_dsl` 拒绝并审计。
3. **提供样例与安全验证**：示例文件命名 `*plugin*.dsl.json`，提交前运行门禁检查 5，并在合成脱敏样例 `SYNTHETIC_PATIENT_SAMPLE` 上验证预览。
4. **临床安全**：只读展示 + 候选草稿；高危动作必须 `requires_confirmation: true` 并保持人工确认；不得设计自动落库动作。
5. **治理级别**：新插件默认 `PRIVATE`，按 `PRIVATE → DEPT_SHARED → HOSPITAL_APPROVED` 逐级审批，修改 DSL 自动降级回 `PRIVATE` 并重置审批，需保留审计与熔断（`trip/restore`）说明。
6. **测试**：为 DSL 校验、熔断、越权与幂等补充单测（可用 SQLite），并在 PG17 上跑通相关集成测试。

## 5. 外设适配器与 `hw_bridge_v1` 贡献流程

1. **冻结协议**：必须实现 `hw_bridge_v1`：仅监听 `127.0.0.1/::1/Unix socket`，严格校验 `Host/Origin/Content-Type`，禁止 `Access-Control-Allow-Origin: *`，响应 `Cache-Control: no-store`。
2. **安全动作集**：仅实现/声明标准动作 `ping/device.list/printer.print/scanner.scan/card.read/pad.sign`；新增动作须提升 minor、声明能力检测并更新测试向量，未实现返回 `501 HW_ACTION_UNSUPPORTED`，不得静默降级语义。
3. **配对与幂等**：一次性 32 字节随机配对令牌仅存哈希、TTL ≤ 60s；会话令牌 TTL ≤ 8h 可吊销；每次请求携带 `X-Dawn-Pair-Session` 与 `X-Dawn-Request-Id`，同会话 + 同 `request_id` 缓存幂等响应 ≥ 5 分钟，冲突返回 `409 HW_REQUEST_ID_CONFLICT`。
4. **贡献内容**：提交适配器代码（≤ 450 行）、跨平台样例（桌面/Android/ArkWeb 按需）、负例测试（Host/Origin 伪造、重放、超大 body、未知字段、冲突请求）与医院现场部署说明（驱动来源、固件版本、离线安装包校验方式）。
5. **医院真实设备验证**：不得在公开仓库提交真实设备证书、内网地址、患者打印样例或医院签名；仅提交脱敏配置模板与合成测试数据。外设适配器作为扩展/可选包交付时，必须保证缺失时不阻塞 Core 临床主流程。

## 6. 提交 PR 检查清单

- [ ] `python3 scripts/check_v3_gates.py` 5 项全部 PASS。
- [ ] `cd backend && DAWN_DB_ENGINE=sqlite pytest -q` 通过；涉及迁移/并发/事件/锁序的改动已跑 PG17 回归。
- [ ] `cd frontend && npm run typecheck && npm run build` 通过，且无新增 `<style>` 或 `v-html`。
- [ ] 无任何真实 PII/PHI、密钥、口令、内网地址、真实日志或内部路径。
- [ ] 新文件 ≤ 450 行；新增模块/DSL/外设动作已同步契约与测试。
- [ ] 提交信息清晰说明变更目的、影响范围与回滚方式；涉及 AI/临床安全改动附人工在环与审计说明。

再次感谢你为开源医疗信息化与临床安全贡献力量！
