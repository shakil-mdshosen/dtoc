import os

DEV_SECRET_KEY = "dev-secret-key"

class Config:
    # The default is public, so create_app() refuses it on Toolforge: anyone
    # could sign a session cookie for any username with it.
    SECRET_KEY = os.environ.get("SECRET_KEY") or DEV_SECRET_KEY
    ON_TOOLFORGE = "TOOL_DATA_DIR" in os.environ
    SESSION_COOKIE_SECURE = ON_TOOLFORGE
    SESSION_COOKIE_HTTPONLY = True
    SESSION_COOKIE_SAMESITE = "Lax"
    # Forms may carry an embedded header image of up to 2 MB, base64-encoded.
    MAX_CONTENT_LENGTH = 8 * 1024 * 1024
    MAX_FORM_MEMORY_SIZE = 8 * 1024 * 1024

    OWNER_USERNAME = os.environ.get("OWNER_USERNAME", "MdsShakil")
    
    # OAuth configuration
    WIKI_CLIENT_ID = os.environ.get("WIKI_CLIENT_ID")
    WIKI_CLIENT_SECRET = os.environ.get("WIKI_CLIENT_SECRET")
    OAUTH_MWURI = 'https://meta.wikimedia.org/w/index.php'

    # Google Sheets sync (optional, off by default). No secret defaults:
    # a missing/invalid GOOGLE_TOKEN_KEY must fail closed, never fall back
    # to a generated or dev key (see google_tokens.py / google_auth.py).
    GOOGLE_CLIENT_ID = os.environ.get("GOOGLE_CLIENT_ID")
    GOOGLE_CLIENT_SECRET = os.environ.get("GOOGLE_CLIENT_SECRET")
    GOOGLE_TOKEN_KEY = os.environ.get("GOOGLE_TOKEN_KEY")
    GOOGLE_SYNC_ENABLED = os.environ.get("GOOGLE_SYNC_ENABLED", "0") == "1"
    
    # Database configuration
    if "TOOL_DATA_DIR" in os.environ:
        # We are on Toolforge
        import configparser
        import os
        config_parser = configparser.ConfigParser()
        config_parser.read(os.path.expanduser("~/replica.my.cnf"))
        db_user = config_parser.get("client", "user").strip("'\"")
        db_password = config_parser.get("client", "password").strip("'\"")
        db_host = "tools.db.svc.wikimedia.cloud"
        db_name = f"{db_user}__dtoc" # Toolforge user prefixed db name
        SQLALCHEMY_DATABASE_URI = f"mysql+pymysql://{db_user}:{db_password}@{db_host}/{db_name}"
    else:
        # Local Development
        basedir = os.path.abspath(os.path.dirname(__file__))
        SQLALCHEMY_DATABASE_URI = 'sqlite:///' + os.path.join(basedir, 'dtoc.db')

    SQLALCHEMY_TRACK_MODIFICATIONS = False
    
    # Toolforge drops idle database connections aggressively, which causes 500 errors.
    # pool_pre_ping checks if the connection is alive before using it.
    # pool_recycle reconnects automatically after 5 minutes (300 seconds).
    SQLALCHEMY_ENGINE_OPTIONS = {
        'pool_pre_ping': True,
        'pool_recycle': 300,
    }
