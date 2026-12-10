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
import tempfile
from collections.abc import Sequence
from importlib.machinery import PathFinder, SourceFileLoader
from pathlib import Path
from typing import Annotated, Any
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


def merge_jwt_signing_keys(merged: dict[str, Any], model: Any) -> None:
    """Merge the JWT_*_SIGNING_JWK* scalars into the overlaid JWT_AUTH dict.

    A ``configure_django_settings(post_configure=…)`` hook for every entry
    module. edx-platform signs JWTs with ``JWT_AUTH["JWT_PRIVATE_SIGNING_JWK"]``
    and fails the login outright when it is unset. A deployment that supplies
    JWT_AUTH through YAML sets neither scalar, so this leaves it alone.
    """
    keys = {
        name: getattr(model, name)
        for name in ("JWT_PRIVATE_SIGNING_JWK", "JWT_PUBLIC_SIGNING_JWK_SET")
        if getattr(model, name, "")
    }
    if keys:
        merged["JWT_AUTH"] = {**merged["JWT_AUTH"], **keys}


def ensure_celery_router_inputs(merged: dict[str, Any]) -> None:
    """Default the two router *inputs* that only ``production.py`` defines.

    Defaults them to empty, which falls back to celery's own routing -- it does
    not restore upstream's task -> queue table. Last paragraph for why empty.

    ``lms/envs/common.py`` (and the CMS twin) wires the custom router
    unconditionally -- ``CELERY_ROUTES =
    "openedx.core.lib.celery.routers.route_task"`` -- but ``route_task`` reads
    ``EXPLICIT_QUEUES`` and ``ALTERNATE_ENV_TASKS``, and *both* are defined only
    in ``production.py``: the module aqueduct replaces. Overlaying onto
    ``common.py`` therefore leaves the router installed with its inputs missing,
    so every ``apply_async`` dies with ``AttributeError: 'Settings' object has
    no attribute 'EXPLICIT_QUEUES'``.

    That is not a narrow break. Enrolling a learner through the enrollment API
    hits it (``ENROLLMENT_TRACK_UPDATED`` -> grade recalculation ->
    ``apply_async``) and returns a 500, which is how it was found; anything else
    that queues a task fails the same way.

    Empty rather than a copy of upstream's task -> queue table. Empty makes
    ``route_task`` return ``None``, which is its documented "use celery's
    default routing" answer, so every task lands on ``CELERY_TASK_DEFAULT_QUEUE``
    -- the one queue a worker started without ``-Q`` actually consumes.
    Transcribing production.py's table instead would pin ~25 task names that
    drift with edx-platform, and would route work onto ``*.high`` /
    ``*.high_mem`` queues that nothing consumes unless the deployment also runs
    dedicated workers. A deployment that *does* run them can set EXPLICIT_QUEUES
    through the YAML tier; ``setdefault`` leaves such a value alone.
    """
    merged.setdefault("EXPLICIT_QUEUES", {})
    merged.setdefault("ALTERNATE_ENV_TASKS", {})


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

    Each member fixes up settings the model cannot reach on its own:
    ``merge_jwt_signing_keys`` merges the JWT signing scalars into a
    ``common.py`` dict, ``ensure_celery_router_inputs`` defaults the celery
    router inputs that ``production.py`` used to provide, and
    ``drop_unservable_spectacular_assets`` checks the API docs' asset settings
    against the live ``INSTALLED_APPS``. An entry module with its own structural
    work calls this rather than listing them.
    """
    merge_jwt_signing_keys(merged, model)
    ensure_celery_router_inputs(merged)
    drop_unservable_spectacular_assets(merged)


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
       reproduce the post-YAML logic previously scattered across
       ``lms/envs/production.py`` (``BROKER_URL``, ``LOGGING``, etc.).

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

    @model_validator(mode="after")
    def _derive_celery_queue_names(self) -> ProductionSettingsMixin:
        """Build CELERY_DEFAULT_* queue names from SERVICE_VARIANT."""
        if getattr(self, "CELERY_DEFAULT_QUEUE", None) is None:
            service_variant = getattr(self, "SERVICE_VARIANT", None)
            if service_variant:
                queue = f"edx.{service_variant}.core.default"
                self.CELERY_DEFAULT_QUEUE = queue  # type: ignore[attr-defined]
                self.CELERY_DEFAULT_ROUTING_KEY = queue  # type: ignore[attr-defined]
                self.CELERY_DEFAULT_EXCHANGE = queue  # type: ignore[attr-defined]
        return self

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
    def _derive_static_paths(self) -> ProductionSettingsMixin:
        """Override STATIC_ROOT / STATIC_URL from *_BASE env-var variants."""
        if self.STATIC_ROOT_BASE:
            self.STATIC_ROOT = self.STATIC_ROOT_BASE  # type: ignore[assignment]
        if self.STATIC_URL_BASE:
            url = self.STATIC_URL_BASE
            if not url.endswith("/"):
                url += "/"
            self.STATIC_URL = url  # type: ignore[attr-defined]
        return self

    @model_validator(mode="after")
    def _derive_mako_module_dir(self) -> ProductionSettingsMixin:
        """MAKO_MODULE_DIR lives in the system temp dir, keyed by service variant."""
        if getattr(self, "MAKO_MODULE_DIR", None) is None:
            service_variant = getattr(self, "SERVICE_VARIANT", None)
            if service_variant:
                self.MAKO_MODULE_DIR = os.path.join(  # type: ignore[attr-defined]
                    tempfile.gettempdir(), f"edx_mako_{service_variant}"
                )
        return self

    @model_validator(mode="after")
    def _derive_statici18n_root(self) -> ProductionSettingsMixin:
        """STATICI18N_ROOT mirrors STATIC_ROOT."""
        if getattr(self, "STATICI18N_ROOT", None) is None:
            static_root = getattr(self, "STATIC_ROOT", None)
            if static_root:
                self.STATICI18N_ROOT = static_root  # type: ignore[attr-defined]
        return self

    @model_validator(mode="after")
    def _derive_language_settings(self) -> ProductionSettingsMixin:
        """Populate LANGUAGE_COOKIE_NAME (from YAML alias) and LANGUAGE_DICT.

        LANGUAGE_DICT follows LANGUAGES only when a source supplied LANGUAGES.
        The generated model gives LANGUAGES a default, and copying that would
        override an explicitly set LANGUAGE_DICT; left alone, Django's base
        already derives LANGUAGE_DICT from its own LANGUAGES.
        """
        if self.LANGUAGE_COOKIE:
            self.LANGUAGE_COOKIE_NAME = self.LANGUAGE_COOKIE  # type: ignore[attr-defined]
        if "LANGUAGES" in self.model_fields_set:
            self.LANGUAGE_DICT = dict(self.LANGUAGES)  # type: ignore[attr-defined]
        return self

    @model_validator(mode="after")
    def _derive_elastic_search_config(self) -> ProductionSettingsMixin:
        """Use ELASTIC_SEARCH_CONFIG_ES7 as the authoritative search config."""
        if self.ELASTIC_SEARCH_CONFIG_ES7:
            self.ELASTIC_SEARCH_CONFIG = self.ELASTIC_SEARCH_CONFIG_ES7  # type: ignore[attr-defined]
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

    # Studio content search on openedx-search, for a platform whose
    # cms/envs/common.py reads OPENEDX_SEARCH_BACKENDS instead of
    # MEILISEARCH_*. The backends map carries API keys, so a ConfigMap cannot
    # hold it whole; _derive_openedx_search_backends builds it from the flat
    # connection settings below and the Typesense ones on
    # ProductionSettingsMixin, and OPENEDX_SEARCH_DEFAULT_BACKEND picks one by
    # name. A platform that still reads MEILISEARCH_* never reads either.
    OPENEDX_SEARCH_BACKENDS: dict[str, dict[str, str]] | None = Field(default=None)
    OPENEDX_SEARCH_DEFAULT_BACKEND: str | None = Field(default=None)
    # Typesense refuses a scoped search key derived from any key but one that
    # allows only documents:search, so the browser's keys cannot come from
    # TYPESENSE_API_KEY.
    TYPESENSE_SEARCH_API_KEY: str | None = Field(default=None)
    # Where the browser reaches Typesense; openedx-search falls back to the
    # connection URL.
    TYPESENSE_PUBLIC_URL: str | None = Field(default=None)
    # Declared here as well as in the generated model so the Meilisearch
    # backend survives a regeneration against a platform that no longer
    # defines them. Unset, they defer to common.py where it still does.
    MEILISEARCH_URL: str | None = Field(default=None)
    MEILISEARCH_API_KEY: str | None = Field(default=None)
    MEILISEARCH_PUBLIC_URL: str | None = Field(default=None)

    @model_validator(mode="after")
    def _derive_openedx_search_backends(self) -> StudioSettingsMixin:
        """Declare a "typesense" and a "meilisearch" openedx-search backend.

        Each is declared when its connection URL and API key are set, so one
        environment can carry both and switch Studio search between them by
        OPENEDX_SEARCH_DEFAULT_BACKEND alone. An OPENEDX_SEARCH_BACKENDS from
        a settings source is kept as it is. A default that names no declared
        backend fails here rather than on the first Studio search.
        """
        if self.OPENEDX_SEARCH_BACKENDS is None:
            backends: dict[str, dict[str, str]] = {}
            if self.TYPESENSE_URLS and self.TYPESENSE_API_KEY:
                backends["typesense"] = {
                    "engine": "typesense",
                    "url": self.TYPESENSE_URLS[0],
                    "api_key": self.TYPESENSE_API_KEY,
                }
                if self.TYPESENSE_SEARCH_API_KEY:
                    backends["typesense"]["search_api_key"] = (
                        self.TYPESENSE_SEARCH_API_KEY
                    )
                if self.TYPESENSE_PUBLIC_URL:
                    backends["typesense"]["public_url"] = self.TYPESENSE_PUBLIC_URL
            if self.MEILISEARCH_URL and self.MEILISEARCH_API_KEY:
                backends["meilisearch"] = {
                    "engine": "meilisearch",
                    "url": self.MEILISEARCH_URL,
                    "api_key": self.MEILISEARCH_API_KEY,
                }
                if self.MEILISEARCH_PUBLIC_URL:
                    backends["meilisearch"]["public_url"] = self.MEILISEARCH_PUBLIC_URL
            if backends:
                self.OPENEDX_SEARCH_BACKENDS = backends
        default = self.OPENEDX_SEARCH_DEFAULT_BACKEND
        if default is not None and default not in (self.OPENEDX_SEARCH_BACKENDS or {}):
            msg = (
                f"OPENEDX_SEARCH_DEFAULT_BACKEND is {default!r}, which "
                "OPENEDX_SEARCH_BACKENDS does not declare. The typesense backend "
                "needs TYPESENSE_URLS and TYPESENSE_API_KEY, the meilisearch "
                "backend MEILISEARCH_URL and MEILISEARCH_API_KEY."
            )
            raise ValueError(msg)
        return self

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
