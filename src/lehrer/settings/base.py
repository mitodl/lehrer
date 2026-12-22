"""Shared production settings base for both LMS and CMS.

Injected by the lehrer Dagger build into both:
  /openedx/edx-platform/lms/envs/models/base.py
  /openedx/edx-platform/cms/envs/models/base.py

Each service's ``aqueduct.py`` imports from this module using a relative
import (``from .models.base import ProductionSettingsMixin``), so the
single source file works correctly in both namespaces without cross-service
imports.

Settings loading strategy
-------------------------
pydantic-settings sources are ordered highest-to-lowest priority:

1. **Environment variables** — flat scalar settings injected via K8s
   ``envFrom: configMapRef`` (non-secret) and ``envFrom: secretRef``
   (Vault-rendered secrets).  This is the preferred mechanism for any
   setting whose value is a primitive: string, int, bool, or float.

2. **YAML files** (``OL_SETTINGS_DIR``, sorted 00 → 82) — used only for
   settings whose value is a complex type: list, nested dict, etc.
   (``DATABASES``, ``CACHES``, ``JWT_AUTH``, ``FEATURES``, ``MODULESTORE``,
   ``ALLOWED_HOSTS``, …).  Omitted entirely when no YAML files are present
   (e.g. during local development without a K8s config directory).

3. **AqueductSettings field defaults** — typed snapshot of ``common.py``
   defaults produced by django-aqueduct codegen v2
   (``manage.py generate_aqueduct_settings`` static AST discovery; see
   ``OpenedxPlatform.regenerate_aqueduct_settings``).

Class hierarchy
---------------
The generated ``AqueductSettings`` model subclasses ``BaseSettings`` directly
(pure codegen output, never hand-edited).  Each service's entry module composes
``class <Svc>ProductionSettings(ProductionSettingsMixin, AqueductSettings)`` —
**mixin first**, so this mixin's field declarations win in the pydantic MRO over
the generated defaults.  That precedence is what makes the type corrections and
the structural deferrals below take effect.

Overlay & the openedx plugin framework
--------------------------------------
codegen v2 discovers settings by static AST analysis of ``common.py`` — it never
imports the module, so it cannot see what openedx's ``add_plugins()`` does at
*runtime*.  That splits into two different problems with two different fixes.

**Structural appends** — plugin apps appended to ``INSTALLED_APPS``, middleware,
auth backends, template context processors — make a generated default
plugin-*incomplete*.  These are handled by
``configure_django_settings(base="<svc>.envs.common")`` in each entry module: as
of django-aqueduct 0.10.0 the overlay keeps a model field only when it is
*meaningfully carried* — set by a settings source (env/YAML) or assigned by a
``@model_validator``.  A field left at its static generated default
(``INSTALLED_APPS`` and friends) defers to the live, plugin-complete base value
(the base is imported at runtime, so ``add_plugins`` has already run).  So this
mixin does **not** need to redeclare those settings; the framework defers them
automatically.  A validator that must *extend* a plugin-complete list runs as a
``post_configure`` hook instead (see a deployment's LMS entry module).

**Names a plugin's ``plugin_settings()`` hook assigns** are not fixed by that
deferral.  Deferring hands back the plugin's own default, but there is still no
*field*, and the env source binds per declared field — so the pod's value for
that name is dropped rather than applied, and the plugin default becomes
unoverridable.  django-aqueduct 0.14.0 closes this: regeneration passes
``--openedx-plugins <svc>.djangoapp``, which reads each *installed* plugin's
``plugin_settings()`` by AST (still no imports) and declares what it assigns.
Those fields therefore land in the generated model of the deployments that pin
the plugin, and nowhere else — they do not belong in this shared mixin, which
every deployment group composes.

Reusable-derivations note
-------------------------
django-aqueduct 0.7.0+ ships a ``derivations`` library (``database_config``,
``redis_cache``, ``first_url``, ``feature_flags``, ``admins_from_csv``).  It was
evaluated for the validators below and does **not** fit: they target standalone
apps (URL-based ``DATABASES``, Redis ``CACHES``, ``FEATURE_*``-prefix collection)
whereas these are edx-platform-structural (scalar → nested ``DATABASES``,
YAML-provided ``CACHES``, reverse ``ENABLE_*`` → ``FEATURES`` mirroring).  This
module is also mypy-checked inside lehrer's own venv, which does not depend on
``django_aqueduct``, so it cannot import that library regardless.
"""

from __future__ import annotations

import ast
import os
from collections.abc import Sequence
from importlib.machinery import PathFinder, SourceFileLoader
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import quote

from pydantic import Field, field_validator, model_validator
from pydantic_settings import (
    BaseSettings,
    NoDecode,
    SettingsConfigDict,
    YamlConfigSettingsSource,
)


class PathString(str):
    """String subclass that acts like a Path object for path-related operations.

    This bridges the gap between edx-platform code that expects Path objects
    (using the '/' operator) and code that expects string methods (like isdir()).
    """

    def __truediv__(self, other: str | Path) -> PathString:
        """Support the '/' operator for path joining."""
        return PathString(str(Path(self) / other))

    def __rtruediv__(self, other: str | Path) -> PathString:
        """Support reverse '/' operator."""
        return PathString(str(Path(other) / self))

    def is_dir(self) -> bool:
        """pathlib.Path style directory check."""
        return Path(self).is_dir()

    def isdir(self) -> bool:
        """os.path style directory check (backward compatibility)."""
        return self.is_dir()


# ---------------------------------------------------------------------------
# Config-sources directory
# ---------------------------------------------------------------------------

_DEFAULT_SETTINGS_DIR = "/openedx/config-sources"
_SETTINGS_DIR = os.environ.get("OL_SETTINGS_DIR", _DEFAULT_SETTINGS_DIR)


# ---------------------------------------------------------------------------
# Derived-settings resolution
# ---------------------------------------------------------------------------


def resolve_derived_settings(module_name: str, *, max_passes: int = 25) -> None:
    """Resolve ``openedx.core.lib.derived.Derived`` sentinels left in *module*.

    edx-platform's own settings modules leave dozens of values (``LOCALE_PATHS``,
    queue/routing-key names, callback URLs, …) as ``Derived(calculate_value)``
    placeholders, meant to be resolved once via ``derive_settings(__name__)`` as
    the last line of the settings module — see ``openedx.core.lib.derived`` and
    how ``lms/cms.envs.production`` use it.

    ``derive_settings`` assumes its single pass sees dependencies before
    dependents, true for a module's own natural (declaration-order) ``__dict__``
    but not for this settings stack: ``django_aqueduct``'s base-settings
    collection reads ``common.py`` via ``dir(module)``, which sorts
    *alphabetically* — so e.g. ``ENTERPRISE_ENROLLMENT_API_URL`` (whose
    ``Derived`` lambda reads ``LMS_INTERNAL_ROOT_URL``) lands before
    ``LMS_INTERNAL_ROOT_URL`` itself, and edx-platform's single pass raises
    instead of resolving it. This resolves the same sentinels per-key, retrying
    whatever isn't ready yet against the results of everything already resolved
    this pass, so ordering doesn't matter — only a genuine circular reference
    would fail to converge.
    """
    import sys  # noqa: PLC0415

    from openedx.core.lib.derived import _derive_recursively  # type: ignore[import-not-found]  # noqa: PLC0415

    module = sys.modules[module_name]
    the_dict = vars(module)
    pending = {
        key: value
        for key, value in the_dict.items()
        if key.isupper() and not key.startswith("_")
    }
    last_exc: BaseException | None = None
    for _pass in range(max_passes):
        if not pending:
            return
        still_pending: dict[str, Any] = {}
        for key, value in pending.items():
            try:
                the_dict[key] = _derive_recursively(module, value)
            except (TypeError, AttributeError) as exc:
                still_pending[key] = value
                last_exc = exc
        if len(still_pending) == len(pending):
            assert last_exc is not None  # noqa: S101
            raise last_exc
        pending = still_pending
    assert last_exc is not None  # noqa: S101
    raise last_exc


def _sorted_yaml_files(settings_dir: str) -> list[Path]:
    """Return complex-type YAML files from *settings_dir*, sorted lexicographically.

    Flat scalar settings arrive via environment variables (envFrom ConfigMaps /
    Secrets); these YAML files hold only the structured values that don't map
    cleanly to individual env vars (dicts, lists, etc.).

    Supports two directory layouts:

    Nested (K8s default)::

        <settings_dir>/<name>/<name>.yaml   ← one sub-dir per ConfigMap/Secret

    Flat (local testing)::

        <settings_dir>/*.yaml
    """
    if not settings_dir:
        return []
    base = Path(settings_dir)
    if not base.is_dir():
        return []
    nested = sorted(base.glob("*/*.yaml"))
    return nested if nested else sorted(base.glob("*.yaml"))


def merge_jwt_signing_keys(settings: dict[str, Any], model: Any) -> None:
    """Merge the JWT_*_SIGNING_JWK* scalars into the JWT_AUTH dict.

    edx-platform signs JWTs with ``JWT_AUTH["JWT_PRIVATE_SIGNING_JWK"]`` and
    fails the login outright when it is unset. A deployment that supplies
    JWT_AUTH through YAML sets neither scalar, so this leaves it alone.
    ``apply_production_settings`` calls it once JWT_AUTH holds common.py's dict
    with the YAML merged in.
    """
    keys = {
        name: getattr(model, name)
        for name in ("JWT_PRIVATE_SIGNING_JWK", "JWT_PUBLIC_SIGNING_JWK_SET")
        if getattr(model, name, "")
    }
    if keys:
        settings["JWT_AUTH"] = {**settings["JWT_AUTH"], **keys}


