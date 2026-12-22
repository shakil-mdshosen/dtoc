from urllib.parse import urlparse

from flask import Flask, abort, render_template, request, session
from config import DEV_SECRET_KEY, Config
from models import db, ensure_schema_upgrades

def reject_cross_site_writes():
    """CSRF guard: state-changing requests must come from our own pages.

    Browsers send ``Origin`` with every cross-site POST/PATCH/DELETE. This
    backs up the SameSite session cookie.
    """
    if request.method in ('GET', 'HEAD', 'OPTIONS'):
        return
    origin = request.headers.get('Origin')
    if origin is not None:
        if urlparse(origin).netloc != request.host:
            abort(403)
    elif request.headers.get('Sec-Fetch-Site', 'same-origin') not in ('same-origin', 'none'):
        abort(403)


def add_security_headers(response):
    response.headers.setdefault('X-Content-Type-Options', 'nosniff')
    response.headers.setdefault('X-Frame-Options', 'DENY')
    response.headers.setdefault('Referrer-Policy', 'strict-origin-when-cross-origin')
    # No form-action: "Create Google Sheet" is a POST that redirects to Google.
    response.headers.setdefault(
        'Content-Security-Policy',
        "script-src 'self' 'unsafe-inline'; object-src 'none'; "
        "base-uri 'self'; frame-ancestors 'none'")
    return response


def create_app(config_class=Config):
    app = Flask(__name__)
    app.config.from_object(config_class)
    if app.config.get('ON_TOOLFORGE') and app.config.get('SECRET_KEY') in (None, '', DEV_SECRET_KEY):
        raise RuntimeError('SECRET_KEY is not set. Create it with "toolforge envvars create SECRET_KEY".')
    app.before_request(reject_cross_site_writes)
    app.after_request(add_security_headers)

    db.init_app(app)

    from auth import auth_bp
    from forms_api import forms_bp, is_owner_user
    from export import export_bp

    app.register_blueprint(auth_bp)
    app.register_blueprint(forms_bp)
    app.register_blueprint(export_bp)

    # Google Sheets sync is optional and fail-closed: the blueprint is
    # registered only when fully configured, and google_auth itself
    # refuses every flow when it is not. Importing it must never stop
    # the app starting (e.g. Google libs not installed).
    try:
        from google_auth import google_bp, google_sync_available
        if google_sync_available(app.config):
            app.register_blueprint(google_bp)
    except Exception:  # pragma: no cover - missing optional dependency
        app.logger.warning("Google Sheets sync unavailable; continuing "
                           "without it")

    @app.route('/')
    def home():
        return render_template('home.html')

    @app.route('/privacy')
    def privacy():
        return render_template('privacy.html')

    @app.context_processor
    def inject_owner_flag():
        from auth import login_url
        return {'is_owner': is_owner_user(session.get('username')), 'login_url': login_url}

    with app.app_context():
        db.create_all()
        ensure_schema_upgrades()

    return app

app = create_app()

if __name__ == '__main__':
    app.run(debug=True)
