from pathlib import Path
from decouple import config
from datetime import timedelta

BASE_DIR = Path(__file__).resolve().parent.parent.parent

SECRET_KEY = config('SECRET_KEY', default='local-dev-secret-key')

# ─── Environment ───────────────────────────────────────────────────────────────
# 'development' or 'production' — set explicitly per-server in .env
ENVIRONMENT = config('ENVIRONMENT', default='development')
IS_PRODUCTION = ENVIRONMENT == 'production'

# ─── Maintenance mode ──────────────────────────────────────────────────────────
MAINTENANCE_MODE = config('MAINTENANCE_MODE', default=False, cast=bool)

# ─── Database engine ───────────────────────────────────────────────────────────
# DB_ENGINE='mysql' (default) or 'postgresql', set per-environment in .env
_DB_ENGINES = {
    'mysql': {
        'ENGINE': 'django.db.backends.mysql',
        'PORT_DEFAULT': '3306',
        'OPTIONS': {
            'charset': 'utf8mb4',
            'init_command': "SET sql_mode='STRICT_TRANS_TABLES'",
        },
    },
    'postgresql': {
        'ENGINE': 'django.db.backends.postgresql',
        'PORT_DEFAULT': '5432',
    },
}


def build_database_config(defaults=None):
    """Build DATABASES['default'] from DB_ENGINE/DB_* env vars.

    `defaults` supplies fallback values for dev; omit a key (e.g. in prod)
    to make that env var required and fail loudly if it's missing.
    """
    defaults = defaults or {}
    engine_key = config('DB_ENGINE', default='mysql').lower()
    if engine_key not in _DB_ENGINES:
        raise ValueError(f"Unsupported DB_ENGINE '{engine_key}', expected 'mysql' or 'postgresql'")
    engine = _DB_ENGINES[engine_key]

    def field(env_key, default_key):
        return config(env_key, default=defaults[default_key]) if default_key in defaults else config(env_key)

    db_config = {
        'ENGINE':   engine['ENGINE'],
        'NAME':     field('DB_NAME', 'NAME'),
        'USER':     field('DB_USER', 'USER'),
        'PASSWORD': field('DB_PASSWORD', 'PASSWORD'),
        'HOST':     config('DB_HOST', default=defaults.get('HOST', 'localhost')),
        'PORT':     config('DB_PORT', default=engine['PORT_DEFAULT']),
    }
    if 'OPTIONS' in engine:
        db_config['OPTIONS'] = engine['OPTIONS']
    return db_config

INSTALLED_APPS = [
    # Must come before django.contrib.staticfiles so `runserver` serves ASGI
    # (needed for WebSocket support) instead of plain WSGI.
    'daphne',

    'django.contrib.contenttypes',
    'django.contrib.auth',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',
    # Only its ORM lookups (TrigramSimilarity, for typo-tolerant product
    # search) are actually used, guarded to Postgres at query time — safe to
    # install regardless of which DB_ENGINE is active; it does nothing on MySQL.
    'django.contrib.postgres',

    # Third-party
    'rest_framework',
    'rest_framework_simplejwt',
    'rest_framework_simplejwt.token_blacklist',
    'corsheaders',
    'channels',

    # Project app
    'api',
]

ASGI_APPLICATION = 'core.asgi.application'

# TEMPORARILY reverted to in-memory for every environment — switching this
# to channels_redis (so websocket groups are shared across worker
# processes; see git history on this block) broke the POS pairing socket
# in production outright (connection upgrades, then immediately closes)
# instead of just the original intermittent multi-worker issue it was
# meant to fix. Needs the production REDIS_URL's actual scheme/auth format
# checked against channels_redis before re-enabling — don't re-apply
# without reproducing success against prod's real Redis first.
CHANNEL_LAYERS = {
    'default': {
        'BACKEND': 'channels.layers.InMemoryChannelLayer',
    },
}

MIDDLEWARE = [
    'django.middleware.security.SecurityMiddleware',
    # Request counters + per-minute heartbeat for the API home page's
    # 30-day uptime graph (api/health.py). First so it times the whole chain.
    'api.health.HealthMetricsMiddleware',
    # Compresses every text response (JSON/HTML/CSS/JS) — Django's documented
    # placement is right after SecurityMiddleware, near the top.
    'django.middleware.gzip.GZipMiddleware',
    'corsheaders.middleware.CorsMiddleware',
    'api.middleware.MaintenanceModeMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
]

