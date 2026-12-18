"""Schema for the operator-supplied ``build_manifest.yaml``.

A build manifest is the declarative, single source of truth for an operator's
edx-platform build cells: one entry per ``(release, deployment)`` pair naming
the platform repo/branch, python/node versions, theme, translations, and the
verbatim pip requirement lines that make up that cell's Python dependency set.

These Pydantic models serve the same two purposes as :mod:`lehrer.core.mfe_config`:

* **Validation** — the dagger-coupled build functions parse a manifest through
  :class:`BuildManifest` so a malformed file fails fast with field-level
  errors.
* **Schema** — :func:`json_schema` emits a JSON Schema an operator can
  reference from their YAML (via a ``# yaml-language-server: $schema=``
  comment). Run ``python -m lehrer.core.build_manifest`` to print it.
"""

from __future__ import annotations

from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from lehrer.core.plugin_imports import declares_distribution

AQUEDUCT_DISTRIBUTION = "django-aqueduct"

# ``node_version`` feeds ``install_deps``, which resolves it to a full release
# before ``nodeenv --node=<v> --prebuilt`` (nodeenv only fetches a prebuilt
# tarball for a full ``MAJOR.MINOR.PATCH``). A bare major (``"24"``) or
# ``MAJOR.MINOR`` prefix resolves to the latest matching release — mirroring the
# nodejs ``github_release`` resource the Concourse pipeline historically used;
# a full ``MAJOR.MINOR.PATCH`` is used verbatim (a reproducible pin). Each
# component is a SemVer numeric identifier — ASCII ``[0-9]`` (not ``\d``, which
# is Unicode-aware) and no leading zeros — so a value like ``"024.18.0"`` that
# would slip past to a nonexistent nodeenv download URL fails fast at
# manifest-load instead of deep in the Node build step.
NODE_VERSION_PATTERN = r"^(0|[1-9][0-9]*)(\.(0|[1-9][0-9]*)){0,2}$"

# The manifest schema versions this reader understands. ``version`` names the
# schema a manifest is written against, not the lehrer release that reads it:
# bump it only for a change an older reader would misread (a renamed or
# re-keyed field), and add the new number here in the same change. Readers
# outside lehrer declare their own set (ol-infrastructure's edx_platform_v3
# pipeline generator checks it before ``fly set-pipeline``), so a bump there
# fails loudly instead of building from a file it no longer understands.
SUPPORTED_MANIFEST_VERSIONS = frozenset({1})


class CellDefaults(BaseModel):
    """Group-wide values a cell may override."""

    model_config = ConfigDict(extra="forbid")

    settings_namespace: str | None = None
    platform_repo: str | None = None
    translations_repo: str | None = None
    translations_branch: str | None = None
    node_version: str | None = Field(default=None, pattern=NODE_VERSION_PATTERN)
    extra_ssh_hosts: list[str] = Field(default_factory=list)
    extra_npm_packages: list[str] = Field(default_factory=list)
    extra_apt_packages: list[str] = Field(
        default_factory=list,
        description=(
            "Debian packages the cell's plugins need beyond the ones "
            "edx-platform itself needs, e.g. a binary a plugin shells out to."
        ),
    )


