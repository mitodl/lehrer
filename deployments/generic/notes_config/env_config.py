# ruff: noqa: INP001
"""
Django settings module for edx-notes-api — generic Open edX deployment.

Loads all configuration from environment variables, following the same
pattern as the Kubernetes-ready env_config.py used in operator deployments.
"""

import json
import os

from django.core.exceptions import ImproperlyConfigured
from notesserver.settings.common import *  # noqa: F403

DEBUG = False
TEMPLATE_DEBUG = False
DISABLE_TOKEN_CHECK = False

REQUIRED_ENV_VARS = [
    "DB_HOST",
    "DB_NAME",
    "DB_USER",
    "DB_PASSWORD",
    "DJANGO_SECRET_KEY",
    "OAUTH_CLIENT_ID",
    "OAUTH_CLIENT_SECRET",
]

# Search backend selection. notesapi/v1/views/__init__.py serves Elasticsearch
# unless ES_DISABLED is true, then Meilisearch when MEILISEARCH_ENABLED is
# true, otherwise a LIKE query over the Note model in the application
# database. lehrer deployments don't run Elasticsearch, so ES_DISABLED is
# fixed here rather than read from the environment.
ES_DISABLED = True
MEILISEARCH_ENABLED = os.environ.get("MEILISEARCH_ENABLED", "false").lower() == "true"

# Refuse a deployment that still asks for Elasticsearch rather than quietly
# serving it the database search. That includes one that sets
# ELASTICSEARCH_DSL_HOST and leaves ELASTICSEARCH_DSL_DISABLED unset, which
# this module used to treat as Elasticsearch enabled.
ES_REQUESTED = (
    os.environ.get(
        "ELASTICSEARCH_DSL_DISABLED",
        "false" if os.environ.get("ELASTICSEARCH_DSL_HOST") else "true",
    ).lower()
    != "true"
)
if ES_REQUESTED:
    msg = (
        "Elasticsearch is not supported for notes; set MEILISEARCH_ENABLED "
        "for search and unset ELASTICSEARCH_DSL_HOST and "
        "ELASTICSEARCH_DSL_DISABLED."
    )
    raise ImproperlyConfigured(msg)

if MEILISEARCH_ENABLED:
    REQUIRED_ENV_VARS.append("MEILISEARCH_API_KEY")

missing_vars = [var for var in REQUIRED_ENV_VARS if not os.environ.get(var)]
if missing_vars:
    missing_vars_str = ", ".join(missing_vars)
    msg = f"Missing required environment variables: {missing_vars_str}"
    raise ImproperlyConfigured(msg)

SECRET_KEY = os.environ["DJANGO_SECRET_KEY"]

CLIENT_ID = os.environ["OAUTH_CLIENT_ID"]
CLIENT_SECRET = os.environ["OAUTH_CLIENT_SECRET"]

DATABASES = {
    "default": {
        "ENGINE": os.environ.get("DB_ENGINE", "django.db.backends.mysql"),
        "HOST": os.environ["DB_HOST"],
        "NAME": os.environ["DB_NAME"],
        "USER": os.environ["DB_USER"],
        "PASSWORD": os.environ["DB_PASSWORD"],
        "PORT": int(os.environ.get("DB_PORT", "3306")),
        "OPTIONS": {
            "connect_timeout": int(os.environ.get("DB_CONNECT_TIMEOUT", "10")),
        },
    }
}

ELASTICSEARCH_DSL = {}
# notesserver.settings.common sets its own ES_DISABLED = False at import
# time, so the star-import above has already put ES_APPS into
# INSTALLED_APPS. Left there, django_elasticsearch_dsl's AppConfig.ready()
# installs RealTimeSignalProcessor on Note save/delete. That is inert today
# only because NoteDocument is reachable solely through
# views/elasticsearch.py, which is not imported when ES is off -- an accident
# of import order, not a guarantee. Drop the apps so no signal handler is
# registered in the first place.
INSTALLED_APPS = [app for app in INSTALLED_APPS if app not in ES_APPS]  # noqa: F405

if MEILISEARCH_ENABLED:
    MEILISEARCH_URL = os.environ.get("MEILISEARCH_URL", "http://meilisearch:7700")
    MEILISEARCH_API_KEY = os.environ["MEILISEARCH_API_KEY"]
    MEILISEARCH_INDEX = os.environ.get("MEILISEARCH_INDEX", "student_notes")

STORAGES = {
    "default": {
        "BACKEND": os.environ.get(
            "DEFAULT_FILE_STORAGE", "django.core.files.storage.FileSystemStorage"
        ),
    },
    "staticfiles": {
        "BACKEND": os.environ.get(
            "STATICFILES_STORAGE",
            "django.contrib.staticfiles.storage.StaticFilesStorage",
        ),
    },
}

_jwt_issuer_raw = os.environ.get("JWT_ISSUER", "[]")
try:
    _jwt_issuer = json.loads(_jwt_issuer_raw)
    if isinstance(_jwt_issuer, str):
        _jwt_issuer = [_jwt_issuer]
except json.JSONDecodeError:
    _jwt_issuer = [_jwt_issuer_raw]

JWT_AUTH = {
    "JWT_AUTH_HEADER_PREFIX": "JWT",
    "JWT_ISSUER": _jwt_issuer,
    "JWT_PUBLIC_SIGNING_JWK_SET": os.environ.get("JWT_PUBLIC_SIGNING_JWK_SET"),
    "JWT_AUTH_COOKIE_HEADER_PAYLOAD": "edx-jwt-cookie-header-payload",
    "JWT_AUTH_COOKIE_SIGNATURE": "edx-jwt-cookie-signature",
    "JWT_ALGORITHM": "HS256",
}

ALLOWED_HOSTS = os.environ.get("ALLOWED_HOSTS", "*").split(",")
CSRF_TRUSTED_ORIGINS = (
    os.environ.get("CSRF_TRUSTED_ORIGINS", "").split(",")
    if os.environ.get("CSRF_TRUSTED_ORIGINS")
    else []
)

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "verbose": {
            "format": "{levelname} {asctime} {module} {message}",
            "style": "{",
        },
    },
    "handlers": {
        "console": {
            "level": "DEBUG",
            "class": "logging.StreamHandler",
            "formatter": "verbose",
        },
    },
    "root": {
        "handlers": ["console"],
        "level": os.getenv("DJANGO_LOG_LEVEL", "INFO"),
    },
}
