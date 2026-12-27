## 改动说明

<!-- 简述问题背景、改动目标与实现方式。涉及临床安全、权限、审计、收费、AI 护栏或外设桥时请重点说明。 -->

## 影响范围

- [ ] 后端模块 / 数据库迁移
- [ ] 前端工作站 / 公共大屏
- [ ] 部署编排 / 离线气隙发布
- [ ] 文档 / 治理文件
- [ ] 仅测试或内部重构

回滚方式与风险说明：

## 校验清单

- [ ] `python3 scripts/check_v3_gates.py` 5 项全部 PASS
- [ ] `python3 scripts/airgap_pack.py --verify-self-test` 通过
- [ ] `cd backend && python3 manage.py makemigrations --check --dry-run` 通过
- [ ] `cd backend && DAWN_DB_ENGINE=sqlite pytest -q` 全量通过
- [ ] `cd frontend && npm run typecheck && npm run build` 通过
- [ ] 前端源码无新增 `<style>` 或 `v-html`
- [ ] 涉及 PostgreSQL 特性、并发或锁序的改动已在 PostgreSQL 17 上回归

## 隐私与安全红线声明

- [ ] 我已确认本次改动**不包含**任何真实患者数据（姓名、证件号、手机号、病历号、影像/检验原文等）或真实医疗机构敏感信息。
- [ ] 我已确认**不包含**真实密钥、口令、Token、证书、内网地址、服务器日志或数据库转储。
- [ ] 我已确认**不包含**本机绝对路径、内部开发过程记录或指向已移除文档的失效链接。
- [ ] 如涉及问题复现，已使用脱敏合成数据或经人工复核的零 PII 复现包。
- [ ] 如涉及安全漏洞，我已遵循 `SECURITY.md` 通过私密渠道上报，而非在公开 PR 中披露细节。
