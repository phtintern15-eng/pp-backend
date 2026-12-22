"""
backend/config.py
MANDATORY — DB and environment configuration for cPanel/WSGI & Local Development.
Conforms strictly to Project Structure — Generalized Standard (cPanel-Oriented).
"""
import os
import tempfile
from datetime import timedelta
from urllib.parse import quote_plus
from dotenv import load_dotenv

# Base paths
BACKEND_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(BACKEND_DIR)

# Load .env before reading FRONTEND_DIR / environment settings (UTF-8 then latin-1 per cPanel spec)
env_path = os.path.join(BACKEND_DIR, ".env")
if os.path.exists(env_path):
    try:
        load_dotenv(env_path, encoding="utf-8")
    except Exception:
        try:
            load_dotenv(env_path, encoding="latin-1")
        except Exception:
            load_dotenv(env_path)
else:
    load_dotenv()

# Auto-detect frontend directory across local dev ('frontend') and cPanel ('pp.2lz.in')
_env_frontend = os.getenv("FRONTEND_DIR")
_frontend_candidates = [
    _env_frontend,
    os.path.join(PROJECT_ROOT, "frontend"),
    os.path.join(PROJECT_ROOT, "pp.2lz.in"),
    os.path.join(PROJECT_ROOT, "public_html", "pp.2lz.in"),
    os.path.join(PROJECT_ROOT, "public_html"),
]
FRONTEND_DIR = next(
    (p for p in _frontend_candidates if p and os.path.isdir(p) and os.path.isdir(os.path.join(p, "images"))),
    next((p for p in _frontend_candidates if p and os.path.isdir(p)), os.path.join(PROJECT_ROOT, "frontend")),
)
CSS_DIR = os.path.join(FRONTEND_DIR, "css")
JS_DIR = os.path.join(FRONTEND_DIR, "js")
IMAGES_DIR = os.path.join(FRONTEND_DIR, "images")
UPLOADS_DIR = os.path.join(FRONTEND_DIR, "uploads")
SQLITE_PATH = os.getenv("SQLITE_PATH") or os.path.join(
    os.getenv("LOCALAPPDATA") or tempfile.gettempdir(),
    "PrimeProperty",
    "primeproperty.db",
)

# Ensure required directories exist (non-fatal on restricted cPanel paths)
for _dir in (UPLOADS_DIR, CSS_DIR, JS_DIR, IMAGES_DIR, os.path.dirname(SQLITE_PATH)):
    try:
        os.makedirs(_dir, exist_ok=True)
    except OSError:
        pass


class Config:
    """Standardized environment and database configuration."""

    # Environment
    ENV = os.getenv("FLASK_ENV", os.getenv("ENV", "development"))
    DEBUG = os.getenv("DEBUG", "False" if ENV == "production" else "True").lower() in ("true", "1", "yes")

    # Security & Session Configuration
    SECRET_KEY = os.getenv("SECRET_KEY", "primeproperty-secret-key-production-change-in-env")
    ALGORITHM = os.getenv("ALGORITHM", "HS256")
    ACCESS_TOKEN_EXPIRE_MINUTES = int(os.getenv("ACCESS_TOKEN_EXPIRE_MINUTES", "1440"))
    SESSION_COOKIE_NAME = os.getenv("SESSION_COOKIE_NAME", "prime_session")
    SESSION_COOKIE_SECURE = os.getenv("SESSION_COOKIE_SECURE", "false").lower() in ("true", "1", "yes")
    SESSION_COOKIE_HTTPONLY = True
    SESSION_COOKIE_SAMESITE = "Lax"
    PERMANENT_SESSION_LIFETIME = timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)

    # Proxy & Hosting (cPanel Apache/LiteSpeed)
    BEHIND_PROXY = os.getenv("BEHIND_PROXY", "false").lower() in ("true", "1", "yes")
    PUBLIC_DOMAIN = os.getenv("PUBLIC_DOMAIN", "localhost:8000")

    # MySQL Database Settings (cPanel shared hosting optimized)
    MYSQL_USER = os.getenv("MYSQL_USER", "root")
    MYSQL_PASSWORD = os.getenv("MYSQL_PASSWORD", "root")
    MYSQL_HOST = os.getenv("MYSQL_HOST", "localhost")
    MYSQL_PORT = os.getenv("MYSQL_PORT", "3306")
    MYSQL_DB = os.getenv("MYSQL_DB", "primeproperty_v2")
    DB_TYPE = os.getenv("DB_TYPE", "auto").lower()

    # Shared Host Connection Pooling (Safe for cPanel max_user_connections limits)
    DB_POOL_SIZE = int(os.getenv("DB_POOL_SIZE", "2" if ENV == "production" else "10"))
    DB_MAX_OVERFLOW = int(os.getenv("DB_MAX_OVERFLOW", "2" if ENV == "production" else "20"))
    DB_POOL_RECYCLE = int(os.getenv("DB_POOL_RECYCLE", "280"))
    DB_POOL_PRE_PING = True

    # Redis Configuration (Fail-open if disabled or unreachable)
    REDIS_ENABLED = os.getenv("REDIS_ENABLED", "true").lower() in ("true", "1", "yes")
    REDIS_URL = os.getenv("REDIS_URL", "redis://127.0.0.1:6379/0")
    REDIS_KEY_PREFIX = os.getenv("REDIS_KEY_PREFIX", "pp:")

    # Optional Hosting Monitoring Configuration (cPanel UAPI & Apache Domlogs)
    CPANEL_HOST = os.getenv("CPANEL_HOST", "").strip()
    CPANEL_PORT = int(os.getenv("CPANEL_PORT", "2083"))
    CPANEL_USER = os.getenv("CPANEL_USER", "").strip()
    CPANEL_API_TOKEN = os.getenv("CPANEL_API_TOKEN", "").strip()
    CPANEL_VERIFY_SSL = os.getenv("CPANEL_VERIFY_SSL", "true").lower() in ("true", "1", "yes")
    APACHE_LOG_PATHS = os.getenv("APACHE_LOG_PATHS", "").strip()
    APP_MONITORING_FLUSH_SECONDS = int(os.getenv("APP_MONITORING_FLUSH_SECONDS", "15"))

    # Directories
    PROJECT_ROOT = PROJECT_ROOT
    BACKEND_DIR = BACKEND_DIR
    FRONTEND_DIR = FRONTEND_DIR
    FRONTEND_CANDIDATES = tuple(p for p in _frontend_candidates if p)
    CSS_DIR = CSS_DIR
    JS_DIR = JS_DIR
    IMAGES_DIR = IMAGES_DIR
    UPLOADS_DIR = UPLOADS_DIR
    SQLITE_PATH = SQLITE_PATH

    @classmethod
    def get_database_url(cls) -> str:
        url = os.getenv("DATABASE_URL")
        if url:
            return url
        if cls.DB_TYPE == "sqlite":
            return f"sqlite:///{cls.SQLITE_PATH}"
        return (
            f"mysql+pymysql://{quote_plus(cls.MYSQL_USER)}:{quote_plus(cls.MYSQL_PASSWORD)}@"
            f"{cls.MYSQL_HOST}:{cls.MYSQL_PORT}/{cls.MYSQL_DB}"
        )


config = Config()