# The drf-spectacular settings that accept "SIDECAR", meaning "serve this asset
# from the drf_spectacular_sidecar app's static files".
_SPECTACULAR_SIDECAR_ASSETS = (
    "SWAGGER_UI_DIST",
    "SWAGGER_UI_FAVICON_HREF",
    "REDOC_DIST",
)


def drop_unservable_spectacular_assets(merged: dict[str, Any]) -> None:
    """Drop ``"SIDECAR"`` asset settings when the sidecar app is not installed.

    The generated model is rendered from one cell and serves every cell in the
    group, so it can carry the generating release's ``SPECTACULAR_SETTINGS``
    into a release that lacks what they need. edx-platform ``master`` points
    the Swagger UI and ReDoc assets at ``"SIDECAR"`` and installs
    ``drf_spectacular_sidecar``; ``release/verawood`` installs neither, so its
    Studio Swagger UI would reference static files that are not in the image.

    A ``post_configure`` hook rather than a validator: only ``merged`` holds the
    live, plugin-complete ``INSTALLED_APPS``, and an installed app is what puts
    the sidecar's files in ``staticfiles``. Dropping the keys falls back to
    drf-spectacular's own defaults, its CDN copies of the same assets. The
    setting is replaced rather than edited, since it may be the base module's
    own dict.
    """
    spectacular = merged.get("SPECTACULAR_SETTINGS")
    if not isinstance(spectacular, dict) or "drf_spectacular_sidecar" in (
        merged.get("INSTALLED_APPS") or []
    ):
        return
    merged["SPECTACULAR_SETTINGS"] = {
        key: value
        for key, value in spectacular.items()
        if not (key in _SPECTACULAR_SIDECAR_ASSETS and value == "SIDECAR")
    }


def apply_base_post_configure(merged: dict[str, Any], model: Any) -> None:
    """The ``post_configure`` every entry module needs, whatever else it adds.

    ``drop_unservable_spectacular_assets`` checks the API docs' asset settings
    against the live ``INSTALLED_APPS``, which only ``merged`` holds. An entry
    module with its own structural work calls this rather than listing it.
    """
    drop_unservable_spectacular_assets(merged)


# ---------------------------------------------------------------------------
# What <svc>.envs.production does after loading its YAML
# ---------------------------------------------------------------------------

# Settings production.py merges into common.py's value instead of letting the
# YAML replace it. MKTG_URL_LINK_MAP and OPEN_EDX_FILTERS_CONFIG are on
# verawood's list only; master's common.py binds neither, so restoring only the
# names the base module binds gives each release its own behaviour.
_MERGED_SETTINGS = (
    "TRACKING_BACKENDS",
    "EVENT_TRACKING_BACKENDS",
    "JWT_AUTH",
    "CELERY_QUEUES",
    "REST_FRAMEWORK",
    "EVENT_BUS_PRODUCER_CONFIG",
    "MKTG_URL_LINK_MAP",
    "OPEN_EDX_FILTERS_CONFIG",
)

# YAML keys production.py reads but never makes settings: Django 5.1 removed both
# in favour of STORAGES, which they only seed.
_LEGACY_STORAGE_KEYS = ("DEFAULT_FILE_STORAGE", "STATICFILES_STORAGE")

_DEFAULT_THIRD_PARTY_AUTH_BACKENDS = [
    "social_core.backends.google.GoogleOAuth2",
    "social_core.backends.linkedin.LinkedinOAuth2",
    "social_core.backends.facebook.FacebookOAuth2",
    "social_core.backends.azuread.AzureADOAuth2",
    "common.djangoapps.third_party_auth.appleid.AppleIdAuth",
    "common.djangoapps.third_party_auth.identityserver3.IdentityServer3",
    "common.djangoapps.third_party_auth.saml.SAMLAuthBackend",
    "common.djangoapps.third_party_auth.lti.LTIAuthBackend",
]

_DB_MIGRATION_OVERRIDES = {
    "ENGINE": "DB_MIGRATION_ENGINE",
    "USER": "DB_MIGRATION_USER",
    "PASSWORD": "DB_MIGRATION_PASS",  # pragma: allowlist secret
    "NAME": "DB_MIGRATION_NAME",
    "HOST": "DB_MIGRATION_HOST",
    "PORT": "DB_MIGRATION_PORT",
}

ONE_WEEK_SECONDS = 7 * 24 * 60 * 60

# Task -> the setting naming its queue. Celery workers are started with
# --queues per deployment, so these must match production.py's table for the
# tasks to reach the workers that consume them. Master added the competency
# roll-up task; naming it on a release without it routes nothing.
_LMS_EXPLICIT_QUEUES = {
    "openedx.core.djangoapps.content.course_overviews.tasks.async_course_overview_update": "GRADES_DOWNLOAD_ROUTING_KEY",
    "lms.djangoapps.bulk_email.tasks.send_course_email": "BULK_EMAIL_ROUTING_KEY",
    "openedx.core.djangoapps.heartbeat.tasks.sample_task": "HEARTBEAT_CELERY_ROUTING_KEY",
    "lms.djangoapps.instructor_task.tasks.calculate_grades_csv": "GRADES_DOWNLOAD_ROUTING_KEY",
    "lms.djangoapps.instructor_task.tasks.calculate_problem_grade_report": "GRADES_DOWNLOAD_ROUTING_KEY",
    "lms.djangoapps.instructor_task.tasks.generate_certificates": "GRADES_DOWNLOAD_ROUTING_KEY",
    "lms.djangoapps.verify_student.tasks.send_verification_status_email": "ACE_ROUTING_KEY",
    "lms.djangoapps.verify_student.tasks.send_ace_message": "ACE_ROUTING_KEY",
    "lms.djangoapps.verify_student.tasks.send_request_to_ss_for_user": "SOFTWARE_SECURE_VERIFICATION_ROUTING_KEY",
    "openedx.core.djangoapps.schedules.tasks._recurring_nudge_schedule_send": "ACE_ROUTING_KEY",
    "openedx.core.djangoapps.schedules.tasks._upgrade_reminder_schedule_send": "ACE_ROUTING_KEY",
    "openedx.core.djangoapps.schedules.tasks._course_update_schedule_send": "ACE_ROUTING_KEY",
    "openedx.core.djangoapps.schedules.tasks.v1.tasks.send_grade_to_credentials": "CREDENTIALS_GENERATION_ROUTING_KEY",
    "common.djangoapps.entitlements.tasks.expire_old_entitlements": "ENTITLEMENTS_EXPIRATION_ROUTING_KEY",
    "lms.djangoapps.grades.tasks.recalculate_course_and_subsection_grades_for_user": "POLICY_CHANGE_GRADES_ROUTING_KEY",
    "lms.djangoapps.grades.tasks.recalculate_subsection_grade_v3": "SINGLE_LEARNER_COURSE_REGRADE_ROUTING_KEY",
    "lms.djangoapps.grades.tasks.roll_up_competency_statuses_for_user": "SINGLE_LEARNER_COURSE_REGRADE_ROUTING_KEY",
    "openedx.core.djangoapps.programs.tasks.award_program_certificates": "PROGRAM_CERTIFICATES_ROUTING_KEY",
    "openedx.core.djangoapps.programs.tasks.revoke_program_certificates": "PROGRAM_CERTIFICATES_ROUTING_KEY",
    "openedx.core.djangoapps.programs.tasks.update_certificate_available_date_on_course_update": "PROGRAM_CERTIFICATES_ROUTING_KEY",
    "openedx.core.djangoapps.programs.tasks.award_course_certificate": "PROGRAM_CERTIFICATES_ROUTING_KEY",
    "openassessment.workflow.tasks.update_workflows_for_all_blocked_submissions_task": "ORA_WORKFLOW_UPDATE_ROUTING_KEY",
    "openassessment.workflow.tasks.update_workflows_for_course_task": "ORA_WORKFLOW_UPDATE_ROUTING_KEY",
    "openassessment.workflow.tasks.update_workflows_for_ora_block_task": "ORA_WORKFLOW_UPDATE_ROUTING_KEY",
    "openassessment.workflow.tasks.update_workflow_for_submission_task": "ORA_WORKFLOW_UPDATE_ROUTING_KEY",
}

_CMS_EXPLICIT_QUEUES = {
    "lms.djangoapps.grades.tasks.compute_all_grades_for_course": "POLICY_CHANGE_GRADES_ROUTING_KEY",
    "lms.djangoapps.grades.tasks.recalculate_course_and_subsection_grades_for_user": "SINGLE_LEARNER_COURSE_REGRADE_ROUTING_KEY",
    "cms.djangoapps.contentstore.tasks.update_search_index": "UPDATE_SEARCH_INDEX_JOB_QUEUE",
}

_CMS_ALTERNATE_ENV_TASKS = {
    "completion_aggregator.tasks.update_aggregators": "lms",
    "openedx.core.djangoapps.content.block_structure.tasks.update_course_in_cache": "lms",
    "openedx.core.djangoapps.content.block_structure.tasks.update_course_in_cache_v2": "lms",
}


