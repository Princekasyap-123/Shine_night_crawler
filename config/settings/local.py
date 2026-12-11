from .base import *  # noqa: F401,F403

DEBUG = True

ALLOWED_HOSTS = ["localhost", "127.0.0.1"]

# Sqlite for local dev so no Postgres setup is needed just to run
# migrations or exercise the crawler against a real Shine session.
DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": BASE_DIR / "db.sqlite3",  # noqa: F405
        # Several workers share this file; wait for a writer to finish
        # instead of raising "database is locked" after 5 seconds.
        "OPTIONS": {"timeout": 30},
    }
}
