import os
import click
from dotenv import load_dotenv
from flask import Flask, redirect, render_template, request, url_for
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from flask_login import LoginManager, current_user
from flask_migrate import Migrate
from flask_wtf.csrf import CSRFProtect
from werkzeug.middleware.proxy_fix import ProxyFix
from config import Config, PLACEHOLDER_SECRETS
from app.models import User, db

login_manager = LoginManager()
csrf = CSRFProtect()
migrate = Migrate()
limiter = Limiter(key_func=get_remote_address, default_limits=[])


@login_manager.user_loader
def load_user(user_id):
    user = db.session.get(User, int(user_id))
    if user and user.account_status in ("active", "pending"):
        return user
    return None


def create_app(config_class=Config):
    load_dotenv()
    app = Flask(__name__, instance_relative_config=True)
    app.config.from_object(config_class)

    if app.config.get("ENV_MODE") == "production":
        sec = (app.config.get("SECRET_KEY") or "").strip()
        if sec in PLACEHOLDER_SECRETS or len(sec) < 24:
            raise RuntimeError(
                "SECRET_KEY environment variable must be set to a strong random value (>=24 chars) in production."
            )
        app.config["DEMO_MODE"] = False

    if app.config.get("TRUST_PROXY_HEADERS"):
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_prefix=1)

    os.makedirs(app.instance_path, exist_ok=True)
    os.makedirs(app.config["UPLOAD_FOLDER"], exist_ok=True)

    db.init_app(app)
    migrate.init_app(app, db)
    login_manager.init_app(app)
    login_manager.login_view = "auth.login"
    login_manager.login_message = "Please sign in to access MediVault."
    login_manager.login_message_category = "warning"
    csrf.init_app(app)

    app.config.setdefault("RATELIMIT_ENABLED", not app.config.get("TESTING", False))
    limiter.init_app(app)

    from app.auth import auth_bp
    from app.patient import patient_bp
    from app.doctor import doctor_bp
    from app.admin import admin_bp

    app.register_blueprint(auth_bp)
    app.register_blueprint(patient_bp)
    app.register_blueprint(doctor_bp)
    app.register_blueprint(admin_bp)

    @app.route("/")
    def index():
        if current_user.is_authenticated:
            from app.auth.routes import redirect_for_user

            return redirect_for_user(current_user)
        return redirect(url_for("auth.login"))

    @app.after_request
    def apply_security_headers(response):
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        response.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
            "font-src 'self'; img-src 'self' data:; frame-ancestors 'none'; "
            "base-uri 'self'; form-action 'self'",
        )
        if request.is_secure or app.config.get("ENV_MODE") == "production":
            response.headers.setdefault(
                "Strict-Transport-Security", "max-age=31536000; includeSubDomains"
            )
        return response

    @app.errorhandler(403)
    def forbidden(_err):
        return render_template("errors/403.html"), 403

    @app.errorhandler(404)
    def not_found(_err):
        return render_template("errors/404.html"), 404

    @app.errorhandler(413)
    def file_too_large(_err):
        return render_template("errors/413.html"), 413

    @app.errorhandler(429)
    def too_many_requests(_err):
        return render_template("errors/429.html"), 429

    # CLI commands for secure administrator bootstrap, demo account review, and demo seeding
    @app.cli.command("create-admin")
    @click.option("--name", prompt=True, help="Full name of the administrator")
    @click.option("--email", prompt=True, help="Email address of the administrator")
    @click.option("--password", prompt=True, hide_input=True, confirmation_prompt=True)
    def create_admin_cmd(name, email, password):
        """Securely create an administrator account via CLI."""
        from app.services.seed import create_admin_account

        admin = create_admin_account(name, email, password)
        click.echo(f"Administrator ready: {admin.email} (id={admin.id})")

    @app.cli.command("bootstrap-admin")
    def bootstrap_admin_cmd():
        """Create DB schema and initial admin from ADMIN_EMAIL / ADMIN_PASSWORD env vars (for Render deploys)."""
        from app.services.schema_upgrade import ensure_schema_upgraded
        from app.services.seed import create_admin_account

        ensure_schema_upgraded()
        email = (os.environ.get("ADMIN_EMAIL") or "").strip()
        password = os.environ.get("ADMIN_PASSWORD") or ""
        name = (os.environ.get("ADMIN_NAME") or "MediVault Administrator").strip()
        if not email or not password:
            click.echo("ADMIN_EMAIL / ADMIN_PASSWORD not set; skipping automatic admin bootstrap.")
            return
        if len(password) < 8:
            raise click.ClickException("ADMIN_PASSWORD must be at least 8 characters.")
        admin = create_admin_account(name, email, password)
        click.echo(f"Bootstrapped administrator: {admin.email} (id={admin.id})")

    @app.cli.command("review-demo-accounts")
    def review_demo_accounts_cmd():
        """List synthetic demo/test accounts (@medivault.health / @example.com) before deployment without deleting data."""
        from app.services.seed import find_demo_and_test_accounts

        accounts = find_demo_and_test_accounts()
        if not accounts:
            click.echo("No synthetic @medivault.health or @example.com accounts found.")
            return
        click.echo(f"Found {len(accounts)} synthetic/demo or test account(s):")
        for u in accounts:
            click.echo(f"  - id={u.id:<3} role={u.role:<8} status={u.account_status:<10} email={u.email} ({u.full_name})")

    @app.cli.command("seed-demo")
    def seed_demo_cmd():
        """Initialize tables and seed demonstration records (requires DEMO_MODE)."""
        from app.services.seed import seed_demo_data

        if not app.config.get("DEMO_MODE"):
            raise click.ClickException(
                "seed-demo requires development/demo mode (set FLASK_ENV=development and MEDIVAULT_DEMO_MODE=true)."
            )
        db.create_all()
        seeded = seed_demo_data()
        click.echo("Demo data seeded." if seeded else "Database already contains clinical records.")

    @app.context_processor
    def inject_template_globals():
        from app.models import Notification
        from app.services.time_utils import (
            format_dt_local,
            format_hhmm_12h,
            get_tz_abbr,
            get_tz_label,
            now_local,
        )

        unread_count = 0
        if current_user.is_authenticated:
            unread_count = Notification.query.filter_by(
                user_id=current_user.id, is_read=False
            ).count()
        return {
            "unread_notification_count": unread_count,
            "format_hhmm_12h": format_hhmm_12h,
            "format_dt_local": format_dt_local,
            "current_local_dt": now_local(),
            "app_timezone": app.config.get("APP_TIMEZONE", "Asia/Kolkata"),
            "tz_abbr": get_tz_abbr(),
            "tz_label": get_tz_label(),
            "demo_mode": bool(app.config.get("DEMO_MODE", False)),
        }

    # Only run lightweight auto-schema-upgrade automatically outside multi-worker production boots
    # (or run safely when SQLite / AUTO_SCHEMA_UPGRADE is enabled)
    if app.config.get("ENV_MODE") != "production" or os.environ.get("MEDIVAULT_AUTO_UPGRADE_DB", "true").lower() == "true":
        with app.app_context():
            from app.services.schema_upgrade import ensure_schema_upgraded

            ensure_schema_upgraded()

    return app