def apply_production_settings(module_name: str, service: Literal["lms", "cms"]) -> None:
    """Do to *module_name* what ``<service>.envs.production`` does after its YAML load.

    The entry modules overlay the model onto ``<service>.envs.common``, so
    ``production.py`` never runs. Most of what it does is not a default a model
    can carry: it merges YAML dicts into common.py's instead of replacing them,
    flattens ``FEATURES`` into top-level settings, builds ``LOGGING``,
    ``STORAGES`` and the celery routing tables, and runs every plugin's
    PRODUCTION ``plugin_settings()`` hook (Sentry, logging, filter pipelines,
    beat schedules). Skipping it left the settings missing all of those.

    Call it from the entry module, after ``configure_django_settings``, with
    ``__name__``. That is where ``production.py`` runs the same code: the
    module is populated, so the plugin hooks and ``derive_settings`` see every
    setting. It imports edx-platform modules, which is why it is not a model
    validator: those run before the module has any settings.

    The model's source- and validator-set values stand in for production.py's
    ``_YAML_TOKENS``: they are what the operator supplied, and the overlay has
    already applied them the way production.py's ``vars().update`` does.

    Deliberate departures from upstream: ``TIME_ZONE`` follows
    ``CELERY_TIMEZONE`` only when a source set it (``_derive_timezone``);
    ``BROKER_URL`` is built with quoted credentials (``_derive_broker_url``);
    ``SPECTACULAR_SETTINGS`` servers come from ``spectacular_with_servers``;
    ``SEARCH_ENGINE`` keeps a configured engine on every release, as master
    does; ``EDX_PLATFORM_REVISION`` is a model field like any other (an env
    var), not read from a ``REVISION_CFG`` YAML file; a configured
    ``AWS_DEFAULT_ACL`` or ``AWS_BUCKET_ACL`` is kept (``_apply_s3_acls``).

    :param module_name: The entry module's ``__name__``.
    :param service: Which ``production.py`` to reproduce.
    """
    import sys  # noqa: PLC0415
    from importlib import import_module  # noqa: PLC0415

    from edx_django_utils.plugins import add_plugins  # type: ignore[import-not-found]  # noqa: PLC0415
    from openedx.core.djangoapps.plugins.constants import (  # type: ignore[import-not-found]  # noqa: PLC0415
        ProjectType,
        SettingsType,
    )
    from openedx.core.lib.features_setting_proxy import FeaturesProxy  # type: ignore[import-not-found]  # noqa: PLC0415

    settings = vars(sys.modules[module_name])
    base = vars(import_module(f"{service}.envs.common"))
    model = settings["AQUEDUCT_MODEL"]
    # Taken before the merges below replace anything, and sharing each value
    # with its setting, as _YAML_TOKENS does: a plugin that edits a setting
    # through ENV_TOKENS still edits the setting.
    tokens: dict[str, Any] = {key: settings[key] for key in model.model_fields_set}

    for key in _MERGED_SETTINGS:
        if key in tokens and key in base:
            settings[key] = base[key]
    for key in _LEGACY_STORAGE_KEYS:
        settings.pop(key, None)

    # FEATURES[K] is the top-level setting K, as in production.py, and a YAML
    # FEATURES entry wins over a top-level YAML value of the same name.
    settings["FEATURES"] = FeaturesProxy(settings)
    settings.update(tokens.get("FEATURES", {}))

    _production_before_plugins(settings, base, tokens, model, service)
    resolve_derived_settings(module_name)

    # Plugins written against production.py read the YAML through these.
    settings["ENV_TOKENS"] = settings["AUTH_TOKENS"] = tokens
    settings["ENV_FEATURES"] = tokens.get("FEATURES", {})
    settings["ENV_CELERY_QUEUES"] = tokens.get("CELERY_QUEUES")
    settings["ALTERNATE_QUEUE_ENVS"] = tokens.get("ALTERNATE_WORKER_QUEUES", "").split()
    project = ProjectType.LMS if service == "lms" else ProjectType.CMS
    add_plugins(module_name, project, SettingsType.PRODUCTION)

    _production_after_plugins(settings, tokens, service)


