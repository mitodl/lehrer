"""Match a local plugin checkout against the packages a build cell pins.

``build_platform --plugin-source`` takes a plugin monorepo checkout with one
package per ``src/<dir>/pyproject.toml`` (a uv workspace layout). Only the
packages the cell already installs are swapped for an editable install of the
checkout. Installing the rest would register plugins (Django apps, XBlocks,
entry points) that the deployment never runs, so the image would stop matching
the one it stands in for.
"""

from __future__ import annotations

import tomllib
from collections.abc import Iterable, Mapping

from lehrer.core.plugin_imports import declares_distribution

# Where build_platform puts the checkout. Fixed, because an editable install
# records this path and the image has to keep the source at it.
PLUGIN_SOURCE_PATH = "/openedx/plugin-source"

# The only part of the checkout copied into the image, and the per-package
# manifests build_platform reads names from. Copying the whole checkout would
# also copy whatever else sits at its root on a developer's machine (a .env,
# agent state, coverage data) into an image that gets pushed to a registry.
PLUGIN_SOURCE_PACKAGES_DIR = "src"
PLUGIN_SOURCE_GLOB = f"{PLUGIN_SOURCE_PACKAGES_DIR}/*/pyproject.toml"

# Left out of the copy of src/: local environments, secrets files and build
# output, none of which the editable install reads.
PLUGIN_SOURCE_EXCLUDE = [
    "**/.env",
    "**/.venv",
    "**/node_modules",
    "**/__pycache__",
    "**/*.egg-info",
    "**/.tox",
    "**/.pytest_cache",
    "**/.mypy_cache",
    "**/.ruff_cache",
    "**/dist",
]


def project_name(pyproject_text: str, path: str) -> str:
    """Return ``[project].name`` from a ``pyproject.toml``.

    :param pyproject_text: The file's contents.
    :param path: Where the file sits in the checkout, for the error message.
    :returns: The distribution name as written.
    :rtype: str
    :raises ValueError: When the file declares no ``[project].name``, which
        is how a package installed from the checkout is matched to the cell.
    """
    try:
        return tomllib.loads(pyproject_text)["project"]["name"]
    except KeyError as missing:
        msg = f"--plugin-source: {path} has no [project] name"
        raise ValueError(msg) from missing


def editable_overrides(
    requirement_lines: Iterable[str],
    removed: Iterable[str],
    source_packages: Mapping[str, str],
) -> list[tuple[str, str]]:
    """Pick the source packages that replace a package the cell installs.

    :param requirement_lines: The cell's requirement lines (lists and overrides).
    :param removed: The cell's ``packages_to_remove``.
    :param source_packages: Distribution name to the package's directory,
        relative to the checkout root.
    :returns: ``(distribution, directory)`` pairs sorted by distribution.
    :rtype: list[tuple[str, str]]
    :raises ValueError: When no source package is one the cell installs, since
        such a source would change nothing in the image.
    """
    lines = list(requirement_lines)
    removed = list(removed)
    matched = sorted(
        (dist, directory)
        for dist, directory in source_packages.items()
        if declares_distribution(lines, dist, removed)
    )
    if not matched:
        msg = (
            "--plugin-source holds none of the packages this cell installs "
            f"(found {', '.join(sorted(source_packages)) or 'no packages'} "
            f"under {PLUGIN_SOURCE_GLOB})"
        )
        raise ValueError(msg)
    return matched
