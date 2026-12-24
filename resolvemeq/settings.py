import os
import logging
from datetime import timedelta
from pathlib import Path

from django.core.exceptions import ImproperlyConfigured
from celery.schedules import crontab

import dj_database_url
from dotenv import load_dotenv
import sentry_sdk
from sentry_sdk.integrations.django import DjangoIntegration
from sentry_sdk.integrations.celery import CeleryIntegration

# Build paths inside the project like this: BASE_DIR / 'subdir'.
BASE_DIR = Path(__file__).resolve().parent.parent

load_dotenv(os.path.join(BASE_DIR, ".env"))

# Sentry Configuration for Error Monitoring
SENTRY_DSN = os.getenv('SENTRY_DSN', '')
if SENTRY_DSN:
    sentry_sdk.init(
        dsn=SENTRY_DSN,
        integrations=[
            DjangoIntegration(),
            CeleryIntegration(),
        ],
        traces_sample_rate=0.1,  # 10% of transactions for performance monitoring
        profiles_sample_rate=0.1,
        environment=os.getenv('ENVIRONMENT', 'production'),
        release=os.getenv('APP_VERSION', '2.0.0'),
        # Filter out sensitive data
        before_send=lambda event, hint: None if 'password' in str(event).lower() else event,
    )

# Quick-start development settings - unsuitable for production
# See https://docs.djangoproject.com/en/4.2/howto/deployment/checklist/

# SECURITY WARNING: don't run with debug turned on in production!
DEBUG = os.getenv("DEBUG", "False").lower() in ("true", "1", "yes")

# SECURITY WARNING: keep the secret key used in production secret!
# No insecure fallback in production: an unset SECRET_KEY must fail startup loudly,
# not silently sign sessions/tokens with a value that's public in this repo's history.
SECRET_KEY = os.getenv("SECRET_KEY", "")
if not SECRET_KEY:
    if DEBUG:
        SECRET_KEY = "django-insecure-dev-only-key-do-not-use-in-production"
    else:
        raise ImproperlyConfigured("SECRET_KEY environment variable must be set when DEBUG=False")

# Encrypts OAuth/API credentials at rest (integrations/models.py) via
# base.encrypted_fields.EncryptedTextField. Default ON when DEBUG is false.
# Generate a key with:
#   python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
# Losing FIELD_ENCRYPTION_KEY makes stored credentials unrecoverable — back it up
# separately from the database.
_enc_env = os.getenv("ENABLE_FIELD_ENCRYPTION", "").strip().lower()
if _enc_env in ("1", "true", "yes"):
    ENABLE_FIELD_ENCRYPTION = True
elif _enc_env in ("0", "false", "no"):
    ENABLE_FIELD_ENCRYPTION = False
else:
    ENABLE_FIELD_ENCRYPTION = not DEBUG
FIELD_ENCRYPTION_KEY = os.getenv("FIELD_ENCRYPTION_KEY", "").strip()
if ENABLE_FIELD_ENCRYPTION:
    if not FIELD_ENCRYPTION_KEY:
        raise ImproperlyConfigured(
            "ENABLE_FIELD_ENCRYPTION is on but FIELD_ENCRYPTION_KEY is missing. "
            "Set FIELD_ENCRYPTION_KEY or disable encryption explicitly."
        )
    try:
        from cryptography.fernet import Fernet

        Fernet(FIELD_ENCRYPTION_KEY.encode() if isinstance(FIELD_ENCRYPTION_KEY, str) else FIELD_ENCRYPTION_KEY)
    except Exception as exc:
        raise ImproperlyConfigured(
            f"FIELD_ENCRYPTION_KEY is invalid for Fernet: {exc}"
        ) from exc

raw_hosts = os.getenv("ALLOWED_HOSTS", "localhost,127.0.0.1")
if raw_hosts == "*":
    if not DEBUG:
        raise ImproperlyConfigured(
            "ALLOWED_HOSTS=* is not permitted when DEBUG is False. "
            "Set an explicit comma-separated host list."
        )
    ALLOWED_HOSTS = ["*"]
else:
    ALLOWED_HOSTS = [h.strip() for h in raw_hosts.split(",") if h.strip()]
    if not DEBUG and not ALLOWED_HOSTS:
        raise ImproperlyConfigured(
            "ALLOWED_HOSTS must be set to an explicit host list when DEBUG is False."
        )
FRONTEND_URL = os.getenv("FRONTEND_URL", "https://app.resolvemeq.net").rstrip("/")
# Silence repeating DisallowedHost emails (scanner noise) while keeping real error emails.
# Django will only email when ADMINS is configured and DEBUG=False.
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "filters": {
        "suppress_transient_db_admin_email": {
            "()": "resolvemeq.logging_filters.SuppressTransientDbAdminEmailFilter",
            "rate_limit_seconds": 3600,
        },
    },
    "handlers": {
        "console": {"class": "logging.StreamHandler"},
        "null": {"class": "logging.NullHandler"},
        "mail_admins": {
            "level": "ERROR",
            "class": "django.utils.log.AdminEmailHandler",
            "include_html": True,
            "filters": ["suppress_transient_db_admin_email"],
        },
    },
    "loggers": {
        # Keep admin emails for genuine server errors.
        "django.request": {
            "handlers": ["mail_admins", "console"],
            "level": "ERROR",
            "propagate": False,
        },
        # Do not email admins for invalid Host header noise (bots/scanners).
        "django.security.DisallowedHost": {
            # Drop noisy stack traces from scanners probing random Host headers / .env paths.
            "handlers": ["null"],
            "level": "ERROR",
            "propagate": False,
        },
    },
}
# Application definition

