import os
import secrets
from datetime import timedelta
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent

PLACEHOLDER_SECRETS = {
    "",
    "replace-with-a-long-random-secret-key",
    "changeme",
    "secret",
}


def normalize_database_url(raw_url: str | None) -> str:
    if not raw_url:
        return f"sqlite:///{BASE_DIR / 'instance' / 'medivault.db'}"
    url = raw_url.strip()
    if url.startswith("postgres://"):
        return "postgresql+psycopg2://" + url[len("postgres://") :]
    if url.startswith("postgresql://"):
        return "postgresql+psycopg2://" + url[len("postgresql://") :]
    return url


def _load_or_create_dev_secret() -> str:
    inst_dir = BASE_DIR / "instance"
    inst_dir.mkdir(parents=True, exist_ok=True)
    secret_file = inst_dir / ".dev_secret_key"
    if secret_file.exists():
        val = secret_file.read_text(encoding="utf-8").strip()
        if len(val) >= 32:
            return val
    generated = secrets.token_hex(32)
    secret_file.write_text(generated, encoding="utf-8")
    try:
        os.chmod(secret_file, 0o600)
    except OSError:
        pass
    return generated


def resolve_env_mode() -> str:
    return os.environ.get("FLASK_ENV", os.environ.get("APP_ENV", "development")).strip().lower()


class Config:
    ENV_MODE = resolve_env_mode()
    SECRET_KEY = os.environ.get("SECRET_KEY") or _load_or_create_dev_secret()
    SQLALCHEMY_DATABASE_URI = normalize_database_url(os.environ.get("DATABASE_URL"))
    SQLALCHEMY_TRACK_MODIFICATIONS = False
    SQLALCHEMY_ENGINE_OPTIONS = {"pool_pre_ping": True}

    # Demo / synthetic data restrictions: disabled by default unless explicitly opted in during dev/demo
    DEMO_MODE = (
        ENV_MODE in ("development", "dev", "demo", "testing")
        and os.environ.get("MEDIVAULT_DEMO_MODE", "false").strip().lower() in ("true", "1", "yes")
    )

    # Reverse proxy & rate limiting
    TRUST_PROXY_HEADERS = os.environ.get("TRUST_PROXY_HEADERS", "false").lower() == "true"
    RATELIMIT_ENABLED = os.environ.get("RATELIMIT_ENABLED", "true").lower() == "true"
    RATELIMIT_STORAGE_URI = os.environ.get("RATELIMIT_STORAGE_URI", "memory://")

    # Session & CSRF security
    SESSION_COOKIE_HTTPONLY = True
    SESSION_COOKIE_SAMESITE = "Lax"
    SESSION_COOKIE_SECURE = os.environ.get("SESSION_COOKIE_SECURE", "false").lower() == "true"
    REMEMBER_COOKIE_HTTPONLY = True
    REMEMBER_COOKIE_SAMESITE = "Lax"
    REMEMBER_COOKIE_SECURE = SESSION_COOKIE_SECURE
    PERMANENT_SESSION_LIFETIME = timedelta(hours=8)
    WTF_CSRF_TIME_LIMIT = 3600

    # Timezone & regional defaults
    APP_TIMEZONE = os.environ.get("APP_TIMEZONE", "Asia/Kolkata")
    DEFAULT_EMERGENCY_NUMBER = os.environ.get("DEFAULT_EMERGENCY_NUMBER", "112")
    # Admin signup is available only while the operator-provisioned invite code is set.
    ADMIN_SETUP_TOKEN = os.environ.get("ADMIN_SETUP_TOKEN", "").strip()

    # WebAuthn origins default to the current HTTPS host; set explicit values if using a custom domain.
    WEBAUTHN_ORIGIN = os.environ.get("WEBAUTHN_ORIGIN", "").strip() or None
    WEBAUTHN_RP_ID = os.environ.get("WEBAUTHN_RP_ID", "").strip() or None
    WEBAUTHN_GRANT_TTL_SECONDS = 120

    # Secure file uploads
    UPLOAD_FOLDER = str(
        Path(os.environ.get("UPLOAD_FOLDER", BASE_DIR / "instance" / "uploads")).resolve()
    )
    MAX_CONTENT_LENGTH = int(os.environ.get("MAX_CONTENT_LENGTH", 5 * 1024 * 1024))  # 5 MB
    ALLOWED_REPORT_EXTENSIONS = {"pdf", "png", "jpg", "jpeg", "txt"}


class DevelopmentConfig(Config):
    ENV_MODE = "development"


class ProductionConfig(Config):
    ENV_MODE = "production"
    DEMO_MODE = False
    TRUST_PROXY_HEADERS = os.environ.get("TRUST_PROXY_HEADERS", "true").lower() == "true"
    SESSION_COOKIE_SECURE = os.environ.get("SESSION_COOKIE_SECURE", "true").lower() == "true"
    REMEMBER_COOKIE_SECURE = SESSION_COOKIE_SECURE
    SECRET_KEY = os.environ.get("SECRET_KEY", "").strip()


class TestConfig(Config):
    TESTING = True
    ENV_MODE = "testing"
    DEMO_MODE = False
    RATELIMIT_ENABLED = False
    SQLALCHEMY_DATABASE_URI = "sqlite:///:memory:"
    WTF_CSRF_ENABLED = True
    SECRET_KEY = "test-secret-key-not-for-production"


def get_config_class():
    mode = resolve_env_mode()
    if mode == "production":
        return ProductionConfig
    if mode == "testing":
        return TestConfig
    return DevelopmentConfig
