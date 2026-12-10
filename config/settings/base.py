"""
Django settings for the Sloty project.
"""

import os
from datetime import timedelta
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent.parent

load_dotenv(BASE_DIR / ".env")


def env_bool(name: str, default: bool = False) -> bool:
    value = os.environ.get(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def env_int(name: str, default: int) -> int:
    value = os.environ.get(name)
    if value is None or not value.strip():
        return default
    try:
        return int(value)
    except ValueError:
        return default


def env_float(name: str, default: float) -> float:
    value = os.environ.get(name)
    if value is None or not value.strip():
        return default
    try:
        return float(value)
    except ValueError:
        return default


SECRET_KEY = os.environ.get("SECRET_KEY")

DEBUG = env_bool("DEBUG", default=False)

SQL_QUERY_STATS_ENABLED = env_bool("SQL_QUERY_STATS_ENABLED", default=False)
SQL_QUERY_STATS_VERBOSE = env_bool("SQL_QUERY_STATS_VERBOSE", default=False)
SQL_QUERY_STATS_SLOW_QUERY_MS = env_float("SQL_QUERY_STATS_SLOW_QUERY_MS", 100)
SQL_QUERY_STATS_WARN_QUERY_COUNT = env_int("SQL_QUERY_STATS_WARN_QUERY_COUNT", 1)
SQL_QUERY_STATS_SLOW_REQUEST_MS = env_float("SQL_QUERY_STATS_SLOW_REQUEST_MS", 500)
SQL_QUERY_STATS_MAX_QUERY_SAMPLES = env_int("SQL_QUERY_STATS_MAX_QUERY_SAMPLES", 5)
SQL_QUERY_STATS_MAX_SQL_LENGTH = env_int("SQL_QUERY_STATS_MAX_SQL_LENGTH", 500)

ALLOWED_HOSTS = [
    host.strip()
    for host in os.environ.get("ALLOWED_HOSTS", "").split(",")
    if host.strip()
]

DJANGO_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
]

THIRD_PARTY_APPS = [
    "django_extensions",
    "corsheaders",
    "safedelete",
    "rest_framework",
    "drf_spectacular",
    "rest_framework_simplejwt",
    "django_filters",
    "phonenumber_field",
]

APPS = [
    "apps.accounts.apps.AccountsConfig",
    "apps.profiles.apps.ProfilesConfig",
    "apps.common.apps.CommonConfig",
    "apps.clubs.apps.ClubsConfig",
    "apps.players.apps.PlayersConfig",
    "apps.images.apps.ImagesConfig",
    "apps.courts.apps.CourtsConfig",
    "apps.bookings.apps.BookingsConfig",
    "apps.transactions.apps.TransactionsConfig",
    "apps.settlements.apps.SettlementsConfig",
    "apps.audit.apps.AuditConfig",
    "apps.dashboard.apps.DashboardConfig",
    "apps.reports.apps.ReportsConfig",
]

DEBUG_APPS = []

INSTALLED_APPS = DJANGO_APPS + THIRD_PARTY_APPS + APPS + DEBUG_APPS

AUTH_USER_MODEL = "accounts.User"
PHONENUMBER_DEFAULT_REGION = "EG"
PHONENUMBER_DB_FORMAT = "E164"

REST_FRAMEWORK = {
    "DEFAULT_AUTHENTICATION_CLASSES": (
        "rest_framework_simplejwt.authentication.JWTAuthentication",
    ),
    "DEFAULT_SCHEMA_CLASS": "drf_spectacular.openapi.AutoSchema",
    "DEFAULT_PERMISSION_CLASSES": ("rest_framework.permissions.IsAuthenticated",),
    "DEFAULT_PAGINATION_CLASS": ("rest_framework.pagination.PageNumberPagination"),
    "EXCEPTION_HANDLER": "apps.common.exceptions.sloty_exception_handler",
    "PAGE_SIZE": 20,
}

JWT_ACCESS_TOKEN_MINUTES = env_int("JWT_ACCESS_TOKEN_MINUTES", 60)
JWT_REFRESH_TOKEN_DAYS = env_int("JWT_REFRESH_TOKEN_DAYS", 7)