INSTALLED_APPS = [
    "jazzmin",
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    'corsheaders',
    'rest_framework',
    'rest_framework_simplejwt.token_blacklist',
    "drf_yasg",
    "core",
    "tickets",
    "solutions",
    "knowledge_base",
    "automation",
    "integrations",
    "workflows",
    "policies",
    "email_intake",
    "psa",
    'base',
    'monitoring',
    'public_api',
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    # Outermost app middleware: catch DB/DNS failures from auth + every API view.
    "resolvemeq.middleware.TransientDatabaseErrorMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "corsheaders.middleware.CorsMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "resolvemeq.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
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

WSGI_APPLICATION = "resolvemeq.wsgi.application"

# Database
# https://docs.djangoproject.com/en/4.2/ref/settings/#databases

"""
DATABASES = {
    'default': {
        'ENGINE': 'django.db.backends.sqlite3',
        'NAME': BASE_DIR / 'db.sqlite3',
    }
}
"""

_db = {
    'ENGINE': 'django.db.backends.postgresql',
    'NAME': os.getenv('DB_NAME'),
    'USER': os.getenv('DB_USER'),
    'PASSWORD': os.getenv('DB_PASSWORD'),
    'HOST': os.getenv('DB_HOST'),
    'PORT': os.getenv('DB_PORT', '5432'),
}
_db_options = {}
_db_host = os.getenv('DB_HOST') or ''
# Direct db.*.supabase.co is IPv6-only; shared pooler *.pooler.supabase.com supports IPv4 (session mode).
if _db_host.endswith('.supabase.co') or '.pooler.supabase.com' in _db_host:
    _db_options['sslmode'] = 'require'
# Connect via IPv4 when the hostname resolves to IPv6 but the host/Docker network cannot reach it
# ("Network is unreachable"). Set to the A record, e.g. dig +short A db.xxxx.supabase.co
_hostaddr = (os.getenv('DB_HOSTADDR') or '').strip()
if _hostaddr:
    _db_options['hostaddr'] = _hostaddr
if _db_options:
    _db['OPTIONS'] = _db_options

# Supabase pooler (PgBouncer) can terminate connections at any time (deploys/maintenance/limits).
# Avoid reusing stale connections and enable health checks before first query.
_is_supabase_pooler = '.pooler.supabase.com' in _db_host
if _is_supabase_pooler:
    # PgBouncer is commonly in transaction pooling mode; Django shouldn't hold connections open.
    _db['CONN_MAX_AGE'] = int(os.getenv('DB_CONN_MAX_AGE', '0'))
    _db['CONN_HEALTH_CHECKS'] = True
    # Server-side cursors are incompatible with transaction pooling.
    _db['DISABLE_SERVER_SIDE_CURSORS'] = True
else:
    # Direct Postgres connections can benefit from short-lived reuse.
    _db['CONN_MAX_AGE'] = int(os.getenv('DB_CONN_MAX_AGE', '60'))
    _db['CONN_HEALTH_CHECKS'] = True

DATABASES = {'default': _db}

CSRF_TRUSTED_ORIGINS = [
    "https://app.resolvemeq.com",
    "https://api.resolvemeq.com",
    "https://agent.resolvemeq.com",
    "https://app.resolvemeq.net",
    "https://api.resolvemeq.net",
    "https://agent.resolvemeq.net",
    "https://resolvemeq.net",
    "https://www.resolvemeq.net",
    "http://localhost:5173",
    "http://localhost:5174",
    "http://localhost:3000",
]

# CORS: merge env with defaults so CORS_ALLOWED_ORIGINS in .env *adds* prod domains without
# stripping localhost (otherwise marketing site on :3000 gets OPTIONS 200 with no ACAO header).
_CORS_DEFAULT_ORIGINS = [
    "https://app.resolvemeq.net",
    "https://resolvemeq.net",
    "https://www.resolvemeq.net",
    "http://localhost:5173",
    "http://localhost:5174",
    "http://localhost:3000",
    "http://127.0.0.1:3000",
]
_cors_origins_env = os.getenv("CORS_ALLOWED_ORIGINS", "").strip()
_cors_extra = [o.strip() for o in _cors_origins_env.split(",") if o.strip()] if _cors_origins_env else []
CORS_ALLOWED_ORIGINS = list(dict.fromkeys(_CORS_DEFAULT_ORIGINS + _cors_extra))

CORS_ALLOW_CREDENTIALS = True

CORS_ALLOW_HEADERS = [
    'accept',
    'accept-encoding',
    'authorization',
    'content-type',
    'dnt',
    'origin',
    'user-agent',
    'x-csrftoken',
    'x-requested-with',
]

# Django 5 defaults SECURE_CROSS_ORIGIN_OPENER_POLICY to "same-origin", which adds
# Cross-Origin-Opener-Policy on API responses. The SPA should send
# Cross-Origin-Opener-Policy: same-origin-allow-popups (see resolvemeqwebapp public/_headers).
# Disable COOP on JSON API responses unless you set SECURE_CROSS_ORIGIN_OPENER_POLICY explicitly.
_coop = os.getenv("SECURE_CROSS_ORIGIN_OPENER_POLICY", "").strip()
SECURE_CROSS_ORIGIN_OPENER_POLICY = _coop if _coop else None
# Password validation
# https://docs.djangoproject.com/en/4.2/ref/settings/#auth-password-validators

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

# Internationalization
# https://docs.djangoproject.com/en/4.2/topics/i18n/

LANGUAGE_CODE = "en-us"

TIME_ZONE = "UTC"

USE_I18N = True

USE_TZ = True

# Static files (CSS, JavaScript, Images)
# https://docs.djangoproject.com/en/4.2/howto/static-files/
STATIC_URL = "/static/"
STATIC_ROOT = os.path.join(BASE_DIR, "staticfiles")
# Optionally, if you have extra static directories:
# STATICFILES_DIRS = [os.path.join(BASE_DIR, "static")]

# User uploads (ticket screenshots, attachments). Docker Compose mounts `media_files` → /app/media.
MEDIA_URL = (os.getenv("MEDIA_URL") or "/media/").rstrip("/") + "/"
MEDIA_ROOT = os.path.abspath(os.getenv("MEDIA_ROOT", str(BASE_DIR / "media")))

# Serve admin / Jazzmin / DRF static assets in production (Gunicorn has no built-in static handler).
WHITENOISE_MAX_AGE = 60 * 60 * 24 * 30  # 30 days
WHITENOISE_SKIP_COMPRESS_EXTENSIONS = ("jpg", "jpeg", "png", "webp", "zip", "gz", "tgz", "bz2", "tbz", "xz", "br")


# Default primary key field type
# https://docs.djangoproject.com/en/4.2/ref/settings/#default-auto-field

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

SLACK_CLIENT_ID = os.getenv("SLACK_CLIENT_ID")
SLACK_CLIENT_SECRET = os.getenv("SLACK_CLIENT_SECRET")
SLACK_SIGNING_SECRET = os.getenv("SLACK_SIGNING_SECRET")
SLACK_REDIRECT_URI = os.getenv("SLACK_REDIRECT_URI")
# Inbound Slack/Teams webhook rate limits (per install/tenant bucket, after auth).
CHANNEL_INBOUND_RATE_LIMIT = int(os.getenv("CHANNEL_INBOUND_RATE_LIMIT", "120") or 120)
CHANNEL_INBOUND_RATE_WINDOW_SECONDS = int(
    os.getenv("CHANNEL_INBOUND_RATE_WINDOW_SECONDS", "60") or 60
)
# Bot token scopes for oauth.v2/authorize (comma-separated)
SLACK_BOT_SCOPES = os.getenv(
    "SLACK_BOT_SCOPES",
    "commands,chat:write,im:write,im:history,users:read,users:read.email,app_mentions:read",
)
# Allow single-install fallback when workspace lookup fails (dev only by default).
SLACK_LEGACY_INSTALL_FALLBACK = os.getenv("SLACK_LEGACY_INSTALL_FALLBACK", "").strip().lower() in (
    "1",
    "true",
    "yes",
)

# Okta read connector (P2-7) — workspace owners OAuth-link their org for auto_check steps.
_api_base = os.getenv("API_BASE_URL", "https://api.resolvemeq.net" if not DEBUG else "http://localhost:8000").rstrip("/")
API_BASE_URL = _api_base

# Behind TLS-terminating reverse proxy (nginx) — correct scheme/host for absolute URLs.
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
USE_X_FORWARDED_HOST = True
OKTA_CLIENT_ID = (os.getenv("OKTA_CLIENT_ID") or "").strip()
OKTA_CLIENT_SECRET = (os.getenv("OKTA_CLIENT_SECRET") or "").strip()
_okta_redirect = (os.getenv("OKTA_REDIRECT_URI") or "").strip()
OKTA_REDIRECT_URI = _okta_redirect or f"{_api_base}/api/integrations/okta/oauth/redirect/"
OKTA_SCOPES = os.getenv(
    "OKTA_SCOPES",
    "okta.users.manage okta.groups.manage offline_access openid",
)

# Google Workspace read connector (P2-8)
GOOGLE_WORKSPACE_CLIENT_ID = (os.getenv("GOOGLE_WORKSPACE_CLIENT_ID") or "").strip()
GOOGLE_WORKSPACE_CLIENT_SECRET = (os.getenv("GOOGLE_WORKSPACE_CLIENT_SECRET") or "").strip()
_gw_redirect = (os.getenv("GOOGLE_WORKSPACE_REDIRECT_URI") or "").strip()
GOOGLE_WORKSPACE_REDIRECT_URI = _gw_redirect or f"{_api_base}/api/integrations/google/oauth/redirect/"
GOOGLE_WORKSPACE_SCOPES = os.getenv(
    "GOOGLE_WORKSPACE_SCOPES",
    "https://www.googleapis.com/auth/admin.directory.user "
    "https://www.googleapis.com/auth/admin.directory.user.security "
    "https://www.googleapis.com/auth/admin.directory.group.member "
    "https://www.googleapis.com/auth/apps.licensing",
)

# Microsoft 365 read connector (P2-8)
MICROSOFT365_CLIENT_ID = (os.getenv("MICROSOFT365_CLIENT_ID") or "").strip()
MICROSOFT365_CLIENT_SECRET = (os.getenv("MICROSOFT365_CLIENT_SECRET") or "").strip()
_m365_redirect = (os.getenv("MICROSOFT365_REDIRECT_URI") or "").strip()
MICROSOFT365_REDIRECT_URI = _m365_redirect or f"{_api_base}/api/integrations/microsoft/oauth/redirect/"
MICROSOFT365_SCOPES = os.getenv(
    "MICROSOFT365_SCOPES",
    "openid offline_access User.ReadWrite.All GroupMember.ReadWrite.All "
    "LicenseAssignment.ReadWrite.All Directory.Read.All",
)

# Optional: Slack channel ID (e.g. C01234ABCD) to post escalated tickets for support visibility
SLACK_ESCALATION_CHANNEL = os.getenv("SLACK_ESCALATION_CHANNEL", "").strip()
# Optional: digest / alert target (channel ID); management commands post per active install
SLACK_DIGEST_CHANNEL = os.getenv("SLACK_DIGEST_CHANNEL", "").strip()
SLACK_ESCALATION_ALERT_CHANNEL = os.getenv("SLACK_ESCALATION_ALERT_CHANNEL", "").strip()

# Microsoft Teams (Azure Bot Framework registration -- App ID/password, not a per-workspace
# OAuth token like Slack's; the bot is bot-wide, what's per-tenant is the conversation
# reference captured at install/link time, see integrations/teams_bot.py)
TEAMS_APP_ID = os.getenv("TEAMS_APP_ID", "").strip()
TEAMS_APP_PASSWORD = os.getenv("TEAMS_APP_PASSWORD", "").strip()
# Only set if the Azure Bot was registered as single-tenant rather than multi-tenant.
TEAMS_APP_TENANT_ID = os.getenv("TEAMS_APP_TENANT_ID", "").strip()
# Informational: what the Azure Bot resource's messaging endpoint should point at.
TEAMS_MESSAGING_ENDPOINT = os.getenv("TEAMS_MESSAGING_ENDPOINT", "").strip()

# Google Sign-In (Web client ID; must match VITE_GOOGLE_CLIENT_ID in the frontend)
GOOGLE_OAUTH_CLIENT_ID = os.getenv("GOOGLE_OAUTH_CLIENT_ID", "").strip()

# Plan limits (used for team creation; can be overridden by Subscription later)
PLAN_MAX_TEAMS = int(os.getenv('PLAN_MAX_TEAMS', '20'))

# AI agent quotas (Plan.max_agent_operations_per_month overrides when set; null plan = use default)
# Treat empty env as unset (os.getenv returns '' when the variable is set but blank).
DEFAULT_AGENT_OPERATIONS_PER_MONTH = int((os.getenv('DEFAULT_AGENT_OPERATIONS_PER_MONTH', '500') or '500').strip())
AGENT_OPS_TRIAL_EXPIRED = int((os.getenv('AGENT_OPS_TRIAL_EXPIRED', '0') or '0').strip())

# Billing / payment gateway (see base.billing.gateways.factory)
# 'none' turns online checkout off: plans stay visible, customers use the support form,
# and staff grant access from the admin "Grant subscription" tool.
BILLING_GATEWAY = os.getenv('BILLING_GATEWAY', 'dodo').strip().lower()
# Length of the free trial given to new accounts.
TRIAL_DAYS = max(1, int(os.getenv('TRIAL_DAYS', '14') or 14))
DODO_PAYMENTS_API_KEY = os.getenv('DODO_PAYMENTS_API_KEY', '').strip()
# Signing secret from Dodo dashboard (Settings → Webhooks); required for POST /api/billing/webhooks/dodo/
DODO_PAYMENTS_WEBHOOK_KEY = os.getenv('DODO_PAYMENTS_WEBHOOK_KEY', '').strip()
# test_mode (https://test.dodopayments.com) or live_mode (https://live.dodopayments.com)
DODO_PAYMENTS_ENVIRONMENT = os.getenv('DODO_PAYMENTS_ENVIRONMENT', 'test_mode').strip()
BILLING_DEFAULT_CURRENCY = os.getenv('BILLING_DEFAULT_CURRENCY', 'USD').strip()
# Dodo tax_category for API-created products (e.g. saas, digital_products)
BILLING_TAX_CATEGORY = os.getenv('BILLING_TAX_CATEGORY', 'saas').strip()
# Optional default redirect after checkout; else FRONTEND_URL + /billing/complete
BILLING_CHECKOUT_RETURN_URL = os.getenv('BILLING_CHECKOUT_RETURN_URL', '').strip()

# AI Agent Settings
AI_AGENT_URL = 'https://agent.resolvemeq.net/tickets/analyze/'
# Shared secret: Django sends X-API-Key; FastAPI agent rejects requests without it when set.
AI_AGENT_SERVICE_KEY = (os.getenv('AI_AGENT_SERVICE_KEY') or '').strip()
AI_AGENT_HTTP_TIMEOUT = int(os.getenv('AI_AGENT_HTTP_TIMEOUT', '30'))
AI_AGENT_HTTP_TIMEOUT_MAX = int(os.getenv('AI_AGENT_HTTP_TIMEOUT_MAX', '30'))
AI_AGENT_CIRCUIT_MAX_FAILURES = int(os.getenv('AI_AGENT_CIRCUIT_MAX_FAILURES', '5'))
AI_AGENT_CIRCUIT_OPEN_SECONDS = int(os.getenv('AI_AGENT_CIRCUIT_OPEN_SECONDS', '300'))
PREDICTIVE_ROUTING_ENABLED = os.getenv('PREDICTIVE_ROUTING_ENABLED', 'true').strip().lower() in ('1', 'true', 'yes')
PREDICTIVE_ROUTING_AUTO_ASSIGN_MIN_CONFIDENCE = float(os.getenv('PREDICTIVE_ROUTING_AUTO_ASSIGN_MIN_CONFIDENCE', '0.55'))
PREDICTIVE_ROUTING_LOOKBACK_DAYS = int(os.getenv('PREDICTIVE_ROUTING_LOOKBACK_DAYS', '90'))
# Duplicate-ticket flagging at creation (tickets/services.py, tickets/similarity.py) --
# same threshold the existing "similar tickets" reference feature already uses by default.
DUPLICATE_TICKET_SIMILARITY_THRESHOLD = float(os.getenv('DUPLICATE_TICKET_SIMILARITY_THRESHOLD', '0.7'))
# Incident clustering at creation (tickets/services.py, tickets/incident_clustering.py) --
# groups similar tickets from DIFFERENT reporters on the same team within a short window,
# signalling a likely shared outage instead of N separate investigations.
INCIDENT_CLUSTER_WINDOW_MINUTES = int(os.getenv('INCIDENT_CLUSTER_WINDOW_MINUTES', '60'))
INCIDENT_CLUSTER_MIN_SIZE = int(os.getenv('INCIDENT_CLUSTER_MIN_SIZE', '3'))
INCIDENT_CLUSTER_SIMILARITY_THRESHOLD = float(os.getenv('INCIDENT_CLUSTER_SIMILARITY_THRESHOLD', '0.6'))
# No hardcoded fallback: an unset key must fail authentication, not silently accept a
# well-known default. See base.authentication.AgentAPIKeyAuthentication.
AGENT_API_KEY = os.getenv('AGENT_API_KEY', '')
# LLM confidence thresholds (used by AutonomousAgent and Solution creation in tasks)
AGENT_CONFIDENCE_HIGH = float((os.getenv("AGENT_CONFIDENCE_HIGH", "0.8") or "0.8").strip())
AGENT_CONFIDENCE_MEDIUM = float((os.getenv("AGENT_CONFIDENCE_MEDIUM", "0.6") or "0.6").strip())
AGENT_CONFIDENCE_LOW = float((os.getenv("AGENT_CONFIDENCE_LOW", "0.3") or "0.3").strip())
AGENT_SUCCESS_PROB_AUTO_RESOLVE = float(
    (os.getenv("AGENT_SUCCESS_PROB_AUTO_RESOLVE", "0.8") or "0.8").strip()
)

# Agent Rate Limiting
MAX_AUTONOMOUS_ACTIONS_PER_DAY = int(os.getenv('MAX_AUTONOMOUS_ACTIONS_PER_DAY', '500'))
MAX_AUTONOMOUS_ACTIONS_PER_HOUR = int(os.getenv('MAX_AUTONOMOUS_ACTIONS_PER_HOUR', '100'))

# Redis Settings
REDIS_URL = os.getenv('REDIS_URL', 'redis://localhost:6379/0')

# Celery Configuration
# Use environment variable (set by Docker) or fallback to local Redis
CELERY_BROKER_URL = os.getenv('CELERY_BROKER_URL', REDIS_URL)
CELERY_RESULT_BACKEND = os.getenv('CELERY_RESULT_BACKEND', CELERY_BROKER_URL)
CELERY_ACCEPT_CONTENT = ['json']
CELERY_TASK_SERIALIZER = 'json'
CELERY_RESULT_SERIALIZER = 'json'
CELERY_TIMEZONE = TIME_ZONE
CELERY_BROKER_CONNECTION_RETRY_ON_STARTUP = True
CELERY_BROKER_HEARTBEAT = 60
CELERY_BROKER_CONNECTION_TIMEOUT = 30

# Celery Beat — periodic emails (run `celery -A resolvemeq beat` in production)
DIGEST_EMAIL_HOUR_UTC = int(os.getenv("DIGEST_EMAIL_HOUR_UTC", "8"))
ENABLE_DIGEST_EMAIL_SCHEDULE = os.getenv(
    "ENABLE_DIGEST_EMAIL_SCHEDULE", "true"
).strip().lower() in ("1", "true", "yes", "")
CELERY_BEAT_SCHEDULE = {}
if ENABLE_DIGEST_EMAIL_SCHEDULE:
    CELERY_BEAT_SCHEDULE["daily-user-digest"] = {
        "task": "base.tasks.send_daily_digest_emails",
        "schedule": crontab(hour=DIGEST_EMAIL_HOUR_UTC, minute=0),
    }

# Subscription expired notice (email + in-app bell). Requires Celery worker + beat.
SUBSCRIPTION_EXPIRED_NOTIFY_LOOKBACK_DAYS = int(
    os.getenv("SUBSCRIPTION_EXPIRED_NOTIFY_LOOKBACK_DAYS", "45").strip() or "45"
)
SUBSCRIPTION_EXPIRED_EMAIL_HOUR_UTC = int(
    os.getenv("SUBSCRIPTION_EXPIRED_EMAIL_HOUR_UTC", "10").strip() or "10"
)
SUBSCRIPTION_EXPIRED_EMAIL_MINUTE_UTC = int(
    os.getenv("SUBSCRIPTION_EXPIRED_EMAIL_MINUTE_UTC", "15").strip() or "15"
)
ENABLE_SUBSCRIPTION_EXPIRED_EMAIL_SCHEDULE = os.getenv(
    "ENABLE_SUBSCRIPTION_EXPIRED_EMAIL_SCHEDULE", "true"
).strip().lower() in ("1", "true", "yes", "")
if ENABLE_SUBSCRIPTION_EXPIRED_EMAIL_SCHEDULE:
    CELERY_BEAT_SCHEDULE["subscription-expired-notifications"] = {
        "task": "base.tasks.send_subscription_expired_notifications",
        "schedule": crontab(
            hour=SUBSCRIPTION_EXPIRED_EMAIL_HOUR_UTC,
            minute=SUBSCRIPTION_EXPIRED_EMAIL_MINUTE_UTC,
        ),
    }

# Reminder before trial or billing period ends (email + in-app bell).
SUBSCRIPTION_EXPIRING_SOON_DAYS = int(
    os.getenv("SUBSCRIPTION_EXPIRING_SOON_DAYS", "7").strip() or "7"
)
SUBSCRIPTION_EXPIRING_SOON_HOUR_UTC = int(
    os.getenv("SUBSCRIPTION_EXPIRING_SOON_HOUR_UTC", "9").strip() or "9"
)
ENABLE_SUBSCRIPTION_EXPIRING_SOON_SCHEDULE = os.getenv(
    "ENABLE_SUBSCRIPTION_EXPIRING_SOON_SCHEDULE", "true"
).strip().lower() in ("1", "true", "yes", "")
if ENABLE_SUBSCRIPTION_EXPIRING_SOON_SCHEDULE:
    CELERY_BEAT_SCHEDULE["subscription-expiring-soon-notifications"] = {
        "task": "base.tasks.send_subscription_expiring_soon_notifications",
        "schedule": crontab(hour=SUBSCRIPTION_EXPIRING_SOON_HOUR_UTC, minute=0),
    }

# Daily AI marketing blog post (requires Celery worker + beat + resolvemeq-agent).
# Hardcoded on for now: Compose previously omitted these env vars, so Beat never
# registered the job even when .env had ENABLE_DAILY_BLOG_GENERATION=true.
BLOG_GENERATION_HOUR_UTC = 6
BLOG_GENERATION_MINUTE_UTC = 30
ENABLE_DAILY_BLOG_GENERATION = True
BLOG_AUTHOR_NAME = "Nyuydine Bill"
PUBLIC_MARKETING_URL = os.getenv("PUBLIC_MARKETING_URL", "https://resolvemeq.net").strip().rstrip("/")
PUBLIC_APP_URL = os.getenv("PUBLIC_APP_URL", "https://app.resolvemeq.net").strip().rstrip("/")
ENABLE_SITEMAP_PING = os.getenv("ENABLE_SITEMAP_PING", "true").strip().lower() in (
    "1",
    "true",
    "yes",
    "",
)
if ENABLE_DAILY_BLOG_GENERATION:
    CELERY_BEAT_SCHEDULE["daily-ai-blog-post"] = {
        "task": "base.tasks.generate_daily_blog_post",
        "schedule": crontab(hour=BLOG_GENERATION_HOUR_UTC, minute=BLOG_GENERATION_MINUTE_UTC),
    }

# Automation rules with trigger=schedule.cron (Rule.cron_expression). Ticks every
# minute; each due rule is dispatched individually via automation.engine.
ENABLE_AUTOMATION_CRON_RULES = os.getenv(
    "ENABLE_AUTOMATION_CRON_RULES", "true"
).strip().lower() in ("1", "true", "yes", "")
if ENABLE_AUTOMATION_CRON_RULES:
    CELERY_BEAT_SCHEDULE["automation-cron-rules"] = {
        "task": "automation.tasks.run_due_cron_rules_task",
        "schedule": crontab(minute="*"),
    }

# SLA breach ladder: bump an escalated ticket's priority (and give it a fresh,
# shorter SLA window) once its current deadline passes, instead of leaving it
# at its original priority forever.
ENABLE_SLA_ESCALATION_LADDER = os.getenv(
    "ENABLE_SLA_ESCALATION_LADDER", "true"
).strip().lower() in ("1", "true", "yes", "")
if ENABLE_SLA_ESCALATION_LADDER:
    CELERY_BEAT_SCHEDULE["escalate-overdue-tickets"] = {
        "task": "tickets.tasks.escalate_overdue_tickets",
        "schedule": crontab(minute="*/15"),
    }

# Phase 2: auto_confirmed_by_silence for pending_verification past verification_due_at.
VERIFICATION_WINDOW_HOURS = int(os.getenv("VERIFICATION_WINDOW_HOURS", "48").strip() or "48")
ENABLE_VERIFICATION_SILENCE_SWEEP = os.getenv(
    "ENABLE_VERIFICATION_SILENCE_SWEEP", "true"
).strip().lower() in ("1", "true", "yes", "")
if ENABLE_VERIFICATION_SILENCE_SWEEP:
    CELERY_BEAT_SCHEDULE["verification-silence-sweep"] = {
        "task": "tickets.tasks.process_due_verifications",
        "schedule": crontab(minute="*/10"),
    }

# Phase 3: global autonomy kill switch (immediate effect on future executions).
AUTONOMY_GLOBAL_KILL_SWITCH = os.getenv(
    "AUTONOMY_GLOBAL_KILL_SWITCH", "false"
).strip().lower() in ("1", "true", "yes")
ENABLE_AUTONOMY_DEMOTION_SWEEP = os.getenv(
    "ENABLE_AUTONOMY_DEMOTION_SWEEP", "true"
).strip().lower() in ("1", "true", "yes", "")
if ENABLE_AUTONOMY_DEMOTION_SWEEP:
    CELERY_BEAT_SCHEDULE["autonomy-demotion-sweep"] = {
        "task": "policies.tasks.sweep_autonomy_demotions",
        "schedule": crontab(minute="*/15"),
    }

# Optional: token for GET /api/monitoring/health/complete/ (uptime checks without admin JWT)
MONITORING_HEALTH_SECRET = os.getenv("MONITORING_HEALTH_SECRET", "").strip()

# Email Settings
EMAIL_BACKEND = 'django.core.mail.backends.smtp.EmailBackend'
EMAIL_HOST = os.getenv('EMAIL_HOST', 'smtp.gmail.com')
EMAIL_PORT = int(os.getenv('EMAIL_PORT', 587))
EMAIL_USE_TLS = os.getenv('EMAIL_USE_TLS', 'True').lower() in ['true', '1', 'yes']
EMAIL_HOST_USER = os.getenv('EMAIL_HOST_USER')
EMAIL_HOST_PASSWORD = os.getenv('EMAIL_HOST_PASSWORD')
# Use a From address on a domain you control; SPF/DKIM/DMARC must authorize this domain or mail lands in spam.
_default_from = os.getenv('DEFAULT_FROM_EMAIL', '').strip()
DEFAULT_FROM_EMAIL = _default_from or EMAIL_HOST_USER or 'webmaster@localhost'
APP_NAME = os.getenv('APP_NAME', 'ResolveMeQ')
# Optional Reply-To for transactional mail (support inbox).
SUPPORT_EMAIL = os.getenv('SUPPORT_EMAIL', '').strip()

# Phase 4: inbound email (Postmark preferred; Mailgun adapter available)
EMAIL_INBOUND_DOMAIN = os.getenv("EMAIL_INBOUND_DOMAIN", "inbound.resolvemeq.net").strip()
EMAIL_THREADING_SECRET = os.getenv("EMAIL_THREADING_SECRET", "").strip() or SECRET_KEY
POSTMARK_INBOUND_BASIC_USER = os.getenv("POSTMARK_INBOUND_BASIC_USER", "").strip()
POSTMARK_INBOUND_BASIC_PASSWORD = os.getenv("POSTMARK_INBOUND_BASIC_PASSWORD", "").strip()
POSTMARK_INBOUND_WEBHOOK_TOKEN = os.getenv("POSTMARK_INBOUND_WEBHOOK_TOKEN", "").strip()
MAILGUN_WEBHOOK_SIGNING_KEY = os.getenv("MAILGUN_WEBHOOK_SIGNING_KEY", "").strip()
EMAIL_ALLOWED_ATTACHMENT_TYPES = [
    t.strip()
    for t in os.getenv(
        "EMAIL_ALLOWED_ATTACHMENT_TYPES",
        "image/,application/pdf,text/plain,text/csv,"
        "application/msword,application/vnd.openxmlformats-officedocument",
    ).split(",")
    if t.strip()
]

# Operator inboxes for ticket escalation alerts (comma-separated). Also set DJANGO_ADMINS for Django-style admin tuples.
_escalation_emails_raw = os.getenv("SUPPORT_ESCALATION_EMAILS", "").strip()
SUPPORT_ESCALATION_EMAILS = (
    [e.strip() for e in _escalation_emails_raw.split(",") if e.strip()]
    if _escalation_emails_raw
    else []
)
# ADMINS: comma-separated "Full Name|ops@company.com" or bare "ops@company.com"
_admins_raw = os.getenv("DJANGO_ADMINS", "").strip()
ADMINS = []
if _admins_raw:
    for part in _admins_raw.split(","):
        part = part.strip()
        if not part:
            continue
        if "|" in part:
            name, em = part.split("|", 1)
            ADMINS.append((name.strip(), em.strip()))
        elif "@" in part:
            ADMINS.append(("Admin", part))

REST_FRAMEWORK = {
    # Do NOT set DEFAULT_SCHEMA_CLASS to drf_yasg.inspectors.SwaggerAutoSchema — it is not a
    # subclass of rest_framework.schemas.inspectors.ViewInspector and breaks @api_view.
    # drf-yasg uses SWAGGER_SETTINGS['DEFAULT_AUTO_SCHEMA_CLASS'] for OpenAPI/Swagger generation.
    'DEFAULT_AUTHENTICATION_CLASSES': (
        'rest_framework_simplejwt.authentication.JWTAuthentication',
        'base.authentication.AgentAPIKeyAuthentication',
    ),
    'DEFAULT_THROTTLE_CLASSES': [
        'rest_framework.throttling.AnonRateThrottle',
        'rest_framework.throttling.UserRateThrottle',
        'rest_framework.throttling.ScopedRateThrottle',
    ],
    'DEFAULT_THROTTLE_RATES': {
        'anon': '100/hour',
        'user': '1000/hour',
        'agent_actions': '50/minute',  # Max 50 autonomous actions per minute
        'rollback': '10/hour',  # Limit rollback requests
    }
}

SIMPLE_JWT = {
    'ACCESS_TOKEN_LIFETIME': timedelta(minutes=30),
    'REFRESH_TOKEN_LIFETIME': timedelta(days=14),
    # Rotate refresh on every use and blacklist the prior refresh (requires
    # rest_framework_simplejwt.token_blacklist + migrate).
    'ROTATE_REFRESH_TOKENS': True,
    'BLACKLIST_AFTER_ROTATION': True,
}

AUTH_USER_MODEL = 'base.User'

# django-jazzmin (must stay immediately before django.contrib.admin in INSTALLED_APPS)
JAZZMIN_SETTINGS = {
    'site_title': 'ResolveMeQ Admin',
    'site_header': 'ResolveMeQ',
    'site_brand': 'ResolveMeQ',
    'welcome_sign': 'Sign in to manage ResolveMeQ',
    'copyright': 'ResolveMeQ',
    'search_model': ['base.User', 'auth.Group'],
    'topmenu_links': [
        {'name': 'Dashboard', 'url': 'admin:index', 'permissions': ['auth.view_user']},
        {
            'name': 'API docs',
            'url': 'schema-swagger-ui',
            'new_window': True,
        },
    ],
    'icons': {
        'auth': 'fas fa-users-cog',
        'auth.Group': 'fas fa-users',
        'base': 'fas fa-layer-group',
        'base.user': 'fas fa-user',
        'base.team': 'fas fa-people-group',
        'base.plan': 'fas fa-box-open',
        'base.agentusagemonthly': 'fas fa-robot',
        'base.subscription': 'fas fa-receipt',
        'base.invoice': 'fas fa-file-invoice-dollar',
        'base.plangatewayproduct': 'fas fa-plug',
        'base.billingwebhookdelivery': 'fas fa-paper-plane',
        'tickets': 'fas fa-ticket-alt',
        'tickets.ticket': 'fas fa-ticket-alt',
        'monitoring': 'fas fa-chart-line',
    },
    'default_icon_parents': 'fas fa-chevron-circle-right',
    'default_icon_children': 'fas fa-circle',
    'related_modal_active': True,
    'changeform_format': 'horizontal_tabs',
    'show_ui_builder': False,
}

JAZZMIN_UI_TWEAKS = {
    'navbar_small_text': False,
    'footer_small_text': False,
    'body_small_text': False,
    'brand_small_text': False,
    'brand_colour': 'navbar-primary',
    'accent': 'accent-primary',
    'navbar': 'navbar-dark',
    'navbar_fixed': False,
    'layout_boxed': False,
    'footer_fixed': False,
    'sidebar_fixed': True,
    'sidebar': 'sidebar-dark-primary',
    'sidebar_nav_child_indent': True,
    'theme': 'default',
    'button_classes': {
        'primary': 'btn-primary',
        'secondary': 'btn-secondary',
        'info': 'btn-info',
        'warning': 'btn-warning',
        'danger': 'btn-danger',
        'success': 'btn-success',
    },
}

# Swagger Settings (drf-yasg / Swagger UI)
SWAGGER_SETTINGS = {
    # Used by drf-yasg OpenAPISchemaGenerator (not REST_FRAMEWORK.DEFAULT_SCHEMA_CLASS)
    'DEFAULT_AUTO_SCHEMA_CLASS': 'drf_yasg.inspectors.SwaggerAutoSchema',
    'USE_SESSION_AUTH': False,
    'SECURITY_DEFINITIONS': {
        'Bearer': {
            'type': 'apiKey',
            'name': 'Authorization',
            'in': 'header',
            'description': 'JWT access token. Click Authorize and enter: Bearer <paste_access_token_here>',
        },
    },
    'DEFAULT_API_URL': 'https://api.resolvemeq.net' if not DEBUG else 'http://localhost:8000',
    'SUPPORTED_SUBMIT_METHODS': ['get', 'post', 'put', 'delete', 'patch'],
    # Avoid external validator fetch (often blocked / slow in dev)
    'VALIDATOR_URL': None,
    # Expand tag groups so operations (and their Parameters) are easier to find
    'DOC_EXPANSION': 'list',
    # Pass-through to swagger-ui (persist JWT after refresh)
    'SWAGGER_UI_SETTINGS': {
        'persistAuthorization': True,
    },
}
