"""
Dawn HIS v3.0 全局配置（洁净脚手架）。

设计要点：
  - 统一医院营业日时区：Asia/Shanghai + USE_TZ=True，时间字段一律 timestamptz。
  - 默认 PostgreSQL 17（DATABASE_URL / POSTGRES_*）；DAWN_DB_ENGINE=sqlite 使用
    纯内存 SQLite，供快速单元测试使用。
  - 生产模式（not DAWN_DEMO_MODE）启动期硬校验：拒绝 sim 模拟器地址与默认弱密钥。
  - INSTALLED_APPS 先注册 apps.kernel；后续模块按放行顺序逐个注册。
"""

import os
import urllib.parse
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent


def env_bool(name: str, default: bool = False) -> bool:
    """读取布尔型环境变量。"""
    value = os.environ.get(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def env_list(name: str, default: str = "") -> list[str]:
    """读取逗号分隔的列表型环境变量。"""
    value = os.environ.get(name, default)
    return [item.strip() for item in value.split(",") if item.strip()]


# ---------------------------------------------------------------------------
# 安全、运行模式与调试
# ---------------------------------------------------------------------------
SECRET_KEY = os.environ.get("SECRET_KEY", "dev-only-insecure-secret-key-change-me")
JWT_SECRET_KEY = os.environ.get(
    "JWT_SECRET_KEY", "dev-only-insecure-jwt-secret-change-me"
)
DEBUG = env_bool("DEBUG", False)
ALLOWED_HOSTS = env_list(
    "ALLOWED_HOSTS", "localhost,127.0.0.1,api,edge,realtime,testserver"
)

DEMO_MODE = env_bool("DEMO_MODE", True)
# 生产模式判定开关：未显式设置 DAWN_DEMO_MODE 时沿用 DEMO_MODE
DAWN_DEMO_MODE = env_bool("DAWN_DEMO_MODE", DEMO_MODE)

# ---------------------------------------------------------------------------
# 应用注册：apps.kernel 必须最先注册
# 后续按放行顺序追加：
#   apps.realtime, apps.patient_resource, apps.emr, apps.orders_med,
#   apps.diagnostics, apps.billing, apps.ai_twin, apps.interop_research, apps.gateway
# ---------------------------------------------------------------------------
INSTALLED_APPS = [
    "apps.kernel",
    "apps.realtime",
    "apps.patient_resource",
    "apps.emr",
    "apps.orders_med",
    "apps.diagnostics",
    "apps.billing",
    "apps.ai_twin",
    "apps.interop_research",
    "apps.gateway",
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "rest_framework",
    "corsheaders",
    "drf_spectacular",
]

MIDDLEWARE = [
    "apps.kernel.middleware.RequestIdMiddleware",
    "corsheaders.middleware.CorsMiddleware",
    "django.middleware.security.SecurityMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "dawn_his.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    },
]

WSGI_APPLICATION = "dawn_his.wsgi.application"
ASGI_APPLICATION = "dawn_his.asgi.application"

# ---------------------------------------------------------------------------
# 数据库：默认 PostgreSQL 17；DAWN_DB_ENGINE=sqlite 使用纯内存 SQLite 单测
# ---------------------------------------------------------------------------
def _build_database_config() -> dict:
    engine = os.environ.get("DAWN_DB_ENGINE", "postgresql").strip().lower()
    if engine in {"sqlite", "sqlite3"}:
        return {
            "ENGINE": "django.db.backends.sqlite3",
            "NAME": os.environ.get(
                "DAWN_SQLITE_NAME", os.environ.get("SQLITE_NAME", ":memory:")
            ),
        }

    database_url = os.environ.get("DATABASE_URL", "").strip()
    if database_url:
        parsed = urllib.parse.urlparse(database_url)
        if parsed.scheme not in {"postgres", "postgresql", "postgresql+psycopg"}:
            raise ValueError(f"不支持的 DATABASE_URL scheme: {parsed.scheme or '<empty>'}")
        return {
            "ENGINE": "django.db.backends.postgresql",
            "NAME": parsed.path.lstrip("/")
            or os.environ.get("POSTGRES_DB", "dawn_his"),
            "USER": parsed.username or os.environ.get("POSTGRES_USER", "dawn"),
            "PASSWORD": urllib.parse.unquote(parsed.password)
            if parsed.password
            else os.environ.get("POSTGRES_PASSWORD", "dawn"),
            "HOST": parsed.hostname or os.environ.get("POSTGRES_HOST", "db"),
            "PORT": str(parsed.port or os.environ.get("POSTGRES_PORT", "5432")),
            "CONN_MAX_AGE": 0,
        }

    return {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": os.environ.get("POSTGRES_DB", "dawn_his"),
        "USER": os.environ.get("POSTGRES_USER", "dawn"),
        "PASSWORD": os.environ.get("POSTGRES_PASSWORD", "dawn"),
        "HOST": os.environ.get("POSTGRES_HOST", "db"),
        "PORT": os.environ.get("POSTGRES_PORT", "5432"),
        "CONN_MAX_AGE": 0,
    }