SIMPLE_JWT = {
    "ACCESS_TOKEN_LIFETIME": timedelta(minutes=JWT_ACCESS_TOKEN_MINUTES),
    "REFRESH_TOKEN_LIFETIME": timedelta(days=JWT_REFRESH_TOKEN_DAYS),
    "AUTH_HEADER_TYPES": ("Bearer",),
    "CHECK_REVOKE_TOKEN": True,
}

DB_ENGINE = os.environ.get("DB_ENGINE", "sqlite").strip().lower()

if DB_ENGINE in {"postgres", "postgresql"}:
    database_options = {}
    if os.environ.get("DB_SSLMODE"):
        database_options["sslmode"] = os.environ["DB_SSLMODE"]

    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.postgresql",
            "NAME": os.environ.get("DB_NAME"),
            "USER": os.environ.get("DB_USER"),
            "PASSWORD": os.environ.get("DB_PASSWORD"),
            "HOST": os.environ.get("DB_HOST"),
            "PORT": os.environ.get("DB_PORT"),
            "OPTIONS": database_options,
        }
    }
else:
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.sqlite3",
            "NAME": BASE_DIR / "db.sqlite3",
        }
    }

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "corsheaders.middleware.CorsMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.locale.LocaleMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "apps.common.middleware.SQLQueryStatsMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "handlers": {
        "console": {
            "class": "logging.StreamHandler",
        },
    },
    "loggers": {
        "sloty.sql": {
            "handlers": ["console"],
            "level": "INFO",
            "propagate": False,
        },
    },
}

ROOT_URLCONF = "config.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.debug",
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    },
]

WSGI_APPLICATION = "config.wsgi.application"

AUTH_PASSWORD_VALIDATORS = [
    {
        "NAME": (
            "django.contrib.auth.password_validation."
            "UserAttributeSimilarityValidator"
        ),
    },
    {
        "NAME": ("django.contrib.auth.password_validation.MinimumLengthValidator"),
    },
    {
        "NAME": ("django.contrib.auth.password_validation.CommonPasswordValidator"),
    },
    {
        "NAME": ("django.contrib.auth.password_validation.NumericPasswordValidator"),
    },
]

LANGUAGE_CODE = "en-us"

LOCALE_PATHS = [BASE_DIR / "locale"]

TIME_ZONE = "Africa/Cairo"

USE_I18N = True

USE_TZ = True

STATIC_URL = "static/"

BACKEND_RELEASE_METADATA_PATH = os.environ.get(
    "BACKEND_RELEASE_METADATA_PATH",
    "/etc/sloty/backend-release.json",
)

# Public court-image delivery is served directly by Cloudflare/R2.  These
# settings intentionally do not configure Django media storage or proxy bytes.
R2_ENDPOINT = os.environ.get("R2_ENDPOINT", "").strip()
R2_ACCESS_KEY_ID = os.environ.get("R2_ACCESS_KEY_ID", "").strip()
R2_SECRET_ACCESS_KEY = os.environ.get("R2_SECRET_ACCESS_KEY", "").strip()
R2_BUCKET_IMAGE = os.environ.get("R2_BUCKET_IMAGE", "").strip()
IMAGES_PUBLIC_BASE_URL = (
    os.environ.get("IMAGES_PUBLIC_BASE_URL", "").strip().rstrip("/")
)
# Player payment-proof screenshots live in a separate PRIVATE bucket. They are
# never public: staff/owner read them through short-lived presigned URLs.
R2_BUCKET_PAYMENT_PROOF = os.environ.get("R2_BUCKET_PAYMENT_PROOF", "").strip()
PAYMENT_PROOF_URL_TTL_SECONDS = env_int("PAYMENT_PROOF_URL_TTL_SECONDS", 900)

# Upload limits apply to decoded source images before the two permanent WebP
# variants are generated.  They are configurable for operations but centralized
# so API and processing code do not carry divergent magic numbers.
IMAGE_MAX_UPLOAD_BYTES = env_int("IMAGE_MAX_UPLOAD_BYTES", 10 * 1024 * 1024)
IMAGE_MAX_WIDTH = env_int("IMAGE_MAX_WIDTH", 8192)
IMAGE_MAX_HEIGHT = env_int("IMAGE_MAX_HEIGHT", 8192)
IMAGE_MAX_PIXELS = env_int("IMAGE_MAX_PIXELS", 40_000_000)

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
