# Project-wide imports
import os
import sys
from pathlib import Path
from dotenv import load_dotenv
import dj_database_url
import sentry_sdk
import logging
import json
from sentry_sdk.integrations.django import DjangoIntegration
from sentry_sdk.integrations.celery import CeleryIntegration
from sentry_sdk.integrations.logging import LoggingIntegration
from django.core.management.utils import get_random_secret_key
from django.core.exceptions import ImproperlyConfigured
# import mysql.connector.django as mysql
from django.contrib.messages import constants as messages
from datetime import timedelta
from celery.schedules import crontab
from .db_tls import mysql_ssl_configuration

# BASE_DIR definition

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# Env File loading here (no-op in Kubernetes if .env doesn't exist)
dotenv_path = os.path.join(BASE_DIR, ".env")
load_dotenv(dotenv_path)


def env_list(name: str, default: str = ""):
    """
    Read a comma-separated env var into a clean Python list.
    Example: "a,b, c" -> ["a", "b", "c"]
    """
    return [
        item.strip()
        for item in os.environ.get(name, default).split(",")
        if item.strip()
    ]


SECRET_KEY = os.environ.get("DJANGO_SECRET_KEY")

DEBUG = bool(int(os.environ.get("DEBUG", "0")))
DEVELOPMENT_MODE = bool(int(os.environ.get("DEVELOPMENT_MODE", "0")))

ALLOWED_HOSTS = []
ALLOWED_HOSTS.extend(
    filter(
        None,
        os.environ.get("ALLOWED_HOSTS", "").split(","),
    )
)

INTERNAL_IPS = [
    "127.0.0.1",
]

AUTH_USER_MODEL = "accounts.MyUser"

# Application definition

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "storages",
    "debug_toolbar",
    "django_countries",
    "crispy_forms",
    "crispy_bootstrap4",
    "qr_code",
    "django_tables2",
    "bootstrap4",
    "django_bootstrap5",
    "bootstrap_datepicker_plus",
    "django_htmx",
    # Celery
    "django_celery_beat",
    "django_celery_results",
    "celery_progress",
    # "dotenv",
    "formtools",
    # "tailwind",
    # "django_browser_reload",
    "rest_framework",
    "rest_framework.authtoken",
    "corsheaders",
    "rest_framework_simplejwt.token_blacklist",
    "rest_framework_api_key",
    "fontawesomefree",
    "push_notifications",  # Push Notification
    "django.contrib.humanize",
    # Ajax
    "ajax_datatable",
    "jsignature",
    # My Apps
    "enreg",
    "shydro",
    "analytics",
    "entrepot",
    "labo",
    "accounts",
    "ads",
    "facturations",
    # "theme",
    "api",
    "app_settings",
    # "verification",
]


STATICFILES_FINDERS = (
    "django.contrib.staticfiles.finders.FileSystemFinder",
    "django.contrib.staticfiles.finders.AppDirectoriesFinder",
)

PUSH_NOTIFICATIONS_SETTINGS = {
    "FCM_API_KEY": os.environ.get("FCM_API_KEY", ""),
    "GCM_API_KEY": os.environ.get("GCM_API_KEY", ""),
    "APNS_CERTIFICATE": "/path/to/your/certificate.pem",
    "APNS_TOPIC": "com.example.push_test",
    "WNS_PACKAGE_SECURITY_ID": "[your package security id, e.g: 'ms-app://e-3-4-6234...']",
    "WNS_SECRET_KEY": os.environ.get("WNS_SECRET_KEY", ""),
    "WP_PRIVATE_KEY": os.environ.get("WP_PRIVATE_KEY", ""),
    "WP_CLAIMS": {"sub": "mailto: development@example.com"},
}

REST_FRAMEWORK = {
    "DEFAULT_AUTHENTICATION_CLASSES": [
        "rest_framework_simplejwt.authentication.JWTAuthentication",
        "rest_framework.authentication.SessionAuthentication",
    ],
}

SIMPLE_JWT = {
    'ACCESS_TOKEN_LIFETIME': timedelta(minutes=15),
    'REFRESH_TOKEN_LIFETIME': timedelta(days=7),
    'ROTATE_REFRESH_TOKENS': True,
    'BLACKLIST_AFTER_ROTATION': True,
    'ALGORITHM': 'HS256',
    'SIGNING_KEY': SECRET_KEY,
    'AUTH_HEADER_TYPES': ('Bearer',),
    'USER_ID_FIELD': 'id',
    'USER_ID_CLAIM': 'user_id',
    'AUTH_TOKEN_CLASSES': ('rest_framework_simplejwt.tokens.AccessToken',),
}