class Cell(BaseModel):
    """One ``(release, deployment)`` edx-platform build cell."""

    model_config = ConfigDict(extra="forbid")

    release: str
    deployment: str
    packages: list[str] = Field(
        min_length=1,
        description=(
            "Verbatim active pip requirement lines (specifier + optional "
            "inline '# comment'), order-preserved."
        ),
    )
    overrides: list[str] = Field(default_factory=list)

    # Optional per-cell overrides of every CellDefaults field.
    settings_namespace: str | None = None
    platform_repo: str | None = None
    translations_repo: str | None = None
    translations_branch: str | None = None
    node_version: str | None = Field(default=None, pattern=NODE_VERSION_PATTERN)
    extra_ssh_hosts: list[str] | None = None
    extra_npm_packages: list[str] | None = None
    extra_apt_packages: list[str] | None = None

    # Cell-only fields — no group-wide default.
    platform_branch: str | None = None
    python_version: str | None = None
    theme_repo: str | None = None
    theme_branch: str | None = None
    packages_to_remove: list[str] = Field(default_factory=list)

    def uses_aqueduct(self) -> bool:
        """Whether the cell installs django-aqueduct, i.e. uses aqueduct settings.

        A group can have cells still on an older settings mechanism that never
        install the framework (e.g. ulmo, whose Python 3.11 cannot resolve it).
        Importing ``<svc>.envs.aqueduct`` in those images fails with a
        ModuleNotFoundError that says nothing about the deployment's health.
        Deriving the predicate from the cell's own requirement lines keeps it
        self-maintaining: a cell starts using it the moment it adopts the
        framework, with no second list to update.
        """
        return declares_distribution(
            [*self.packages, *self.overrides],
            AQUEDUCT_DISTRIBUTION,
            self.packages_to_remove,
        )

    def resolved(self, field: str, manifest: BuildManifest) -> object:
        """Resolve ``field`` via cell -> defaults -> release fallback.

        ``python_version`` falls back to ``manifest.release_python[release]``.
        Fields with no ``CellDefaults`` counterpart (``platform_branch``,
        ``theme_repo``, ``theme_branch``, ``packages_to_remove``) return the
        cell's own value unchanged.

        A field explicitly set on the cell wins even when its value is an
        empty list — ``model_fields_set`` (not just non-emptiness) is what
        distinguishes "explicitly overridden to []" from "not set here".
        """
        cell_value = getattr(self, field)
        if field in self.model_fields_set and cell_value is not None:
            return cell_value
        if field == "python_version":
            return manifest.release_python.get(self.release)
        if hasattr(manifest.defaults, field):
            return getattr(manifest.defaults, field)
        return cell_value

    def render_packages(self) -> str:
        """Render ``packages`` as pip-requirements-file text."""
        return "\n".join(self.packages) + "\n"

    def render_overrides(self) -> str:
        """Render ``overrides`` as pip-requirements-file text."""
        return "\n".join(self.overrides) + "\n"


