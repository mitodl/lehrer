"""LMS production settings module — django-aqueduct entry point.

Injected by the lehrer Dagger build into:
  /openedx/edx-platform/lms/envs/aqueduct.py

Usage::

    DJANGO_SETTINGS_MODULE=lms.envs.aqueduct

The typed model is split across two sibling files:

  models/base.py     ← ProductionSettingsMixin (lehrer core; K8s source wiring,
                       type corrections, structural deferrals, shared validators)
  models/aqueduct.py ← AqueductSettings(BaseSettings), pure django-aqueduct
                       codegen v2 output.  Regenerate via::

    dagger call platform regenerate-aqueduct-settings \\
        --deployment-name mit-ol --release-name master \\
        --build-manifest ./deployments/mit-ol/build_manifest.yaml \\
        export --path ./generated
    # then copy generated/lms/models/aqueduct.py over the committed model.

The mixin is listed **first** so its declarations win in the pydantic MRO over
the generated defaults — see models/base.py.

Loading strategy (highest → lowest priority):

1. Environment variables — flat scalars from K8s ``envFrom`` ConfigMaps
   and Secrets.
2. YAML files under ``OL_SETTINGS_DIR`` (sorted, deep-merged) — complex
   types such as ``DATABASES``, ``CACHES``, ``JWT_AUTH``, ``FEATURES``.
3. ``AqueductSettings`` field defaults from ``lms.envs.models.aqueduct``,
   overlaid onto ``lms.envs.common``.

``apply_production_settings`` then does what ``lms.envs.production`` does after
its YAML load, plugin PRODUCTION hooks included.
"""

from __future__ import annotations

from pydantic import Field, model_validator

from django_aqueduct import configure_django_settings

from .models.aqueduct import AqueductSettings
from .models.base import (
    ProductionSettingsMixin,
    apply_base_post_configure,
    apply_production_settings,
    spectacular_with_servers,
)


class LMSProductionSettings(ProductionSettingsMixin, AqueductSettings):
    """Typed LMS production settings."""

    # Read by apply_production_settings the way production.py reads its YAML:
    # SEGMENT_KEY becomes LMS_SEGMENT_KEY, and THIRD_PARTY_AUTH_BACKENDS is
    # prepended to AUTHENTICATION_BACKENDS when ENABLE_THIRD_PARTY_AUTH is on.
    # Declared so a flat env var binds them (ol-infrastructure's composed
    # local-dev sets THIRD_PARTY_AUTH_BACKENDS that way, per configmap-lms.yaml);
    # YAML would carry them as extras.
    SEGMENT_KEY: str | None = Field(default=None)
    THIRD_PARTY_AUTH_BACKENDS: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _derive_urlconf(self) -> LMSProductionSettings:
        if getattr(self, "ROOT_URLCONF", None) is None:
            self.ROOT_URLCONF = "lms.urls"  # type: ignore[attr-defined]
        return self

    @model_validator(mode="after")
    def _derive_social_auth_clean_usernames(self) -> LMSProductionSettings:
        if getattr(self, "SOCIAL_AUTH_CLEAN_USERNAMES", None) is None:
            self.SOCIAL_AUTH_CLEAN_USERNAMES = False  # type: ignore[attr-defined]
        return self

    @model_validator(mode="after")
    def _derive_spectacular_servers(self) -> LMSProductionSettings:
        """Give the Enrollment API schema servers its published paths resolve on.

        See ``spectacular_with_servers``. Runs after ProductionSettingsMixin's
        _derive_service_root_urls, which populates LMS_ROOT_URL.
        """
        spectacular = getattr(self, "SPECTACULAR_SETTINGS", None)
        if isinstance(spectacular, dict) and "SERVERS" not in spectacular:
            self.SPECTACULAR_SETTINGS = spectacular_with_servers(  # type: ignore[attr-defined]
                spectacular, getattr(self, "LMS_ROOT_URL", ""), "LMS-enrollment"
            )
        return self


# base="lms.envs.common" overlays the model onto edx-platform's upstream
# defaults: any setting the model does not override (env/YAML source or
# validator) defers to the real common.py value — including the structural
# settings openedx augments at runtime via add_plugins (INSTALLED_APPS, …).
configure_django_settings(
    LMSProductionSettings,
    base="lms.envs.common",
    post_configure=apply_base_post_configure,
)
apply_production_settings(__name__, "lms")