DATABASES = {"default": _build_database_config()}

AUTH_USER_MODEL = "kernel.StaffUser"

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

# ---------------------------------------------------------------------------
# 国际化与时区：统一医院营业日 Asia/Shanghai，所有时间存储为 timestamptz
# ---------------------------------------------------------------------------
LANGUAGE_CODE = "zh-hans"
TIME_ZONE = "Asia/Shanghai"
USE_I18N = True
USE_TZ = True

STATIC_URL = "static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

# ---------------------------------------------------------------------------
# DRF 与 OpenAPI
# ---------------------------------------------------------------------------
REST_FRAMEWORK = {
    "DEFAULT_AUTHENTICATION_CLASSES": [
        "apps.kernel.authentication.JWTAuthentication",
        "rest_framework.authentication.SessionAuthentication",
    ],
    "DEFAULT_PERMISSION_CLASSES": [
        "rest_framework.permissions.AllowAny",
    ],
    "EXCEPTION_HANDLER": "dawn_his.exceptions.exception_handler",
    "DEFAULT_SCHEMA_CLASS": "drf_spectacular.openapi.AutoSchema",
    "DEFAULT_PAGINATION_CLASS": "rest_framework.pagination.LimitOffsetPagination",
    "PAGE_SIZE": 50,
}

SPECTACULAR_SETTINGS = {
    "TITLE": "Dawn HIS API",
    "DESCRIPTION": "Dawn HIS v3.0 洁净脚手架 OpenAPI 契约",
    "VERSION": "3.0.0",
    "SERVE_INCLUDE_SCHEMA": False,
    "COMPONENT_SPLIT_REQUEST": True,
}

# ---------------------------------------------------------------------------
# CORS / JWT
# ---------------------------------------------------------------------------
CORS_ALLOW_ALL_ORIGINS = DEBUG or DAWN_DEMO_MODE
CORS_ALLOWED_ORIGINS = env_list(
    "CORS_ALLOWED_ORIGINS", "http://localhost:8080,http://127.0.0.1:8080"
)
JWT_ALGORITHM = "HS256"
JWT_EXPIRE_MINUTES = int(os.environ.get("JWT_EXPIRE_MINUTES", "60"))
PATIENT_IDENTITY_PUBLIC_KEY = os.environ.get("DAWN_PATIENT_IDENTITY_PUBLIC_KEY", "").replace("\\n", "\n")
PATIENT_EMPI_PEPPER = os.environ.get("DAWN_PATIENT_EMPI_PEPPER", "")
PATIENT_EMPI_ENCRYPTION_KEY = os.environ.get("DAWN_PATIENT_EMPI_ENCRYPTION_KEY", "")
PATIENT_ED_APPROVERS = env_list("DAWN_PATIENT_ED_APPROVERS")
PATIENT_MEDICAL_RECORDS_ADMINS = env_list("DAWN_PATIENT_MEDICAL_RECORDS_ADMINS")
PATIENT_MPI_REVIEWERS = env_list("DAWN_PATIENT_MPI_REVIEWERS")
PATIENT_TRIAGE_REVIEWERS = env_list("DAWN_PATIENT_TRIAGE_REVIEWERS")
PATIENT_SCHEDULE_MANAGERS = env_list("DAWN_PATIENT_SCHEDULE_MANAGERS")

