import hmac
from flask import Blueprint, jsonify, request

from app.services.imap_monitor import process_brevo_webhook
from app.services.settings_service import get_setting
from app.services.telegram_bot import handle_telegram_update

webhooks_bp = Blueprint("webhooks", __name__, url_prefix="/webhooks")


@webhooks_bp.route("/brevo", methods=["POST"])
def brevo_webhook():
    expected_secret = get_setting("brevo_webhook_secret").strip()
    if expected_secret:
        provided = (
            request.headers.get("X-Webhook-Secret")
            or request.args.get("secret")
            or ""
        ).strip()
        if not hmac.compare_digest(provided, expected_secret):
            return jsonify({"error": "Invalid webhook secret"}), 403

    payload = request.get_json(silent=True)
    if payload is None:
        return jsonify({"error": "Invalid JSON payload"}), 400

    res = process_brevo_webhook(payload)
    return jsonify({"ok": True, **res}), 200


@webhooks_bp.route("/telegram", methods=["POST"])
def telegram_webhook():
    payload = request.get_json(silent=True)
    if payload is None:
        return jsonify({"error": "Invalid JSON payload"}), 400
    res = handle_telegram_update(payload)
    return jsonify(res), 200
