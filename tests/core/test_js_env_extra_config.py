import json

import pytest

from lehrer.core.platform import build_js_env_extra_config


def _inlined_values(raw: str) -> dict[str, str]:
    """Decode each value the way webpack's DefinePlugin would inline it."""
    return {key: json.loads(value) for key, value in json.loads(raw).items()}


def test_without_extra_matches_previous_value():
    previous = '{"PROCTORTRACK_CDN_URL":"\\"\\"","PROCTORTRACK_CONFIG_KEY":"\\"\\""}'
    assert build_js_env_extra_config() == previous
    assert build_js_env_extra_config("  ") == previous


def test_blank_values_are_dropped():
    raw = build_js_env_extra_config('{"PROCTORTRACK_PUBLIC_KEY": "  \\n"}')
    assert raw == build_js_env_extra_config()


def test_extra_values_become_js_string_literals():
    raw = build_js_env_extra_config(
        '{"PROCTORTRACK_PUBLIC_KEY": "  TUlJQmlqQU5C+/a=\\n"}'
    )
    assert _inlined_values(raw) == {
        "PROCTORTRACK_CDN_URL": "",
        "PROCTORTRACK_CONFIG_KEY": "",
        "PROCTORTRACK_PUBLIC_KEY": "TUlJQmlqQU5C+/a=",
    }


def test_extra_values_override_defaults():
    raw = build_js_env_extra_config('{"PROCTORTRACK_CDN_URL": "https://cdn/x"}')
    assert _inlined_values(raw)["PROCTORTRACK_CDN_URL"] == "https://cdn/x"


@pytest.mark.parametrize("extra", ['["a"]', '{"A": 1}', "not json"])
def test_invalid_extra_is_rejected(extra):
    with pytest.raises(ValueError):  # noqa: PT011
        build_js_env_extra_config(extra)