# ---------------------------------------------------------------------------
# 外部系统与 AI 端点
# ---------------------------------------------------------------------------
SIM_BASE_URL = os.environ.get("SIM_BASE_URL", "http://sim:8090")
AI_DEFAULT_BASE_URL = os.environ.get("AI_DEFAULT_BASE_URL", "http://sim:8090/v1")
AI_DEFAULT_MODEL = os.environ.get("AI_DEFAULT_MODEL", "dawn-med-14b-ft")
AI_DEFAULT_API_KEY = os.environ.get("AI_DEFAULT_API_KEY", "local-demo-key")
AI_TIMEOUT_MS = int(os.environ.get("AI_TIMEOUT_MS", "8000"))
RESEARCH_PSEUDO_SALT = os.environ.get("RESEARCH_PSEUDO_SALT", "change-me-research-salt")
RESEARCH_EXPORT_DIR = os.environ.get("RESEARCH_EXPORT_DIR", "")
RESEARCH_DEIDENT_POLICY_VERSION = os.environ.get("RESEARCH_DEIDENT_POLICY_VERSION", "DEIDENT_V1")
RESEARCH_SMALL_CELL_THRESHOLD = int(os.environ.get("RESEARCH_SMALL_CELL_THRESHOLD", "5"))
FHIR_RATE_LIMIT_PER_MINUTE = int(os.environ.get("FHIR_RATE_LIMIT_PER_MINUTE", "120"))
HL7_RATE_LIMIT_PER_MINUTE = int(os.environ.get("HL7_RATE_LIMIT_PER_MINUTE", "120"))
HL7_RETRY_BASE_SECONDS = int(os.environ.get("HL7_RETRY_BASE_SECONDS", "2"))
HL7_MAX_ATTEMPTS = int(os.environ.get("HL7_MAX_ATTEMPTS", "5"))
BILLING_CHANNEL_HMAC_SECRET = (
    os.environ.get("DAWN_BILLING_CHANNEL_SECRET", "").strip()
    or os.environ.get("BILLING_CHANNEL_HMAC_SECRET", "").strip()
)
BILLING_CHANNEL_BASE_URL = (
    os.environ.get("DAWN_BILLING_CHANNEL_BASE_URL", "").strip()
    or os.environ.get("BILLING_CHANNEL_BASE_URL", "").strip()
)

# ---------------------------------------------------------------------------
# 生产模式启动期硬校验（F5-T22）：拒绝 sim 地址与默认弱密钥
# ---------------------------------------------------------------------------
_INSECURE_SECRET_DEFAULTS = {
    "",
    "dev-only-insecure-secret-key-change-me",
    "dev-only-insecure-jwt-secret-change-me",
    "dev-only-insecure-jwt-secret-key-change-me",
    "replace-with-production-secret-key",
    "change-me-to-a-random-50-char-secret",
    "change-me-research-salt",
    "change-me",
    "changeme",
}


def validate_production_security() -> None:
    if DAWN_DEMO_MODE:
        return

    from django.core.exceptions import ImproperlyConfigured

    secrets = {
        "SECRET_KEY": SECRET_KEY,
        "JWT_SECRET_KEY": JWT_SECRET_KEY,
        "RESEARCH_PSEUDO_SALT": RESEARCH_PSEUDO_SALT,
    }
    for name, value in secrets.items():
        text = str(value or "").strip()
        if len(text) < 16 or text.lower() in _INSECURE_SECRET_DEFAULTS:
            raise ImproperlyConfigured(
                f"生产模式必须为 {name} 配置至少 16 位且非默认占位值的强随机密钥。"
            )

    for name, value in (
        ("SIM_BASE_URL", SIM_BASE_URL),
        ("AI_DEFAULT_BASE_URL", AI_DEFAULT_BASE_URL),
    ):
        raw = str(value or "").strip()
        parsed = urllib.parse.urlparse(raw)
        host = (parsed.hostname or "").strip().lower()
        lowered = raw.lower()
        if (
            not raw
            or host == "sim"
            or lowered in {"sim", "sim:8090"}
            or "sim:8090" in lowered
            or "//sim" in lowered
        ):
            raise ImproperlyConfigured(
                f"生产模式禁止 {name} 指向模拟器地址（sim）；请配置真实医院集成端点。"
            )


_validate_production_config = validate_production_security
validate_production_security()

# ---------------------------------------------------------------------------
# 实时总线（模块 02 接入后使用）
# ---------------------------------------------------------------------------
REALTIME_SESSION_TTL_SECONDS = int(
    os.environ.get("REALTIME_SESSION_TTL_SECONDS", "28800")
)
REALTIME_ONLINE_THRESHOLD_SECONDS = int(
    os.environ.get("REALTIME_ONLINE_THRESHOLD_SECONDS", "90")
)