def _production_before_plugins(  # noqa: C901, PLR0912, PLR0915
    settings: dict[str, Any],
    base: dict[str, Any],
    tokens: dict[str, Any],
    model: Any,
    service: Literal["lms", "cms"],
) -> None:
    """production.py's post-YAML processing, up to its ``derive_settings`` call."""
    import datetime  # noqa: PLC0415

    from openedx.core.lib.logsettings import get_logger_config  # type: ignore[import-not-found]  # noqa: PLC0415
    from path import Path as path  # type: ignore[import-not-found]  # noqa: N813, PLC0415
    from xmodule.modulestore.modulestore_settings import (  # type: ignore[import-not-found]  # noqa: PLC0415
        convert_module_store_setting_if_needed,
    )

    lms = service == "lms"

    settings["BROKER_POOL_LIMIT"] = 0
    settings["BROKER_CONNECTION_TIMEOUT"] = 1
    settings["CELERYD_PREFETCH_MULTIPLIER"] = 1
    if not lms:
        settings["CELERY_ROUTES"] = "openedx.core.lib.celery.routers.route_task"

    if settings["STATIC_URL_BASE"]:
        url = settings["STATIC_URL_BASE"]
        url = url if url.endswith("/") else f"{url}/"
        settings["STATIC_URL"] = url if lms else f"{url}studio/"
    if settings["STATIC_ROOT_BASE"]:
        root = path(settings["STATIC_ROOT_BASE"])
        settings["STATIC_ROOT"] = root if lms else root / "studio"
    # Master's LMS production.py sets this default before its YAML load (it
    # moved out of lms/envs/common.py, where verawood still binds the same path).
    if lms and "DATA_DIR" not in tokens:
        settings["DATA_DIR"] = "/edx/var/edxapp/data"
    settings["DATA_DIR"] = path(settings["DATA_DIR"])

    if lms:
        settings["SESSION_COOKIE_SAMESITE"] = (
            settings["DCS_SESSION_COOKIE_SAMESITE"]
            if "DCS_SESSION_COOKIE_SAMESITE" in base
            else "None"
        )

    caches = settings["CACHES"]
    caches.setdefault(
        "loc_cache",
        {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
            "LOCATION": "edx_location_mem_cache",
        },
    )
    if "staticfiles" in caches:
        caches["staticfiles"]["KEY_PREFIX"] = settings["EDX_PLATFORM_REVISION"]

    if tokens.get("CELERY_QUEUES"):
        settings["CELERY_QUEUES"] = {queue: {} for queue in tokens["CELERY_QUEUES"]}
    settings["ALTERNATE_QUEUES"] = [
        settings["DEFAULT_PRIORITY_QUEUE"].replace(
            settings["SERVICE_VARIANT"], alternate
        )
        for alternate in tokens.get("ALTERNATE_WORKER_QUEUES", "").split()
    ]
    for queue in settings["ALTERNATE_QUEUES"]:
        settings["CELERY_QUEUES"].setdefault(queue, {})

    _apply_production_aliases(settings, tokens, service)
    if lms:
        settings["LANGUAGE_COOKIE_NAME"] = (
            tokens.get("LANGUAGE_COOKIE") or settings["LANGUAGE_COOKIE_NAME"]
        )
    if "MKTG_URL_LINK_MAP" in base:
        settings["MKTG_URL_LINK_MAP"].update(tokens.get("MKTG_URL_LINK_MAP", {}))
    settings["INSTALLED_APPS"].extend(tokens.get("ADDL_INSTALLED_APPS", []))

    log_level = {"local_loglevel": settings["LOCAL_LOGLEVEL"]} if lms else {}
    settings["LOGGING"] = get_logger_config(
        settings["LOG_DIR"],
        logging_env=settings["LOGGING_ENV"],
        service_variant=settings["SERVICE_VARIANT"],
        **log_level,
    )

    if lms and (
        settings["ENABLE_CORS_HEADERS"] or settings["ENABLE_CROSS_DOMAIN_CSRF_COOKIE"]
    ):
        _apply_cors(settings, tokens)
        settings["CROSS_DOMAIN_CSRF_COOKIE_DOMAIN"] = tokens.get(
            "CROSS_DOMAIN_CSRF_COOKIE_DOMAIN"
        )
    if not lms:
        from django.urls import reverse_lazy  # type: ignore[import-not-found]  # noqa: PLC0415

        settings["LOGIN_REDIRECT_WHITELIST"].extend([reverse_lazy("home")])
        djfs = settings["DJFS"]
        if "url_root" in djfs:
            djfs["url_root"] = djfs["url_root"].format(
                platform_revision=settings["EDX_PLATFORM_REVISION"]
            )

    for key in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"):
        if settings[key] == "":
            settings[key] = None
    _apply_s3_acls(settings, tokens, lms=lms)
    if not lms:
        settings["AWS_QUERYSTRING_EXPIRE"] = ONE_WEEK_SECONDS

    _apply_legacy_storage_keys(settings, tokens)
    if not lms:
        default_backend = settings["STORAGES"]["default"]["BACKEND"]
        settings["COURSE_IMPORT_EXPORT_STORAGE"] = (
            "cms.djangoapps.contentstore.storage.ImportExportS3Storage"
            if settings["COURSE_IMPORT_EXPORT_BUCKET"]
            else default_backend
        )
        settings["USER_TASKS_ARTIFACT_STORAGE"] = settings[
            "COURSE_IMPORT_EXPORT_STORAGE"
        ]
        settings["COURSE_METADATA_EXPORT_STORAGE"] = (
            "cms.djangoapps.export_course_metadata.storage.CourseMetadataExportS3Storage"
            if settings["COURSE_METADATA_EXPORT_BUCKET"]
            else default_backend
        )

    # Migrations run with separate credentials, given as DB_MIGRATION_* env vars.
    for name, database in settings.get("DATABASES", {}).items():
        if name != "read_replica":
            database.update(
                {
                    key: os.environ[env]
                    for key, env in _DB_MIGRATION_OVERRIDES.items()
                    if env in os.environ
                }
            )

    settings["MODULESTORE"] = convert_module_store_setting_if_needed(
        settings["MODULESTORE"]
    )
    settings["BROKER_TRANSPORT_OPTIONS"] = {
        "fanout_patterns": True,
        "fanout_prefix": True,
        **tokens.get("CELERY_BROKER_TRANSPORT_OPTIONS", {}),
    }

    settings["TRACKING_BACKENDS"].update(tokens.get("TRACKING_BACKENDS", {}))
    event_tracking = settings["EVENT_TRACKING_BACKENDS"]
    event_tracking["tracking_logs"]["OPTIONS"]["backends"].update(
        tokens.get("EVENT_TRACKING_BACKENDS", {})
    )
    event_tracking["segmentio"]["OPTIONS"]["processors"][0]["OPTIONS"][
        "whitelist"
    ].extend(settings["EVENT_TRACKING_SEGMENTIO_EMIT_WHITELIST"])

    if lms and "OPEN_EDX_FILTERS_CONFIG" in base:
        _merge_filter_pipelines(settings["OPEN_EDX_FILTERS_CONFIG"], tokens)

    if lms and settings["ENABLE_THIRD_PARTY_AUTH"]:
        settings["AUTHENTICATION_BACKENDS"] = tokens.get(
            "THIRD_PARTY_AUTH_BACKENDS", _DEFAULT_THIRD_PARTY_AUTH_BACKENDS
        ) + list(settings["AUTHENTICATION_BACKENDS"])
        settings["SOCIAL_AUTH_PIPELINE_TIMEOUT"] = tokens.get(
            "SOCIAL_AUTH_PIPELINE_TIMEOUT", 600
        )
        settings["SOCIAL_AUTH_LTI_CONSUMER_SECRETS"] = tokens.get(
            "SOCIAL_AUTH_LTI_CONSUMER_SECRETS", {}
        )
        settings["THIRD_PARTY_AUTH_OLD_CONFIG"] = tokens.get("THIRD_PARTY_AUTH")
        # A missing or truthy period schedules the refresh; only a falsy YAML
        # value turns it off.
        if hours := tokens.get("THIRD_PARTY_AUTH_SAML_FETCH_PERIOD_HOURS", 24):
            settings["CELERYBEAT_SCHEDULE"]["refresh-saml-metadata"] = {
                "task": "common.djangoapps.third_party_auth.tasks.fetch_saml_metadata",
                "schedule": datetime.timedelta(hours=hours),
            }
        settings["THIRD_PARTY_AUTH_CUSTOM_AUTH_FORMS"] = tokens.get(
            "THIRD_PARTY_AUTH_CUSTOM_AUTH_FORMS", {}
        )

    if lms:
        settings["OAUTH_ENFORCE_SECURE"] = True
        settings["OAUTH_ENFORCE_CLIENT_SECURE"] = True
        settings["OAUTH_EXPIRE_DELTA"] = datetime.timedelta(
            days=settings["OAUTH_EXPIRE_CONFIDENTIAL_CLIENT_DAYS"]
        )
        settings["OAUTH_EXPIRE_DELTA_PUBLIC"] = datetime.timedelta(
            days=settings["OAUTH_EXPIRE_PUBLIC_CLIENT_DAYS"]
        )

    search_flags = (
        (
            "ENABLE_COURSEWARE_SEARCH",
            "ENABLE_DASHBOARD_SEARCH",
            "ENABLE_COURSE_DISCOVERY",
            "ENABLE_TEAMS",
        )
        if lms
        else ("ENABLE_COURSEWARE_INDEX", "ENABLE_LIBRARY_INDEX")
    )
    if settings["SEARCH_ENGINE"] is None and any(
        settings[flag] for flag in search_flags
    ):
        settings["SEARCH_ENGINE"] = "search.elastic.ElasticSearchEngine"
    video_block = settings["XBLOCK_SETTINGS"].setdefault("VideoBlock", {})
    video_block["licensing_enabled"] = settings["LICENSING"]
    video_block["YOUTUBE_API_KEY"] = settings["YOUTUBE_API_KEY"]

    if lms:
        _apply_lms_field_overrides(settings)
        settings["PROFILE_IMAGE_DEFAULT_FILENAME"] = "images/profiles/default"
    elif settings["CUSTOM_COURSES_EDX"]:
        settings["INSTALLED_APPS"].append(
            "openedx.core.djangoapps.ccxcon.apps.CCXConnectorConfig"
        )

    settings["JWT_AUTH"].update(tokens.get("JWT_AUTH", {}))
    merge_jwt_signing_keys(settings, model)

    if lms:
        settings["ENTERPRISE_EXCLUDED_REGISTRATION_FIELDS"] = set(
            settings["ENTERPRISE_EXCLUDED_REGISTRATION_FIELDS"]
        )
        settings["MIDDLEWARE"].extend(tokens.get("EXTRA_MIDDLEWARE_CLASSES", []))
    else:
        settings["MIDDLEWARE"].extend(settings["EXTRA_MIDDLEWARE_CLASSES"])


def _apply_production_aliases(
    settings: dict[str, Any], tokens: dict[str, Any], service: Literal["lms", "cms"]
) -> None:
    """Apply supplied production aliases while preserving direct settings."""
    if "LANGUAGES" in tokens:
        settings["LANGUAGE_DICT"] = dict(settings["LANGUAGES"])
    if "SEGMENT_KEY" in tokens:
        settings[f"{service.upper()}_SEGMENT_KEY"] = tokens["SEGMENT_KEY"]
    if "ELASTIC_SEARCH_CONFIG" not in tokens or "ELASTIC_SEARCH_CONFIG_ES7" in tokens:
        settings["ELASTIC_SEARCH_CONFIG"] = tokens.get(
            "ELASTIC_SEARCH_CONFIG_ES7", [{}]
        )


def _apply_cors(settings: dict[str, Any], tokens: dict[str, Any]) -> None:
    settings["CORS_ALLOW_CREDENTIALS"] = True
    settings["CORS_ORIGIN_WHITELIST"] = tokens.get("CORS_ORIGIN_WHITELIST", ())
    settings["CORS_ORIGIN_ALLOW_ALL"] = tokens.get("CORS_ORIGIN_ALLOW_ALL", False)
    settings["CORS_ALLOW_INSECURE"] = tokens.get("CORS_ALLOW_INSECURE", False)


def _apply_s3_acls(
    settings: dict[str, Any], tokens: dict[str, Any], *, lms: bool
) -> None:
    """Default the S3 ACLs the way production.py does, but keep configured ones.

    production.py overwrites both unconditionally (``public-read`` on the LMS,
    ``private`` on the CMS), so an operator can't make LMS uploads private.
    """
    default_acl = tokens.get("AWS_DEFAULT_ACL", "public-read" if lms else "private")
    settings["AWS_DEFAULT_ACL"] = default_acl
    settings["AWS_BUCKET_ACL"] = tokens.get("AWS_BUCKET_ACL", default_acl)


def _apply_legacy_storage_keys(
    settings: dict[str, Any], tokens: dict[str, Any]
) -> None:
    """Seed STORAGES from the pre-Django-5 keys, without overriding YAML STORAGES.

    With neither a legacy key nor a STORAGES backend, AWS credentials select S3.
    """
    yaml_storages = tokens.get("STORAGES", {})
    storages = settings["STORAGES"]
    if not yaml_storages.get("default", {}).get("BACKEND"):
        if "DEFAULT_FILE_STORAGE" in tokens:
            storages["default"]["BACKEND"] = tokens["DEFAULT_FILE_STORAGE"]
        elif settings["AWS_ACCESS_KEY_ID"] and settings["AWS_SECRET_ACCESS_KEY"]:
            storages["default"]["BACKEND"] = "storages.backends.s3boto3.S3Boto3Storage"
    if "STATICFILES_STORAGE" in tokens and not yaml_storages.get("staticfiles", {}).get(
        "BACKEND"
    ):
        storages["staticfiles"]["BACKEND"] = tokens["STATICFILES_STORAGE"]


def _merge_filter_pipelines(filters: dict[str, Any], tokens: dict[str, Any]) -> None:
    """Append YAML filter pipeline steps after common.py's; YAML fail_silently wins."""
    for filter_type, config in tokens.get("OPEN_EDX_FILTERS_CONFIG", {}).items():
        if filter_type not in filters:
            filters[filter_type] = config
            continue
        filters[filter_type]["pipeline"].extend(config.get("pipeline", []))
        if "fail_silently" in config:
            filters[filter_type]["fail_silently"] = config["fail_silently"]


