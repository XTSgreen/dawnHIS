"""
pytest 全局夹具基础。

默认使用 DAWN_DB_ENGINE=sqlite（纯内存 SQLite）运行快速单测；
需要 PG17 集成测试时显式覆盖：
    DAWN_DB_ENGINE=postgresql DATABASE_URL=postgres://... pytest
"""

import os

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "dawn_his.settings")
os.environ.setdefault("DAWN_DB_ENGINE", "sqlite")
os.environ.setdefault("DAWN_DEMO_MODE", "true")
os.environ.setdefault("SECRET_KEY", "test-only-secret-key-not-for-production")
