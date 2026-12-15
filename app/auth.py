import hmac
from functools import wraps
from flask import current_app, jsonify, redirect, request, session, url_for


def verify_credentials(username: str, password: str) -> bool:
    expected_user = current_app.config.get("ADMIN_USERNAME", "admin")
    expected_pass = current_app.config.get("ADMIN_PASSWORD", "")
    user_ok = hmac.compare_digest(username or "", expected_user)
    pass_ok = hmac.compare_digest(password or "", expected_pass)
    return user_ok and pass_ok


def is_authenticated() -> bool:
    return bool(session.get("authenticated") is True)


def login_required(view_func):
    @wraps(view_func)
    def wrapped(*args, **kwargs):
        if is_authenticated():
            return view_func(*args, **kwargs)
        if request.path.startswith("/api/") or request.is_json:
            return jsonify({"error": "Authentication required"}), 401
        return redirect(url_for("dashboard.login", next=request.full_path.rstrip("?")))

    return wrapped