def _apply_lms_field_overrides(settings: dict[str, Any]) -> None:
    """CCX, due-date extensions and self-paced overrides, as LMS production.py adds them."""
    if settings["CUSTOM_COURSES_EDX"]:
        settings["INSTALLED_APPS"] += [
            "lms.djangoapps.ccx",
            "openedx.core.djangoapps.ccxcon.apps.CCXConnectorConfig",
        ]
        settings["MODULESTORE_FIELD_OVERRIDE_PROVIDERS"] += (
            "lms.djangoapps.ccx.overrides.CustomCoursesForEdxOverrideProvider",
        )
    providers = tuple(settings["FIELD_OVERRIDE_PROVIDERS"])
    if settings["INDIVIDUAL_DUE_DATES"]:
        providers += (
            "lms.djangoapps.courseware.student_field_overrides.IndividualStudentOverrideProvider",
        )
    settings["FIELD_OVERRIDE_PROVIDERS"] = providers + (
        "openedx.features.personalized_learner_schedules.show_answer.show_answer_field_override.ShowAnswerFieldOverride",
    )
    settings["XBLOCK_FIELD_DATA_WRAPPERS"] += (
        "lms.djangoapps.courseware.field_overrides:OverrideModulestoreFieldData.wrap",
    )
    settings["MODULESTORE_FIELD_OVERRIDE_PROVIDERS"] += (
        "lms.djangoapps.courseware.self_paced_overrides.SelfPacedDateOverrideProvider",
    )
    if settings["ENABLE_LTI_PROVIDER"]:
        provider_app = "lms.djangoapps.lti_provider.apps.LtiProviderConfig"
        provider_backend = "lms.djangoapps.lti_provider.users.LtiBackend"
        if provider_app not in settings["INSTALLED_APPS"]:
            settings["INSTALLED_APPS"].append(provider_app)
        if provider_backend not in settings["AUTHENTICATION_BACKENDS"]:
            settings["AUTHENTICATION_BACKENDS"].append(provider_backend)


def _production_after_plugins(
    settings: dict[str, Any], tokens: dict[str, Any], service: Literal["lms", "cms"]
) -> None:
    """production.py's processing after ``add_plugins``, which plugins cannot see."""
    from openedx_events.event_bus import merge_producer_configs  # type: ignore[import-not-found]  # noqa: PLC0415

    lms = service == "lms"
    if not lms and settings["ENABLE_CORS_HEADERS"]:
        _apply_cors(settings, tokens)

    settings["ALTERNATE_ENV_TASKS"] = {} if lms else dict(_CMS_ALTERNATE_ENV_TASKS)
    table = _LMS_EXPLICIT_QUEUES if lms else _CMS_EXPLICIT_QUEUES
    settings["EXPLICIT_QUEUES"] = {
        task: {"queue": settings[queue_setting]}
        for task, queue_setting in table.items()
    }

    settings["XBLOCK_MIXINS"] += tuple(settings["XBLOCK_EXTRA_MIXINS"])
    if not lms:
        settings["LANGUAGE_COOKIE_NAME"] = (
            tokens.get("LANGUAGE_COOKIE") or settings["LANGUAGE_COOKIE_NAME"]
        )
    settings["REST_FRAMEWORK"].update(tokens.get("REST_FRAMEWORK", {}))
    if lms:
        settings["CELERY_IMPORTS"].extend(tokens.get("CELERY_EXTRA_IMPORTS", []))

    settings["COURSE_LIVE_GLOBAL_CREDENTIALS"]["BIG_BLUE_BUTTON"] = {
        "KEY": tokens.get("BIG_BLUE_BUTTON_GLOBAL_KEY"),
        "SECRET": tokens.get("BIG_BLUE_BUTTON_GLOBAL_SECRET"),
        "URL": tokens.get("BIG_BLUE_BUTTON_GLOBAL_URL"),
    }
    if not lms:
        scheme = "https" if settings["HTTPS"] == "on" else "http"
        settings["INACTIVE_USER_URL"] = f"{scheme}://{settings['CMS_BASE']}"

    settings["EVENT_BUS_PRODUCER_CONFIG"] = merge_producer_configs(
        settings["EVENT_BUS_PRODUCER_CONFIG"],
        tokens.get("EVENT_BUS_PRODUCER_CONFIG", {}),
    )


# ---------------------------------------------------------------------------
# Shared base settings model
# ---------------------------------------------------------------------------


