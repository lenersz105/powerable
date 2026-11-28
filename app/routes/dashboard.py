"""Dashboard blueprint: live outlet monitor.

Reads only outlets owned by the signed-in user. No measurements are generated
here; cards show em dashes until fresh, authenticated telemetry is available.
"""

from flask import Blueprint, current_app, render_template
from flask_login import current_user, login_required

from app.services import device_service, qr_service, telemetry_service
from app.utils import generation_stamp

dashboard_bp = Blueprint("dashboard", __name__)


@dashboard_bp.after_request
def _no_store(response):
    """Prevent a signed-in live dashboard from being served from browser cache."""

    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    response.headers["Pragma"] = "no-cache"
    response.headers["Expires"] = "0"
    return response


@dashboard_bp.route("/")
@login_required
def index():
    """Live monitor for the current user's registered outlets."""

    outlets = device_service.get_user_outlets(current_user.id)
    generated_at, revision = generation_stamp()

    try:
        public_base_url = qr_service.get_public_base_url()
    except qr_service.QRNetworkError:
        public_base_url = None

    return render_template(
        "dashboard/index.html",
        title="Live Dashboard",
        outlets=outlets,
        counts=device_service.outlet_status_counts(outlets),
        public_base_url=public_base_url,
        dashboard_generated_at=generated_at,
        dashboard_revision=revision,
        heartbeat_timeout_seconds=int(
            current_app.config.get("DEVICE_HEARTBEAT_TIMEOUT_SECONDS", 60)
        ),
        hardware_freshness_seconds=int(
            current_app.config.get("HARDWARE_STATUS_FRESHNESS_SECONDS", 60)
        ),
        telemetry_by_device=telemetry_service.build_all_socket_telemetry(outlets),
        telemetry_freshness_seconds=telemetry_service.telemetry_freshness_seconds(),
        telemetry_initializing_grace_seconds=telemetry_service.initializing_grace_seconds(),
        electricity_rate_php_kwh=telemetry_service.electricity_rate(),
        bulk_controls_enabled=any(
            outlet.relay_controls_enabled for outlet in outlets
        ),
    )