ROOT_URLCONF = 'core.urls'

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [],
        'APP_DIRS': True,
        'OPTIONS': {
            'context_processors': [
                'django.template.context_processors.debug',
                'django.template.context_processors.request',
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
            ],
        },
    },
]

WSGI_APPLICATION = 'core.wsgi.application'

# ─── CORS ─────────────────────────────────────────────────────────────────────
# Extend (not replace) the package defaults with our custom headers — X-Guest-Id
# identifies anonymous visitors for personalized recommendations.
from corsheaders.defaults import default_headers

CORS_ALLOW_HEADERS = list(default_headers) + ['x-guest-id']

AUTH_USER_MODEL = 'api.User'

AUTH_PASSWORD_VALIDATORS = [
    {'NAME': 'django.contrib.auth.password_validation.UserAttributeSimilarityValidator'},
    {'NAME': 'django.contrib.auth.password_validation.MinimumLengthValidator'},
    {'NAME': 'django.contrib.auth.password_validation.CommonPasswordValidator'},
    {'NAME': 'django.contrib.auth.password_validation.NumericPasswordValidator'},
]

LANGUAGE_CODE = config('LANGUAGE_CODE', default='bn')
TIME_ZONE = 'Asia/Dhaka'
USE_I18N = True
USE_TZ = True

STATIC_URL  = '/static/'
STATIC_ROOT = BASE_DIR / 'staticfiles'
MEDIA_URL   = '/media/'
MEDIA_ROOT  = BASE_DIR / 'media'

# Content-hashed filenames (e.g. app.a1b2c3.css) — a file changing content
# always gets a new name, which is what makes a far-future Cache-Control on
# /static/ safe to set at the web server level without ever serving stale CSS/JS.
STORAGES = {
    'default': {
        'BACKEND': 'django.core.files.storage.FileSystemStorage',
    },
    'staticfiles': {
        'BACKEND': 'django.contrib.staticfiles.storage.ManifestStaticFilesStorage',
    },
}

DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'

REST_FRAMEWORK = {
    'DEFAULT_AUTHENTICATION_CLASSES': [
        'api.authentication.SafeJWTAuthentication',
    ],
    'DEFAULT_PERMISSION_CLASSES': [
        'rest_framework.permissions.IsAuthenticated',
    ],
    'EXCEPTION_HANDLER': 'api.utils.response.custom_exception_handler',
}

SIMPLE_JWT = {
    # Login stays valid for 7 days without needing a refresh. The refresh
    # token must outlive it (30 days): otherwise both would expire on the
    # same day and an active user would be logged out every 7 days, since
    # the refresh (which rotates and extends the session) would never run
    # before the refresh token itself had expired.
    'ACCESS_TOKEN_LIFETIME':  timedelta(days=7),
    'REFRESH_TOKEN_LIFETIME': timedelta(days=30),
    'ROTATE_REFRESH_TOKENS':  True,
    'BLACKLIST_AFTER_ROTATION': True,
    'AUTH_HEADER_TYPES': ('Bearer',),
}

LANGUAGES = [('bn', 'বাংলা'), ('en', 'English')]

# ─── URLs ─────────────────────────────────────────────────────────────────────
BACKEND_URL  = config('BACKEND_URL',  default='http://localhost:8000')
FRONTEND_URL = config('FRONTEND_URL', default='http://localhost:3000')

# ─── Password reset ────────────────────────────────────────────────────────────
PASSWORD_RESET_TIMEOUT = 1800  # 30 minutes

# ─── Google OAuth ─────────────────────────────────────────────────────────────
GOOGLE_CLIENT_ID = config('GOOGLE_CLIENT_ID', default='')

# ─── Firebase Cloud Messaging (mobile app push notifications) ─────────────────
# Path to the Firebase service-account JSON, relative to BASE_DIR unless
# absolute. api/services/push_service.py no-ops (logs, doesn't raise) when
# this is unset or the file is missing, so push notifications are purely
# additive — the in-app Notification row is still created either way.
_firebase_key_path = config('FIREBASE_SERVICE_ACCOUNT_PATH', default='')
FIREBASE_SERVICE_ACCOUNT_PATH = (
    str(BASE_DIR / _firebase_key_path) if _firebase_key_path and not _firebase_key_path.startswith('/')
    else _firebase_key_path
)