class ProductionSettingsMixin(BaseSettings):
    """K8s deployment adapter mixed into LMS/CMS production settings classes.

    Provides three things that the generated ``AqueductSettings`` model does not:

    1. **Settings loading** — ``settings_customise_sources`` wires the two-tier
       env-var-then-YAML source pipeline used in Kubernetes deployments.

    2. **Type corrections** — re-declares fields whose generated types are too
       narrow (e.g. ``CELERY_BROKER_USE_SSL`` is ``bool`` in the generated model
       but carries a dict of SSL options in production).  Because this mixin
       appears before ``AqueductSettings`` in every subclass's MRO, its
       declarations win without touching the generated file.

    3. **Derived-setting validators** — ``@model_validator`` methods that
       build nested settings from flat env scalars (``DATABASES``,
       ``MODULESTORE``, ``CACHES``, ``BROKER_URL``). What ``production.py``
       does after its YAML load is ``apply_production_settings``, which runs
       once the settings module is populated.

    Usage::

        class LMSProductionSettings(ProductionSettingsMixin, AqueductSettings):
            ...

    Do *not* instantiate this class directly as ``DJANGO_SETTINGS_MODULE``.
    """

    model_config = SettingsConfigDict(
        env_prefix="",
        extra="allow",
        arbitrary_types_allowed=True,
    )

    # ------------------------------------------------------------------
    # Type corrections
    # The generated AqueductSettings types these too narrowly; declaring
    # them here takes precedence in the MRO.
    # ------------------------------------------------------------------

    # In production CELERY_BROKER_USE_SSL carries SSL *options* as a dict,
    # e.g. {"ssl_cert_reqs": "optional"}, rather than a plain bool.
    CELERY_BROKER_USE_SSL: bool | dict[str, Any] = Field(default=False)  # type: ignore[assignment]
    BROKER_USE_SSL: bool | dict[str, Any] | None = Field(default=None)  # type: ignore[assignment]

    # NOTE on structural settings (INSTALLED_APPS, MIDDLEWARE,
    # AUTHENTICATION_BACKENDS, TEMPLATES, DATABASE_ROUTERS): these are augmented
    # at runtime by openedx's add_plugins() and are NOT redeclared here.  The
    # generated AqueductSettings carries only the plugin-incomplete static
    # literal, but because the model never overrides it (no source or validator
    # sets it), django-aqueduct's base overlay defers it to the live,
    # plugin-complete common.py value — see the "Overlay & the openedx plugin
    # framework" section in the module docstring above.

    # ------------------------------------------------------------------
    # YAML alias fields — YAML keys that differ from the Django setting name.
    # These are complex types (lists/dicts) so they arrive via YAML files,
    # not env vars.
    # ------------------------------------------------------------------

    # "LANGUAGE_COOKIE" is the edx-platform YAML convention;
    # Django's setting is LANGUAGE_COOKIE_NAME.
    LANGUAGE_COOKIE: str | None = Field(default=None)

    # STATIC_ROOT / STATIC_URL derived from these base variants when set.
    STATIC_ROOT_BASE: str | None = Field(default=None)
    STATIC_URL_BASE: str | None = Field(default=None)

    # 60-interpolated-config sets ELASTIC_SEARCH_CONFIG_ES7; production.py
    # always used the ES7 key as the authoritative source.
    ELASTIC_SEARCH_CONFIG_ES7: list[dict[str, Any]] | None = Field(default=None)

    # ------------------------------------------------------------------
    # Env-var fields — scalars injected from flat ConfigMaps.
    # Declared here so validators can reference them by name.
    # ------------------------------------------------------------------

    LOG_DIR: str = Field(default="/openedx/data/var/log/edx")
    LOGGING_ENV: str = Field(default="sandbox")
    LOCAL_LOGLEVEL: str = Field(default="INFO")

    AWS_DEFAULT_ACL: str | None = Field(default=None)
    AWS_BUCKET_ACL: str | None = Field(default=None)

    # MongoDB connection scalars — consumed by _derive_doc_store_config to build
    # DOC_STORE_CONFIG (a nested dict that can't arrive cleanly as a single env var).
    MONGODB_HOST: str = Field(default="")
    MONGODB_PORT: int = Field(default=27017)
    MONGODB_USER: str = Field(default="")
    MONGO_PASSWORD: str = Field(default="")  # key name used in openedx-secrets Secret
    MONGODB_DB: str = Field(default="edxapp")
    MONGODB_REPLICASET: str = Field(default="")
    MONGODB_AUTH_SOURCE: str = Field(default="")

    # MySQL connection scalars — consumed by _derive_databases to point the
    # nested DATABASES dict at the configured server. Host/port/user/db come from
    # the platform ConfigMap; DB_PASSWORD comes from the openedx-secrets Secret.
    MYSQL_HOST: str = Field(default="")
    MYSQL_PORT: int = Field(default=3306)
    MYSQL_USER: str = Field(default="")
    MYSQL_DB_NAME: str = Field(default="edxapp")
    DB_PASSWORD: str = Field(default="")

    # Celery broker scalars — consumed by _derive_broker_url and _derive_caches.
    CELERY_BROKER_TRANSPORT: str = Field(default="")
    CELERY_BROKER_HOSTNAME: str = Field(default="")
    CELERY_BROKER_USER: str = Field(default="")
    CELERY_BROKER_PASSWORD: str = Field(default="")
    CELERY_BROKER_VHOST: str = Field(default="")

    # Redis/Valkey DB for Django's caches on the Celery broker's host — consumed
    # by _derive_caches. Unset, CACHES comes from YAML or falls through to
    # common.py's memcached on localhost:11211.
    CACHE_REDIS_DB: int | None = Field(default=None)

    # Typesense connection for openedx-forum's TypesenseBackend and edx-search's
    # TypesenseEngine, which read these three directly off settings. Neither
    # openedx/envs/common.py nor either plugin's plugin_settings() assigns
    # them, so codegen never declares them and a ConfigMap could not set them
    # otherwise. Both readers are reached only when FORUM_SEARCH_BACKEND or
    # SEARCH_ENGINE names the Typesense class, so None here reads the same as
    # the setting being absent.
    TYPESENSE_URLS: list[str] | None = Field(default=None)
    TYPESENSE_API_KEY: str | None = Field(default=None)
    TYPESENSE_COLLECTION_PREFIX: str | None = Field(default=None)

    # JWT signing keys — merged into JWT_AUTH by merge_jwt_signing_keys. JWT_AUTH
    # is a common.py dict the model never declares, so only a post_configure
    # hook can see it to merge into; a validator here would replace it whole.
    JWT_PRIVATE_SIGNING_JWK: str = Field(default="")
    JWT_PUBLIC_SIGNING_JWK_SET: str = Field(default="")

    # Service URL scalars — consumed by _derive_service_root_urls to populate
    # LMS_ROOT_URL / CMS_ROOT_URL when the generated model leaves them as None.
    # openassessment's LoadStatic crashes at import time if LMS_ROOT_URL is None.
    LMS_BASE_URL: str = Field(default="")
    CMS_BASE_URL: str = Field(default="")

    # openedx/envs/common.py assigns these only under `if ENABLE_CORS_HEADERS:`
    # (false there), so Django's base lacks them and the model default is what
    # lands. They override the generated fields (the mixin is first in the
    # MRO), which codegen types as `Any` placeholders that keep an env value as
    # one string: a JSON array stays unparsed, and "false" is truthy.
    CORS_ALLOW_INSECURE: bool = Field(default=False)
    CORS_ORIGIN_ALLOW_ALL: bool = Field(default=False)
    CORS_ORIGIN_WHITELIST: list[Any] = Field(default_factory=list)

    # openedx/envs/common.py documents `None` as "parental consent is never
    # required" but assigns 13, and codegen types the field from that literal,
    # so the generated `int` rejects a YAML `null` at startup.
    PARENTAL_CONSENT_AGE_LIMIT: int | None = Field(default=13)

    # openedx/envs/common.py reads this from the environment as a
    # colon-separated list of paths, its documented way to set it. Codegen
    # renders it as `Any`, which would keep that env value as one string;
    # _split_theme_dirs parses it the way common.py does.
    COMPREHENSIVE_THEME_DIRS: Annotated[list[str], NoDecode] = Field(
        default_factory=list
    )

    # Master dropped this flag (openedx-platform 3ae28f70ba5): the codejail
    # service is the only interface, chosen by CODE_JAIL_REST_SERVICE_HOST.
    # Older releases still read it, and a settings tree pinned to master's
    # models also serves those cells, so without this an env-delivered value is
    # dropped there and capa problems fall back to in-process codejail. While
    # unset it defers to common.py; on master it adds an unread False.
    ENABLE_CODEJAIL_REST_SERVICE: bool = Field(default=False)
    # Codegen renders master's None default as `Any`.
    CODE_JAIL_REST_SERVICE_HOST: str | None = Field(default=None)

    # Master dropped this flag and serves /api/mfe_config/v1/ and
    # /api/frontend_site_config/v1/ unconditionally. Verawood still gates both
    # on it (default False), and a settings tree pinned to master's models also
    # serves verawood cells, so without this an env-delivered value is dropped
    # there and Site Projects get no runtime config. Unread on master.
    ENABLE_MFE_CONFIG_API: bool = Field(default=False)

    # ------------------------------------------------------------------
    # Source customisation
    # ------------------------------------------------------------------

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls,
        init_settings,
        env_settings,
        dotenv_settings,
        file_secret_settings,
    ):
        """Two-tier loading: env vars for flat scalars, YAML for complex types.

        Priority (first wins):

        1. Environment variables — K8s injects flat scalars from ConfigMap and
           Secret ``envFrom`` refs directly into the process environment.
        2. YAML files (sorted) — complex settings (lists, nested dicts) that
           cannot be represented cleanly as individual env vars.  Files are
           deep-merged so ``FEATURES`` from a service-specific ConfigMap is
           merged into, not replaced by, the base ``FEATURES`` dict.
           Omitted entirely when no YAML files are found so that an absent
           ``OL_SETTINGS_DIR`` does not cause a runtime validation error.
        """
        sources: list = [env_settings]
        yaml_files = _sorted_yaml_files(_SETTINGS_DIR)
        if yaml_files:
            sources.append(
                YamlConfigSettingsSource(
                    settings_cls,
                    yaml_file=yaml_files,
                    deep_merge=True,
                )
            )
        return tuple(sources)

    # ------------------------------------------------------------------
    # Shared derived-setting validators
    # ------------------------------------------------------------------

    @field_validator("COMPREHENSIVE_THEME_DIRS", mode="before")
    @classmethod
    def _split_theme_dirs(cls, value: object) -> object:
        if isinstance(value, str):
            return value.split(":")
        return value

    def _broker_server_url(self, scheme: str | None = None) -> str:
        """The broker's server URL (scheme, credentials, host), with no DB or vhost.

        Shared by BROKER_URL and CACHES so the caches reach the broker's server
        with the same scheme (e.g. ``rediss`` for TLS) and credentials.
        ``scheme`` overrides CELERY_BROKER_TRANSPORT, which _derive_caches uses
        to turn a TLS broker's ``redis`` into ``rediss``.
        """
        user = quote(self.CELERY_BROKER_USER, safe="")
        password = quote(self.CELERY_BROKER_PASSWORD, safe="")
        return (
            f"{scheme or self.CELERY_BROKER_TRANSPORT}://{user}:{password}"
            f"@{self.CELERY_BROKER_HOSTNAME}"
        )

    @model_validator(mode="after")
    def _derive_broker_url(self) -> ProductionSettingsMixin:
        """Build BROKER_URL from CELERY_BROKER_* components.

        CELERY_BROKER_HOSTNAME and CELERY_BROKER_PASSWORD arrive as flat env
        vars (hostname from a ConfigMap, password from a Secret).
        """
        transport = self.CELERY_BROKER_TRANSPORT
        if transport and not getattr(self, "BROKER_URL", None):
            self.BROKER_URL = (  # type: ignore[attr-defined]
                f"{self._broker_server_url()}/{self.CELERY_BROKER_VHOST}"
            )
        if isinstance(self.CELERY_BROKER_USE_SSL, dict):
            self.BROKER_USE_SSL = self.CELERY_BROKER_USE_SSL
        return self

    @model_validator(mode="after")
    def _derive_mongo_settings(self) -> ProductionSettingsMixin:
        """Build DOC_STORE_CONFIG, CONTENTSTORE, and MODULESTORE from MONGODB_* env vars.

        edx-platform's modulestore stack uses nested dicts that can't arrive
        cleanly as single env vars. The scalars come from the platform ConfigMap
        (host, port, user, db, replicaSet, authsource) and openedx-secrets
        (MONGO_PASSWORD). Structure mirrors the production secrets_builder.
        """
        if not self.MONGODB_HOST:
            return self

        mongo: dict = {
            "host": self.MONGODB_HOST,
            "port": self.MONGODB_PORT,
            "db": self.MONGODB_DB,
        }
        if self.MONGODB_USER:
            mongo["user"] = self.MONGODB_USER
        if self.MONGO_PASSWORD:
            mongo["password"] = self.MONGO_PASSWORD
        if self.MONGODB_AUTH_SOURCE:
            mongo["authsource"] = self.MONGODB_AUTH_SOURCE
        if self.MONGODB_REPLICASET:
            mongo["replicaSet"] = self.MONGODB_REPLICASET

        import copy  # noqa: PLC0415

        doc_store: dict = {
            "collection": "modulestore",
            "connectTimeoutMS": 2000,
            "socketTimeoutMS": 3000,
            **copy.deepcopy(mongo),
        }

        self.DOC_STORE_CONFIG = copy.deepcopy(doc_store)  # type: ignore[attr-defined]

        self.CONTENTSTORE = {  # type: ignore[attr-defined]
            "ENGINE": "xmodule.contentstore.mongo.MongoContentStore",
            "ADDITIONAL_OPTIONS": {},
            "DOC_STORE_CONFIG": copy.deepcopy(doc_store),
            "OPTIONS": copy.deepcopy(mongo),
        }

        self.MODULESTORE = {  # type: ignore[attr-defined]
            "default": {
                "ENGINE": "xmodule.modulestore.mixed.MixedModuleStore",
                "OPTIONS": {
                    "mappings": {},
                    "stores": [
                        {
                            "NAME": "split",
                            "ENGINE": "xmodule.modulestore.split_mongo.split_draft.DraftVersioningModuleStore",
                            "DOC_STORE_CONFIG": copy.deepcopy(doc_store),
                            "OPTIONS": {
                                "default_class": "xmodule.hidden_block.HiddenBlock",
                                "fs_root": "/openedx/data/var/edxapp/data",
                                "render_template": "common.djangoapps.edxmako.shortcuts.render_to_string",
                            },
                        },
                        {
                            "NAME": "draft",
                            "ENGINE": "xmodule.modulestore.mongo.DraftMongoModuleStore",
                            "DOC_STORE_CONFIG": copy.deepcopy(doc_store),
                            "OPTIONS": {
                                "default_class": "xmodule.hidden_block.HiddenBlock",
                                "fs_root": "/openedx/data/var/edxapp/data",
                                "render_template": "common.djangoapps.edxmako.shortcuts.render_to_string",
                            },
                        },
                    ],
                },
            }
        }
        return self

    @model_validator(mode="after")
    def _derive_databases(self) -> ProductionSettingsMixin:
        """Build DATABASES from the configured MySQL server.

        edx-platform's DATABASES is a nested dict (default / read_replica /
        student_module_history) that can't arrive cleanly as a single env var,
        and -- unlike DOC_STORE_CONFIG/MODULESTORE below -- there is no base
        settings value to overlay onto here: neither the generated model nor
        edx-platform's own lms.envs.common/cms.envs.common declares a usable
        DATABASES default (django.db.backends.dummy otherwise triggers
        "settings.DATABASES is improperly configured. Please supply the
        ENGINE value" the first time anything touches the DB, e.g.
        `manage.py migrate`). Build the full structure here, the same way
        _derive_doc_store_config builds CONTENTSTORE/MODULESTORE.

        The connection scalars come from the platform ConfigMap (host, port,
        user, db name) and the openedx-secrets Secret (DB_PASSWORD). The
        student_module_history alias keeps its own NAME (edxapp_csmh);
        default and read_replica use MYSQL_DB_NAME.
        """
        if not self.MYSQL_HOST:
            return self

        def _database(name: str) -> dict:
            db: dict = {
                "ATOMIC_REQUESTS": True,
                "CONN_MAX_AGE": 0,
                "ENGINE": "django.db.backends.mysql",
                "HOST": self.MYSQL_HOST,
                "NAME": name,
                "OPTIONS": {},
                "PORT": str(self.MYSQL_PORT),
            }
            if self.MYSQL_USER:
                db["USER"] = self.MYSQL_USER
            if self.DB_PASSWORD:
                db["PASSWORD"] = self.DB_PASSWORD
            return db

        self.DATABASES = {  # type: ignore[attr-defined]
            "default": _database(self.MYSQL_DB_NAME),
            "read_replica": _database(self.MYSQL_DB_NAME),
            "student_module_history": _database("edxapp_csmh"),
        }
        return self

    @model_validator(mode="after")
    def _derive_caches(self) -> ProductionSettingsMixin:
        """Build CACHES on the Celery broker's Redis/Valkey host, in CACHE_REDIS_DB.

        Without a CACHES source, every alias falls through to common.py's
        memcached on localhost:11211, which no container runs. Cache writes
        then fail silently, and the cache-backed session engine cannot create
        a session, so no one can log in to the LMS or Studio.

        The host comes from CELERY_BROKER_HOSTNAME rather than a key of its
        own, so a caller that repoints the broker (ol-infrastructure's
        local-dev points it at a shared Valkey) moves the caches with it
        instead of leaving them on a host that caller does not run. Django's
        RedisCache raises on an unreachable server where the memcached default
        failed silently, so the two must not drift apart.

        Only runs when CACHE_REDIS_DB is set, and then replaces any CACHES from
        YAML. The aliases and key prefixes match the ones ol-infrastructure
        writes for deployed environments. The backend is Django's own
        RedisCache, which needs only redis-py (already present for the Celery
        broker), not django-redis.
        """
        if self.CACHE_REDIS_DB is None:
            return self
        if not (self.CELERY_BROKER_TRANSPORT and self.CELERY_BROKER_HOSTNAME):
            msg = (
                "CACHE_REDIS_DB is set but CELERY_BROKER_TRANSPORT or "
                "CELERY_BROKER_HOSTNAME is not"
            )
            raise ValueError(msg)
        scheme = self.CELERY_BROKER_TRANSPORT
        options: dict[str, Any] = {}
        if self.CELERY_BROKER_USE_SSL:
            # Celery signals TLS out of band: the transport stays "redis" and
            # BROKER_USE_SSL carries the options. redis-py has no such channel,
            # so a cache URL built from the transport alone would talk plaintext
            # to a TLS-only server. "rediss" selects redis-py's SSLConnection,
            # and the options dict (ssl_cert_reqs, ssl_ca_certs, ...) reaches it
            # through cache OPTIONS, which RedisCacheClient forwards to
            # ConnectionPool.from_url.
            if scheme == "redis":
                scheme = "rediss"
            if isinstance(self.CELERY_BROKER_USE_SSL, dict):
                options = dict(self.CELERY_BROKER_USE_SSL)
        location = f"{self._broker_server_url(scheme)}/{self.CACHE_REDIS_DB}"

        def _cache(prefix: str, timeout: int | None = None) -> dict:
            cache: dict = {
                "BACKEND": "django.core.cache.backends.redis.RedisCache",
                "LOCATION": location,
                "KEY_FUNCTION": "common.djangoapps.util.memcache.safe_key",
                "KEY_PREFIX": prefix,
            }
            if options:
                cache["OPTIONS"] = dict(options)
            if timeout is not None:
                cache["TIMEOUT"] = timeout
            return cache

        self.CACHES = {  # type: ignore[attr-defined]
            "celery": _cache("celery", 7200),
            "configuration": _cache("configuration"),
            "course_structure_cache": _cache("course_structure", 7200),
            "default": _cache("default"),
            "general": _cache("general"),
            "mongo_metadata_inheritance": _cache("mongo_metadata_inheritance", 300),
            "staticfiles": _cache("staticfiles"),
        }
        return self

    @model_validator(mode="after")
    def _derive_service_root_urls(self) -> ProductionSettingsMixin:
        """Populate LMS_ROOT_URL / CMS_ROOT_URL from the *_BASE_URL scalars.

        The generated models leave these as Any = None because the generator
        couldn't serialise their values.  openassessment's LoadStatic reads
        settings.LMS_ROOT_URL at import time and crashes with AttributeError
        if it's None, and Django's own common_initialization.E001 system check
        fails the build's boot-check gate (``_verify_boot`` in platform.py,
        which runs ``manage.py check`` with no ConfigMap env vars at all) on a
        None LMS_ROOT_URL. Derive from the LMS_BASE_URL / CMS_BASE_URL env vars
        the platform ConfigMap supplies at runtime; fall back to the devstack-
        standard localhost URLs when neither is set, so an env without a real
        ConfigMap (the boot-check gate, a bare local `manage.py check`) still
        gets a valid, non-None URL.
        """
        if getattr(self, "LMS_ROOT_URL", None) is None:
            self.LMS_ROOT_URL = self.LMS_BASE_URL or "http://localhost:18000"  # type: ignore[attr-defined]
        if getattr(self, "CMS_ROOT_URL", None) is None:
            self.CMS_ROOT_URL = self.CMS_BASE_URL or "http://localhost:18010"  # type: ignore[attr-defined]
        return self

    @model_validator(mode="after")
    def _fix_media_root(self) -> ProductionSettingsMixin:
        """Redirect the legacy /edx/ MEDIA_ROOT to a path that exists in the container.

        edx-platform common settings default MEDIA_ROOT to /edx/var/edxapp/media/,
        a path that does not exist (and cannot be created) in the lehrer container.
        Redirect it to /openedx/data/media/ unless an explicit override was supplied
        (e.g. via MEDIA_ROOT env var pointing to S3 or a PVC mount path).

        A field-level declaration in this mixin would not work: because
        AqueductSettings is a *subclass* of ProductionSettingsMixin (not a sibling),
        AqueductSettings.MEDIA_ROOT wins in the MRO. A model_validator runs after
        instantiation regardless of class hierarchy, so it reliably overrides the
        generated default without touching the generated file.
        """
        media_root = getattr(self, "MEDIA_ROOT", None)
        if media_root is None or str(media_root).startswith("/edx/"):
            self.MEDIA_ROOT = "/openedx/data/media/"  # type: ignore[attr-defined]
        return self

    @model_validator(mode="after")
    def _derive_timezone(self) -> ProductionSettingsMixin:
        """Align Django TIME_ZONE with a supplied CELERY_TIMEZONE.

        Only a CELERY_TIMEZONE some source set counts. The generated model
        gives it a default of "UTC", and copying that would override an
        operator's TIME_ZONE with a value nobody chose. Upstream's
        production.py assigns ``TIME_ZONE = CELERY_TIMEZONE`` unconditionally,
        so there a YAML TIME_ZONE alone is ignored; here it is honoured.
        """
        if "CELERY_TIMEZONE" in self.model_fields_set:
            self.TIME_ZONE = self.CELERY_TIMEZONE  # type: ignore[attr-defined]
        return self

    @model_validator(mode="after")
    def _convert_path_strings_to_path_objects(self) -> ProductionSettingsMixin:
        """Convert path-related settings to PathString objects.

        PathString is a str subclass that supports both the '/' operator
        (like Path) and string methods (like isdir()). This bridges
        edx-platform code that expects Path-like behavior.

        edx-platform code (e.g., xmodule/modulestore/api.py:get_python_locale_root)
        uses the '/' operator on these settings, while other code calls .isdir()
        as a string method. PathString supports both.
        """
        path_settings = [
            "REPO_ROOT",
            "COMMON_ROOT",
            "ENV_ROOT",
            "OPENEDX_ROOT",
            "XMODULE_ROOT",
            "COURSES_ROOT",
        ]
        for setting_name in path_settings:
            value = getattr(self, setting_name, None)
            if isinstance(value, str) and not isinstance(value, PathString):
                setattr(self, setting_name, PathString(value))  # type: ignore[attr-defined]
        return self