# API KEY Secret
API_KEY_SECRET = os.environ.get("API_SECRET")

IMPORT_EXPORT_USE_TRANSACTIONS = True

MESSAGE_TAGS = {
    messages.ERROR: "danger",
}

BOOTSTRAP3 = {
    "include_jquery": True,
}

DJANGO_TABLES2_TEMPLATE = "django_tables2/bootstrap4-responsive.html"

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    # Enable gzip compression for faster JSON/HTML transfer
    "django.middleware.gzip.GZipMiddleware",
    # "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django_session_timeout.middleware.SessionTimeoutMiddleware",
    "corsheaders.middleware.CorsMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "accounts.middleware.RequestStoreMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    "debug_toolbar.middleware.DebugToolbarMiddleware",
    "django_htmx.middleware.HtmxMiddleware",
    # "django_browser_reload.middleware.BrowserReloadMiddleware",
]

SESSION_EXPIRE_SECONDS = 1200
SESSION_EXPIRE_AFTER_LAST_ACTIVITY = True
SESSION_EXPIRE_AFTER_LAST_ACTIVITY_GRACE_PERIOD = 20

ROOT_URLCONF = "hydrocarbures.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": ["templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.debug",
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "django.template.context_processors.csrf",
                # Expose Sentry vars to templates for browser SDK
                "hydrocarbures.context_processors.sentry",
            ],
        },
    },
]

WSGI_APPLICATION = "hydrocarbures.wsgi.application"

DATABASE_ROUTERS = ['analytics.router.WarehouseRouter']

# Database
if DEVELOPMENT_MODE is True:
    DATABASES = {
        "default": {
            "NAME": str(os.environ.get("DATABASE_NAME")),
            "ENGINE": "django.db.backends.mysql",
            "USER": str(os.environ.get("DATABASE_USER")),
            "HOST": str(os.environ.get("DATABASE_HOST")),
            "PORT": os.environ.get("DATABASE_PORT"),
            "PASSWORD": str(os.environ.get("DATABASE_PASSWORD")),
            "OPTIONS": {
                "autocommit": True,
                "init_command": "SET sql_mode='STRICT_TRANS_TABLES'",
            },
        },
        "warehouse": {
            "ENGINE": "django.db.backends.postgresql",
            "NAME": "hydro_warehouse",
            "USER": "dw_admin",
            "PASSWORD": os.environ.get("WAREHOUSE_DB_PASSWORD", ""),
            "HOST": "dw-db",
            "PORT": "5432",
        }
    }
else:
    if os.environ.get("DATABASE_HOST") is None:
        raise Exception("DATABASE_HOST environment variable not defined")
    DATABASES = {
        "default": {
            "NAME": str(os.environ.get("DATABASE_NAME")),
            "ENGINE": "django.db.backends.mysql",
            "USER": str(os.environ.get("DATABASE_USER")),
            "HOST": str(os.environ.get("DATABASE_HOST")),
            "PORT": os.environ.get("DATABASE_PORT"),
            "PASSWORD": str(os.environ.get("DATABASE_PASSWORD")),
            "OPTIONS": {
                "autocommit": True,
                "init_command": "SET sql_mode='STRICT_TRANS_TABLES'",
                "ssl": mysql_ssl_configuration(),
            },
            # Keep DB connections open briefly to avoid handshake overhead
            "CONN_MAX_AGE": int(os.environ.get("DB_CONN_MAX_AGE", "60")),
        },
        "warehouse": {
            "ENGINE": "django.db.backends.postgresql",
            "NAME": "hydro_warehouse",
            "USER": "dw_admin",
            "PASSWORD": os.environ.get("WAREHOUSE_DB_PASSWORD", ""),
            "HOST": "dw-db",
            "PORT": "5432",
        }
    }

CRISPY_TEMPLATE_PACK = "bootstrap4"
DJANGO_TABLES2_TEMPLATE = "django_tables2/bootstrap-responsive.html"
CRISPY_ALLOWED_TEMPLATE_PACKS = "bootstrap4"

AUTH_PASSWORD_VALIDATORS = [
    {
        "NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator",
    },
    {
        "NAME": "django.contrib.auth.password_validation.MinimumLengthValidator",
    },
    {
        "NAME": "django.contrib.auth.password_validation.CommonPasswordValidator",
    },
    {
        "NAME": "django.contrib.auth.password_validation.NumericPasswordValidator",
    },
]