# ─── Google Analytics / Search Console integration ─────────────────────────────
# Separate OAuth client from GOOGLE_CLIENT_ID above — that one is the client-side,
# no-refresh-token flow used for customer login. This needs a server-side
# authorization-code flow with a stored refresh token to pull GA4/GSC data on demand.
GOOGLE_ANALYTICS_CLIENT_ID     = config('GOOGLE_ANALYTICS_CLIENT_ID', default='')
GOOGLE_ANALYTICS_CLIENT_SECRET = config('GOOGLE_ANALYTICS_CLIENT_SECRET', default='')
GOOGLE_ANALYTICS_REDIRECT_URI  = config('GOOGLE_ANALYTICS_REDIRECT_URI', default=f'{BACKEND_URL}/api/analytics/google/callback/')
FIELD_ENCRYPTION_KEY           = config('FIELD_ENCRYPTION_KEY', default='')
CRUX_API_KEY                   = config('CRUX_API_KEY', default='')

# ─── Cache ─────────────────────────────────────────────────────────────────────
# Django's default (no CACHES set) is a per-process LocMemCache — harmless with a
# single dev server, but silently broken behind multiple Gunicorn/Passenger workers
# (each worker gets its own disconnected cache, so a cache "hit" only happens if you
# land on the same worker twice). Point REDIS_URL at a real Redis instance in
# production so all workers share one cache. When it's unset, fall back to a
# DatabaseCache (not locmem) — still correctly shared across every worker process
# without needing Redis installed on a shared/Passenger host, just a plain table
# (`python manage.py createcachetable`, run once per environment).
REDIS_URL = config('REDIS_URL', default='')
if REDIS_URL:
    CACHES = {
        'default': {
            'BACKEND': 'django_redis.cache.RedisCache',
            'LOCATION': REDIS_URL,
            'OPTIONS': {'CLIENT_CLASS': 'django_redis.client.DefaultClient'},
        }
    }
else:
    CACHES = {
        'default': {
            'BACKEND': 'django.core.cache.backends.db.DatabaseCache',
            'LOCATION': 'django_cache',
        }
    }

# ─── SSLCommerz ───────────────────────────────────────────────────────────────
SSLCOMMERZ_STORE_ID      = config('SSLCOMMERZ_STORE_ID',      default='')
SSLCOMMERZ_STORE_PASS    = config('SSLCOMMERZ_STORE_PASS',    default='')
SSLCOMMERZ_API_URL       = config('SSLCOMMERZ_API_URL',       default='https://sandbox.sslcommerz.com/gwprocess/v4/api.php')
SSLCOMMERZ_VALIDATION_URL = config('SSLCOMMERZ_VALIDATION_URL', default='https://sandbox.sslcommerz.com/validator/api/validationserverAPI.php')

# ─── Logging ───────────────────────────────────────────────────────────────────
# Rotates daily at midnight, keeping 7 days of history. Email-sending logs go to
# their own file (mail.log) so delivery issues are easy to find without digging
# through general app noise.
LOG_DIR = BASE_DIR / 'logs'
LOG_DIR.mkdir(exist_ok=True)

LOGGING = {
    'version': 1,
    'disable_existing_loggers': False,
    'formatters': {
        'verbose': {
            '()': 'api.utils.logging_formatters.RelativePathFormatter',
            'format': '{asctime} {levelname} {name} {message}',
            'style': '{',
        },
    },
    'handlers': {
        'console': {
            'class': 'logging.StreamHandler',
            'formatter': 'verbose',
        },
        'app_file': {
            'class': 'api.utils.logging_handlers.DailyRotatingFileHandler',
            'filename': LOG_DIR / 'app.log',
            'when': 'midnight',
            'backupCount': 7,
            'encoding': 'utf-8',
            'formatter': 'verbose',
        },
        'mail_file': {
            'class': 'api.utils.logging_handlers.DailyRotatingFileHandler',
            'filename': LOG_DIR / 'mail.log',
            'when': 'midnight',
            'backupCount': 7,
            'encoding': 'utf-8',
            'formatter': 'verbose',
        },
    },
    'root': {
        'handlers': ['console', 'app_file'],
        'level': 'INFO',
    },
    'loggers': {
        'django': {
            'handlers': ['console', 'app_file'],
            'level': 'INFO',
            'propagate': False,
        },
        'api.services.mail_service': {
            'handlers': ['console', 'mail_file'],
            'level': 'INFO',
            'propagate': False,
        },
    },
}