def _module_source_binds(dotted_path: str) -> bool:
    """Whether the module in *dotted_path* binds its last name at module level.

    Read from the module's source rather than by importing it: this runs while
    Django settings are still being built, and edx-platform's spectacular
    modules import Django REST Framework, which reads settings on import.

    :param dotted_path: An import string, e.g. ``cms.lib.spectacular.cms_api_filter``.
    :returns: ``False`` when the module is missing or does not bind the name.
    :rtype: bool
    """
    module_name, _, name = dotted_path.rpartition(".")
    # One segment at a time through PathFinder: importlib.util.find_spec would
    # import each parent package to learn where to look for the next one.
    search_path: Sequence[str] | None = None
    spec = None
    for segment in module_name.split("."):
        if spec is not None and search_path is None:
            return False
        spec = PathFinder.find_spec(segment, search_path)
        if spec is None:
            return False
        search_path = spec.submodule_search_locations
    if spec is None or not isinstance(spec.loader, SourceFileLoader):
        return False
    bound: set[str] = set()
    for node in ast.parse(Path(spec.loader.path).read_text()).body:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            bound.add(node.name)
        elif isinstance(node, ast.Import | ast.ImportFrom):
            bound.update(alias.asname or alias.name for alias in node.names)
        elif isinstance(node, ast.Assign):
            bound.update(
                target.id for target in node.targets if isinstance(target, ast.Name)
            )
    return name in bound


