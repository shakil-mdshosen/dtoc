import hmac

import requests
from flask import Blueprint, current_app, session, redirect, request, url_for, flash
from requests_oauthlib import OAuth2Session
from urllib.parse import urlparse
from config import Config

auth_bp = Blueprint('auth', __name__)

AUTHORIZATION_BASE_URL = 'https://meta.wikimedia.org/w/rest.php/oauth2/authorize'
TOKEN_URL = 'https://meta.wikimedia.org/w/rest.php/oauth2/access_token'
PROFILE_URL = 'https://meta.wikimedia.org/w/rest.php/oauth2/resource/profile'
USER_AGENT = 'dtoc-toolforge/1.0 (https://dtoc.toolforge.org)'

def safe_next_url(target):
    """Return ``target`` if it is a path on this site, otherwise ``None``.

    Only relative paths such as ``/form/12`` are accepted so the login flow
    can't be abused as an open redirect to another website.
    """
    if not isinstance(target, str):
        return None
    target = target.strip()
    if not target.startswith('/') or target.startswith('//') or '\\' in target:
        return None
    parsed = urlparse(target)
    if parsed.scheme or parsed.netloc:
        return None
    return target


def current_path():
    """The path and query string of the current request, e.g. ``/form/12?x=1``."""
    path = request.full_path
    return path[:-1] if path.endswith('?') else path


def login_url(next_path=None):
    """URL of the login route that brings the user back to ``next_path`` afterwards."""
    next_path = safe_next_url(next_path or current_path())
    if not next_path or next_path.startswith(url_for('auth.login')):
        return url_for('auth.login')
    return url_for('auth.login', next=next_path)


@auth_bp.route('/login')
def login():
    session['return_to'] = safe_next_url(request.args.get('next')) or url_for('home')
    
    redirect_uri = url_for('auth.oauth_callback', _external=True)
    if redirect_uri.startswith('http://'):
        redirect_uri = redirect_uri.replace('http://', 'https://')
        
    oauth = OAuth2Session(Config.WIKI_CLIENT_ID, redirect_uri=redirect_uri)
    authorization_url, state = oauth.authorization_url(AUTHORIZATION_BASE_URL)
    
    session['oauth_state'] = state
    return redirect(authorization_url)

def _login_failed(message="Wikimedia login failed. Please try again."):
    flash(message, "danger")
    return redirect(url_for('home'))


@auth_bp.route('/login/wikimedia/callback')
def oauth_callback():
    # Single-use, and compared before anything else: otherwise a link could
    # log someone in to another person's account (login CSRF).
    expected_state = session.pop('oauth_state', None)
    state = request.args.get('state', '')
    if not expected_state or not hmac.compare_digest(expected_state.encode(), state.encode()):
        return _login_failed()
    code = request.args.get('code')
    if not code:
        return _login_failed()

    redirect_uri = url_for('auth.oauth_callback', _external=True)
    if redirect_uri.startswith('http://'):
        redirect_uri = redirect_uri.replace('http://', 'https://')

    try:
        token_response = requests.post(TOKEN_URL, data={
            'grant_type': 'authorization_code',
            'code': code,
            'redirect_uri': redirect_uri
        }, auth=(Config.WIKI_CLIENT_ID, Config.WIKI_CLIENT_SECRET),
           headers={'User-Agent': USER_AGENT}, timeout=10)
        if not token_response.ok:
            current_app.logger.warning("wikimedia token exchange failed: status=%s", token_response.status_code)
            return _login_failed()

        # Fetch the identity with the token directly; it is never kept in the session.
        oauth_client = OAuth2Session(Config.WIKI_CLIENT_ID, token=token_response.json())
        profile_response = oauth_client.get(PROFILE_URL, headers={'User-Agent': USER_AGENT}, timeout=10)
        profile = profile_response.json() if profile_response.ok else {}
    except requests.exceptions.Timeout:
        return _login_failed("Wikimedia login failed: the connection timed out. Please try again.")
    except Exception as exc:
        # The type only: messages can contain tokens or response bodies.
        current_app.logger.warning("wikimedia login failed: %s", type(exc).__name__)
        return _login_failed()

    username = profile.get('username') if isinstance(profile, dict) else None
    if not username or not isinstance(username, str):
        return _login_failed()

    return_to = safe_next_url(session.get('return_to')) or url_for('home')
    session.clear()  # nothing from a previous account carries over
    session['username'] = username
    # The consumer's grant includes email access. Keep the address only if
    # the user has confirmed it; forms that collect emails require one.
    email = (profile.get('email') or '').strip()
    session['email'] = email if email and profile.get('confirmed_email') else None
    session['email_checked'] = True
    return redirect(return_to)


@auth_bp.route('/logout')
def logout():
    session.clear()
    return redirect(url_for('home'))