LANGUAGE_CODE = "fr-FR"

TIME_ZONE = "Africa/Lubumbashi"
USE_TZ = True
USE_L10N = True

STATIC_URL = "/static/"

STATIC_ROOT = Path(BASE_DIR) / "staticfiles-cdn"

STATICFILES_DIRS = [
    Path(BASE_DIR).joinpath("staticfiles"),
]

from .cdn.conf import *  # noqa

# In local development, {% static %} must point to files served by runserver.
# The cloud storage URL can reference assets that have not been uploaded yet.
if DEBUG:
    STATICFILES_STORAGE = "django.contrib.staticfiles.storage.StaticFilesStorage"

DEFAULT_AUTO_FIELD = "django.db.models.AutoField"

# Sentry
# Read config from environment to support all environments (dev/staging/prod)
SENTRY_DSN = os.environ.get("SENTRY_DSN", "")
SENTRY_ENV = os.environ.get("SENTRY_ENV", "development")
SENTRY_RELEASE = os.environ.get("SENTRY_RELEASE", "")
try:
    SENTRY_TRACES = float(os.environ.get("SENTRY_TRACES_SAMPLE_RATE", "1.0"))
except Exception:
    SENTRY_TRACES = 1.0
try:
    SENTRY_PROFILES = float(os.environ.get("SENTRY_PROFILES_SAMPLE_RATE", "1.0"))
except Exception:
    SENTRY_PROFILES = 1.0

sentry_logging = LoggingIntegration(
    level=logging.INFO,        # capture breadcrumbs from INFO and up
    event_level=logging.ERROR  # send events for ERROR and up
)

sentry_sdk.init(
    dsn=SENTRY_DSN,
    environment=SENTRY_ENV,
    release=SENTRY_RELEASE,
    integrations=[
        DjangoIntegration(),
        CeleryIntegration(),
        sentry_logging,
    ],
    traces_sample_rate=SENTRY_TRACES,
    profiles_sample_rate=SENTRY_PROFILES,
    send_default_pii=True,
)

# Minimal logging to ensure errors still go to console and Sentry picks up breadcrumbs
LOGGING = {
    'version': 1,
    'disable_existing_loggers': False,
    'handlers': {
        'console': {
            'class': 'logging.StreamHandler',
        },
    },
    'root': {
        'handlers': ['console'],
        'level': 'INFO',
    },
}

CORS_ALLOW_ALL_ORIGINS = True

# CSRF_TRUSTED_ORIGINS from env, with fallback to ALLOWED_HOSTS
_csrf_from_env = env_list("CSRF_TRUSTED_ORIGINS")

if _csrf_from_env:
    CSRF_TRUSTED_ORIGINS = _csrf_from_env
else:
    # Build trusted origins from ALLOWED_HOSTS supporting both http and https
    CSRF_TRUSTED_ORIGINS = []
    for host in ALLOWED_HOSTS:
        if host.startswith(("http://", "https://")):
            CSRF_TRUSTED_ORIGINS.append(host)
        else:
            CSRF_TRUSTED_ORIGINS.append(f"http://{host}")
            CSRF_TRUSTED_ORIGINS.append(f"https://{host}")
            # Support common development port
            if host in ["localhost", "127.0.0.1"]:
                CSRF_TRUSTED_ORIGINS.append(f"http://{host}:8000")

# CELERY SETTINGS
# Set CACHE_URL to a Redis database shared by Django workers (for example,
# redis://redis:6379/1). Local development retains Django's in-process cache.
if os.environ.get("CACHE_URL"):
    CACHES = {
        "default": {
            "BACKEND": "django_redis.cache.RedisCache",
            "LOCATION": os.environ["CACHE_URL"],
            "OPTIONS": {"CLIENT_CLASS": "django_redis.client.DefaultClient"},
        }
    }

CELERY_BROKER_URL = os.environ.get("CELERY_BROKER", "redis://redis:6379/0")
CELERY_ACCEPT_CONTENT = ["application/json"]
CELERY_TASK_SERIALIZER = "json"
CELERY_RESULT_SERIALIZER = "json"
CELERY_RESULT_BACKEND = "django-db"
# Conservative defaults for workers running in memory-limited containers.
CELERY_WORKER_CONCURRENCY = int(os.environ.get("CELERY_WORKER_CONCURRENCY", "1"))
CELERY_WORKER_PREFETCH_MULTIPLIER = int(os.environ.get("CELERY_WORKER_PREFETCH_MULTIPLIER", "1"))
CELERY_WORKER_MAX_TASKS_PER_CHILD = int(os.environ.get("CELERY_WORKER_MAX_TASKS_PER_CHILD", "50"))


