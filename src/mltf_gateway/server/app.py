import copy
import logging
import os
import sys
import time

from dotenv import load_dotenv
from flask import Flask, render_template, g, session, jsonify
from flask_login import login_required
from prometheus_flask_exporter import PrometheusMetrics
from werkzeug.middleware.proxy_fix import ProxyFix

import mltf_gateway.server.constants as constants
from ..executors.ssam_executor import get_jwt_expiration
from .api_views.gateway_api import gateway_api_bp
from .api_views.token_api import token_api_bp
from .extensions import db, login_manager
from .models.user import User
from .utils import init_db
from .views.auth import auth_bp
from .views.token import token_bp
from .gateway_server import GatewayServer

logger = logging.getLogger(__name__)

_metrics_initialized = False


def _init_metrics(app):
    """
    Attach the Prometheus exporter to the first app built in this process.

    /metrics then serves flask RED series plus the custom counters from the
    default registry; subsequent create_app() calls (tests) skip it because
    prometheus_client collectors are process-global.
    """
    global _metrics_initialized
    if _metrics_initialized:
        return
    PrometheusMetrics(app)
    _metrics_initialized = True


def init_routes(app):
    """
    Initialize application routes
    Args:
        app: Flask application instance
    Returns: None
    """

    @app.before_request
    def load_user():
        # Example: pull user from session, header, or DB
        user_id = session.get("_user_id", None)
        if user_id:
            g.user = db.session.get(User, int(user_id))
        else:
            g.user = None

    @app.route("/healthz")
    def health():
        executor = app.extensions["mltf_gateway"]
        executor_status = executor.get_health()

        # Find nearest token expiration
        nearest_expiry = None
        for token_name, token_obj in [
            ("auth", executor.executor._auth_token),
            ("slurm", executor.executor._slurm_token),
        ]:
            if token_obj.token:
                try:
                    exp = get_jwt_expiration(token_obj.token)
                    if exp > 0:
                        if nearest_expiry is None or exp < nearest_expiry[1]:
                            nearest_expiry = (token_name, exp)
                except Exception:
                    pass

        health_response = {"executor_status": executor_status}

        if nearest_expiry:
            health_response["nearest_token_expires_at"] = nearest_expiry[1]
            health_response["nearest_token_name"] = nearest_expiry[0]
            health_response["nearest_token_minutes_remaining"] = int(
                (nearest_expiry[1] - time.time()) / 60
            )

        if executor.executor.degraded:
            health_response["status"] = "degraded"
            health_response["message"] = (
                "Gateway running in degraded mode — tokens invalid"
            )
            return jsonify(health_response), 503

        health_response["status"] = "ok"
        return jsonify(health_response), 200

    @app.route("/")
    @login_required
    def landing():
        return render_template("landing.html")

    @app.route("/api/config")
    @app.route("/.config")
    def server_config():
        oauth2_config = copy.deepcopy(constants.OAUTH2_CONFIG)
        if "email" in oauth2_config["userinfo"]:
            del oauth2_config["userinfo"]["email"]
        if "client_secret" in oauth2_config:
            del oauth2_config["client_secret"]

        conf = {
            "oauth_config": oauth2_config,
            "oauth_issuer": constants.ISSUER,
            "well_known_url": f"{constants.ISSUER}/.well-known/openid-configuration",
            "device_authorization_endpoint": f"{constants.BASE_URL}/device",
        }
        return jsonify(conf), 200


def create_app():
    """
        Create and configure the Flask application

    Returns:
        app: Flask application instance
    """
    import sys

    # Skip init_db if running alembic
    skip_init_db = any("alembic" in arg for arg in sys.argv)

    app = Flask(__name__)

    # Trust one hop of X-Forwarded-* so OIDC redirect URIs built with
    # url_for(..., _external=True) match the public origin behind a proxy.
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)

    app.register_blueprint(auth_bp, url_prefix="/auth")
    app.register_blueprint(token_bp, url_prefix="/token")
    app.register_blueprint(token_api_bp, url_prefix="/api/token")
    app.register_blueprint(gateway_api_bp, url_prefix="/api")
    load_dotenv(dotenv_path=os.path.join(os.getcwd(), ".env"), verbose=True)

    # Refuse to start with an insecure default: SECRET_KEY signs session
    # cookies, so a shared fallback would let anyone forge sessions.
    secret_key = os.environ.get("SECRET_KEY")
    if not secret_key:
        raise RuntimeError(
            "SECRET_KEY environment variable is not set — refusing to start "
            "with an insecure default. Generate one with: "
            "python3 -c 'import secrets; print(secrets.token_hex(32))'"
        )
    app.config["SECRET_KEY"] = secret_key
    # TLS terminates at the edge (nginx / ingress), so cookies are only ever
    # sent over HTTPS.
    app.config["SESSION_COOKIE_SECURE"] = True
    app.config["SQLALCHEMY_DATABASE_URI"] = os.environ.get(
        "DATABASE_URL", "sqlite:///mltf_gateway.db"
    )

    # init extensions
    db.init_app(app)
    login_manager.init_app(app)
    if not hasattr(app, "extensions"):
        app.extensions = {}

    executor_name = os.environ.get("MLTF_EXECUTOR", "ssam")
    try:
        app.extensions["mltf_gateway"] = GatewayServer(executor_name=executor_name)
    except ValueError as e:
        logger.error(f"Failed to start gateway: {e}")
        sys.exit(1)

    if app.extensions["mltf_gateway"].executor.degraded:
        logger.warning("Gateway running in degraded mode")

    init_routes(app)

    # One metrics surface per process (RED + counters on the default
    # registry); repeated create_app() calls in tests must not re-register.
    _init_metrics(app)

    with app.app_context():
        if not skip_init_db:
            init_db()

    return app