class BuildManifest(BaseModel):
    """Top-level schema for an operator's ``build_manifest.yaml``."""

    model_config = ConfigDict(extra="forbid")

    # Strict, so ``true``, ``"1"`` and ``1.0`` don't coerce to 1: those are not
    # version 1 to any other reader of the file.
    version: int = Field(
        strict=True,
        description=(
            "Schema version this manifest is written against. A reader refuses "
            "a version it does not list as supported."
        ),
        json_schema_extra={"enum": [*sorted(SUPPORTED_MANIFEST_VERSIONS)]},
    )
    defaults: CellDefaults = Field(default_factory=CellDefaults)
    release_python: dict[str, str] = Field(default_factory=dict)
    settings_model_release: str | None = Field(
        default=None,
        description=(
            "Release of the cell the group's committed "
            "settings/*/models/aqueduct.py was generated from. Paired with "
            "settings_model_deployment. One settings tree serves every cell "
            "in the group, but the generated model is specific to both the "
            "edx-platform release and the generating cell's installed plugin "
            "set (codegen is passed --openedx-plugins <svc>.djangoapp), so "
            "only that one cell can be checked for model drift. Unset -- with "
            "settings_model_deployment also unset -- disables the drift gate."
        ),
    )
    settings_model_deployment: str | None = Field(
        default=None,
        description=(
            "Deployment of the cell the group's committed "
            "settings/*/models/aqueduct.py was generated from. Required "
            "whenever settings_model_release is set: the generated field set "
            "depends on which Open edX plugins the generating cell installs, "
            "so a release alone does not identify the model's source."
        ),
    )
    cells: list[Cell] = Field(min_length=1)

    @field_validator("version", mode="after")
    @classmethod
    def _version_is_supported(cls, version: int) -> int:
        if version not in SUPPORTED_MANIFEST_VERSIONS:
            msg = (
                f"build manifest schema version {version} is not one this "
                f"lehrer reads (supported: {sorted(SUPPORTED_MANIFEST_VERSIONS)}). "
                "A newer manifest needs a newer lehrer; an older one needs "
                "migrating to a supported version."
            )
            raise ValueError(msg)
        return version

    @model_validator(mode="after")
    def _settings_model_cell_is_a_real_aqueduct_cell(self) -> BuildManifest:
        """Reject a model-cell coordinate the drift gate could never act on.

        The failure this prevents is silent: a typo, a half-written
        coordinate, or a cell outside the settings matrix all parse fine, but
        then match no enumerated cell, so every cell is enumerated with
        ``drift=False`` and the gate these fields exist to enable is turned off
        with no error anywhere. A gate that quietly stops gating is worse than
        no gate, so this has to fail at manifest-load time.

        The pair is checked through :meth:`resolve_cell` rather than as two
        independent membership tests, because both halves can name something
        real while the pair names nothing: a manifest whose only cells are
        ``main/alpha`` and ``legacy/beta`` would accept ``main`` + ``beta``,
        which is not a cell.
        """
        release = self.settings_model_release
        deployment = self.settings_model_deployment
        if release is None and deployment is None:
            return self
        if release is None or deployment is None:
            msg = (
                "settings_model_release and settings_model_deployment must be "
                "set together -- the committed model is generated from exactly "
                "one cell, so half a coordinate cannot say which. Got "
                f"settings_model_release={release!r}, "
                f"settings_model_deployment={deployment!r}"
            )
            raise ValueError(msg)
        try:
            cell = self.resolve_cell(release, deployment)
        except ValueError as exc:
            msg = (
                f"settings_model_release={release!r} "
                f"settings_model_deployment={deployment!r} matches no cell "
                f"-- available cells: {self._cell_coordinates()}"
            )
            raise ValueError(msg) from exc
        if not cell.uses_aqueduct():
            # Same bug class as a typo, one step further in: the cell exists,
            # so nothing above fires, but ``_settings_cells_for_group`` filters
            # it out of the settings matrix, leaving ``drift=True`` on no cell
            # at all.
            msg = (
                f"settings_model_release={release!r} "
                f"settings_model_deployment={deployment!r} names a cell that "
                f"does not install {AQUEDUCT_DISTRIBUTION} -- that cell is "
                "excluded from the settings-verify matrix, so the drift gate "
                "it enables would never run"
            )
            raise ValueError(msg)
        return self

    @model_validator(mode="after")
    def _no_duplicate_cells(self) -> BuildManifest:
        seen: set[tuple[str, str]] = set()
        for cell in self.cells:
            key = (cell.release, cell.deployment)
            if key in seen:
                msg = f"duplicate cell for (release, deployment) = {key!r}"
                raise ValueError(msg)
            seen.add(key)
        return self

    def resolve_cell(self, release_name: str, deployment_name: str) -> Cell:
        """Return the cell matching ``(release_name, deployment_name)``.

        Raises a clear ``ValueError`` listing the available cells when no
        match exists — replaces the opaque "missing .txt" failure a bad
        ``--release-name``/``--deployment-name`` pair produces today.
        """
        for cell in self.cells:
            if cell.release == release_name and cell.deployment == deployment_name:
                return cell
        msg = (
            f"no cell for release={release_name!r} deployment={deployment_name!r} "
            f"— available cells: {self._cell_coordinates()}"
        )
        raise ValueError(msg)

    def _cell_coordinates(self) -> str:
        """``release/deployment`` for every cell, for error messages."""
        return ", ".join(f"{cell.release}/{cell.deployment}" for cell in self.cells)


def load_manifest(path: str | Path) -> BuildManifest:
    """Load and validate a ``build_manifest.yaml`` from ``path``.

    The typed consumption API external callers (e.g. ol-infrastructure's
    Concourse pipeline generator) should use to cross-check their topology
    coordinates against the manifest's cells.
    """
    with Path(path).open() as f:
        return BuildManifest.model_validate(yaml.safe_load(f))


def json_schema() -> dict:
    """Return the JSON Schema for ``build_manifest.yaml``."""
    return BuildManifest.model_json_schema()


if __name__ == "__main__":
    import json

    print(json.dumps(json_schema(), indent=2))  # noqa: T201