# EMAIL SETTINGS
# Support for Office 365 or any other SMTP server
EMAIL_BACKEND = os.environ.get("EMAIL_BACKEND", "django.core.mail.backends.smtp.EmailBackend")
EMAIL_HOST = os.environ.get("EMAIL_HOST", "smtp.office365.com")
EMAIL_PORT = int(os.environ.get("EMAIL_PORT", "587"))
EMAIL_USE_TLS = os.environ.get("EMAIL_USE_TLS", "1") == "1"
EMAIL_HOST_USER = os.environ.get("EMAIL_HOST_USER")
EMAIL_HOST_PASSWORD = os.environ.get("EMAIL_HOST_PASSWORD")
DEFAULT_FROM_EMAIL = os.environ.get("DEFAULT_FROM_EMAIL", EMAIL_HOST_USER)
EMAIL_TIMEOUT = 10  # Seconds


MS_TENANT_ID = os.environ.get("MS_TENANT_ID", "")
MS_CLIENT_ID = os.environ.get("MS_CLIENT_ID", "")
MS_CLIENT_SECRET = os.environ.get("MS_CLIENT_SECRET", "")
MS_GRAPH_SENDER = os.environ.get("MS_GRAPH_SENDER", "")





# SECRET DELETION CODE
DELETE_CONFIRMATION_CODE = os.environ.get("DELETE_CONFIRMATION_CODE")
# Audit Log Settings
AUDIT_LOG_ENABLED = True
AUDIT_LOG_EXCLUDE_MODELS = [
    'accounts.auditlog',
    'accounts.useractivitylog',
    'accounts.signaturesmodel',
    'sessions.session',
    'admin.logentry',
    'contenttypes.contenttype',
    'auth.permission',
    'django_celery_results.taskresult',
    'django_celery_beat.periodictask',
    'django_celery_beat.periodictasks',
    'django_celery_beat.crontabschedule',
    'django_celery_beat.intervalschedule',
    'django_celery_beat.solarschedule',
    'django_celery_beat.clockedschedule',
]
def _bounded_audit_setting(name, default, minimum, maximum):
    try:
        value = int(os.environ.get(name, str(default)))
    except ValueError as exc:
        raise ImproperlyConfigured(f'{name} must be an integer.') from exc
    if not minimum <= value <= maximum:
        raise ImproperlyConfigured(f'{name} must be between {minimum} and {maximum}.')
    return value


AUDIT_LOG_RETENTION_DAYS = _bounded_audit_setting('AUDIT_LOG_RETENTION_DAYS', 30, 1, 3650)
AUDIT_LOG_PURGE_HOUR = _bounded_audit_setting('AUDIT_LOG_PURGE_HOUR', 2, 0, 23)
AUDIT_LOG_PURGE_MINUTE = _bounded_audit_setting('AUDIT_LOG_PURGE_MINUTE', 0, 0, 59)
_purge_enabled = os.environ.get('AUDIT_LOG_PURGE_ENABLED', '1').lower()
if _purge_enabled not in ('1', 'true', 'yes', '0', 'false', 'no'):
    raise ImproperlyConfigured('AUDIT_LOG_PURGE_ENABLED must be true or false.')
AUDIT_LOG_PURGE_ENABLED = _purge_enabled in ('1', 'true', 'yes')

CELERY_TIMEZONE = 'Africa/Lubumbashi'

CELERY_BEAT_SCHEDULE = {
    'sync-warehouse-every-6-hours': {
        'task': 'analytics.tasks.sync_cargaison_to_warehouse',
        'schedule': 21600.0,  # 6 hours in seconds
    },
    'purge-expired-jwt-tokens-daily': {
        'task': 'api.tasks.purge_expired_jwt_tokens',
        'schedule': crontab(hour=3, minute=30),
    },
}
if AUDIT_LOG_PURGE_ENABLED:
    CELERY_BEAT_SCHEDULE['purge-logs-daily'] = {
        'task': 'accounts.tasks.purge_old_logs',
        'schedule': crontab(hour=AUDIT_LOG_PURGE_HOUR, minute=AUDIT_LOG_PURGE_MINUTE),
    }