def spectacular_without_undefined_hooks(spectacular: dict[str, Any]) -> dict[str, Any]:
    """Return *spectacular* without the hooks this edx-platform does not define.

    The generated model is rendered from one cell (the manifest's
    ``settings_model_release`` / ``settings_model_deployment``) and serves every
    cell in the group. Where a release's ``common.py`` has no
    ``SPECTACULAR_SETTINGS`` of its own, the model's default is the live
    setting, so a hook that release's ``<svc>/lib/spectacular.py`` lacks would
    be imported when the schema is requested and fail the request.

    This covers the plugin case as well as the release case, and it is the only
    thing that does. Codegen reads the ``plugin_settings()`` of the plugins the
    *generating* cell installs, so the model can name a hook contributed by a
    plugin a sibling cell does not have; resolving against the running
    container's ``sys.path`` is what keeps that cell's schema endpoint working.

    :param spectacular: The service's ``SPECTACULAR_SETTINGS``.
    :returns: A copy of *spectacular* with each hook list filtered.
    :rtype: dict[str, Any]
    """
    return {
        **spectacular,
        **{
            key: [hook for hook in spectacular[key] if _module_source_binds(hook)]
            for key in ("PREPROCESSING_HOOKS", "POSTPROCESSING_HOOKS")
            if key in spectacular
        },
    }


def spectacular_with_servers(
    spectacular: dict[str, Any], root_url: str, prefix_description: str
) -> dict[str, Any]:
    """Return *spectacular* with the ``SERVERS`` its published paths resolve on.

    edx-platform's ``SPECTACULAR_SETTINGS`` may trim a shared prefix
    (``SCHEMA_PATH_PREFIX``, removed when the ``SCHEMA_PATH_PREFIX_TRIM`` flag
    is truthy) from the published paths and rely on ``SERVERS`` to put it
    back. Upstream sets ``SERVERS`` in ``<svc>.envs.production``; lehrer
    overlays ``<svc>.envs.common`` directly, so without this Swagger's "Try it
    out" requests a trimmed path and gets a 404. The root server is for
    documented paths outside the prefix, which are published untrimmed, and
    is the only one listed when nothing is trimmed.

    The generated models carry master's ``common.py`` shape: no trim flag, and
    a ``SCHEMA_PATH_PREFIX`` that only shapes tags and operationIds, which
    drf-spectacular reads as a regex (``/api/(contentstore|authoring)`` for
    the CMS, ``/api/enrollment`` for the LMS). Those paths are published whole
    and resolve on the root server. The trimmed shape arrives only in a value
    an operator supplies without ``SERVERS`` (verawood's
    ``cms.envs.production`` setting trims ``/api/contentstore`` but lists its
    own servers). The prefixed server takes the prefix as a literal path, as
    every release that trims has set it.

    Callers must assign the result rather than edit the setting in place:
    django-aqueduct keeps a field the base also carries only when it is in
    ``model_fields_set``, which an in-place edit of the default does not touch.

    The copy also leaves out hooks the running release does not define (see
    ``spectacular_without_undefined_hooks``), so every caller that derives the
    setting gets both.

    :param spectacular: The service's ``SPECTACULAR_SETTINGS``.
    :param root_url: The service's public root URL.
    :param prefix_description: Label for the server under the trimmed prefix.
    :returns: A copy of *spectacular* with ``SERVERS`` set.
    :rtype: dict[str, Any]
    """
    root_url = root_url.rstrip("/")
    servers = [{"url": root_url, "description": "Local"}]
    prefix = spectacular.get("SCHEMA_PATH_PREFIX")
    if (
        spectacular.get("SCHEMA_PATH_PREFIX_TRIM")
        and isinstance(prefix, str)
        and prefix
    ):
        servers.insert(0, {"url": root_url + prefix, "description": prefix_description})
    return {**spectacular_without_undefined_hooks(spectacular), "SERVERS": servers}


class StudioSettingsMixin(ProductionSettingsMixin):
    """CMS-only additions to ``ProductionSettingsMixin``.

    Studio logs users in through the LMS's OAuth2 provider (auth_backends'
    ``EdXOAuth2``). ``common.py`` never defines its settings (upstream names
    them only in ``devstack.py``; ``production.py`` takes them from its YAML),
    so codegen never declared them and an env var of the same name would be
    dropped: the env source only reads declared fields. YAML sources carry
    undeclared keys through ``extra="allow"``, which is how a Kubernetes
    deployment sets them; declaring them here lets a flat ConfigMap/Secret do
    it too.

    A field ``common.py`` does define defers to it while unset
    (``SESSION_COOKIE_NAME`` stays ``"sessionid"``). One it does not is added
    to Django's settings at its default, so each default here must read the
    same as the setting being absent: ``None`` for the OAuth2 keys (what
    auth_backends' lookup returns for a missing one), and ``True`` for
    ``SOCIAL_AUTH_REDIRECT_IS_HTTPS`` (auth_backends' own default).
    """

    SOCIAL_AUTH_EDX_OAUTH2_KEY: str | None = Field(default=None)
    SOCIAL_AUTH_EDX_OAUTH2_SECRET: str | None = Field(default=None)
    # Server-to-server: the token exchange runs from the CMS pod, so this is an
    # address the pod can reach, not necessarily the browser.
    SOCIAL_AUTH_EDX_OAUTH2_URL_ROOT: str | None = Field(default=None)
    # Where the browser is sent to authorize.
    SOCIAL_AUTH_EDX_OAUTH2_PUBLIC_URL_ROOT: str | None = Field(default=None)
    # auth_backends' strategy defaults this to True, which rewrites the
    # callback to https:// and breaks the redirect_uri match on plain http.
    # The default matches it, since an explicit None would switch the rewrite
    # off rather than fall back to it.
    SOCIAL_AUTH_REDIRECT_IS_HTTPS: bool = Field(default=True)
    # LMS and Studio must not share a session cookie name when they share a
    # host (cookies ignore the port), or each login logs the other one out.
    SESSION_COOKIE_NAME: str | None = Field(default=None)

    @model_validator(mode="after")
    def _derive_oauth2_public_url_root(self) -> StudioSettingsMixin:
        """Default the authorize URL to the LMS's public root URL."""
        if self.SOCIAL_AUTH_EDX_OAUTH2_PUBLIC_URL_ROOT is None:
            self.SOCIAL_AUTH_EDX_OAUTH2_PUBLIC_URL_ROOT = getattr(
                self, "LMS_ROOT_URL", None
            )
        return self

    @model_validator(mode="after")
    def _derive_spectacular_servers(self) -> StudioSettingsMixin:
        """Give the Authoring API schema servers its published paths resolve on.

        See ``spectacular_with_servers``. Runs after
        ``_derive_service_root_urls``, which populates ``CMS_ROOT_URL``.
        """
        spectacular = getattr(self, "SPECTACULAR_SETTINGS", None)
        if not isinstance(spectacular, dict) or "SERVERS" in spectacular:
            return self
        derived = spectacular_with_servers(
            spectacular, getattr(self, "CMS_ROOT_URL", ""), "CMS-contentstore"
        )
        authoring_api_url = getattr(self, "AUTHORING_API_URL", "")
        if authoring_api_url:
            derived["SERVERS"].append(
                {"url": authoring_api_url, "description": "Public"}
            )
        self.SPECTACULAR_SETTINGS = derived  # type: ignore[attr-defined]
        return self
