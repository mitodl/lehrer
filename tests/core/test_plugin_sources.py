from __future__ import annotations

import pytest

from lehrer.core.plugin_sources import editable_overrides, project_name

SOURCE = {
    "ol-openedx-chat": "src/ol_openedx_chat",
    "ol-openedx-logging": "src/ol_openedx_logging",
    "ol-openedx-sentry": "src/ol_openedx_sentry",
    "edx-sysadmin": "src/edx_sysadmin",
}


def test_project_name_reads_the_project_table() -> None:
    text = '[project]\nname = "ol-openedx-chat"\nversion = "0.6.1"\n'
    assert project_name(text, "src/ol_openedx_chat/pyproject.toml") == (
        "ol-openedx-chat"
    )


def test_project_name_without_a_project_table_names_the_file() -> None:
    text = "[tool.ruff]\nline-length = 88\n"
    with pytest.raises(ValueError, match=r"src/tooling/pyproject\.toml"):
        project_name(text, "src/tooling/pyproject.toml")


def test_overrides_only_packages_the_cell_installs() -> None:
    lines = [
        "ol-openedx-logging==0.3.5",
        "Ol_OpenEdx.Chat==0.5.9  # normalized match",
        "granian==2.0.0",
    ]
    assert editable_overrides(lines, [], SOURCE) == [
        ("ol-openedx-chat", "src/ol_openedx_chat"),
        ("ol-openedx-logging", "src/ol_openedx_logging"),
    ]


def test_skips_packages_the_cell_removes() -> None:
    lines = ["ol-openedx-logging==0.3.5", "ol-openedx-sentry==0.4.0"]
    assert editable_overrides(lines, ["ol-openedx-sentry"], SOURCE) == [
        ("ol-openedx-logging", "src/ol_openedx_logging"),
    ]


def test_a_source_matching_nothing_fails() -> None:
    with pytest.raises(ValueError, match="none of the packages"):
        editable_overrides(["granian==2.0.0"], [], SOURCE)


def test_an_empty_source_fails() -> None:
    with pytest.raises(ValueError, match="no packages"):
        editable_overrides(["ol-openedx-logging==0.3.5"], [], {})
