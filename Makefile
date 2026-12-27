# ============================================================
# Dawn HIS 常用命令入口
# 用法：make <目标>
# ============================================================

.PHONY: up down logs ps test seed reset export-offline config

# 一键构建并启动全部服务（http://localhost:8080）
up:
	docker compose up -d --build

# 停止并移除容器（保留数据卷）
down:
	docker compose down

# 实时跟踪日志（最近 200 行）
logs:
	docker compose logs -f --tail=200

# 查看服务状态
ps:
	docker compose ps

# 运行后端核心内核单元测试
test:
	docker compose run --rm api python -m pytest apps/kernel/tests -v

# 幂等初始化（migrate + btree_gist + 默认角色/账号 + 种子数据）
seed:
	docker compose run --rm api python manage.py dawn_bootstrap

# 彻底重置（含数据卷）
reset:
	docker compose down -v
	docker compose up -d --build

# 导出离线交付包（镜像 tar + 部署文件）
export-offline:
	bash scripts/export-offline-bundle.sh

# 校验 compose 语法（不拉起容器）
config:
	docker compose config --quiet
