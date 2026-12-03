from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from lehrer.core.codejail import (
    CODEJAIL_EMPTY_ENV_FIX,
    CODEJAIL_SERVICE_UNSAFELY_FIX,
    source_patch_script,
)

SERVICE_ROUTE_PATH = '"/codejail/codejailservice/routes/code_exec_service.py"'

# The call as edx-codejail 4.0.0 ships it, in a function so the module imports.
UNFIXED_JAIL_CODE = """\
def jail_code(run_subprocess_fn, cmd, homedir, slug, stdin):
    status, stdout, stderr = run_subprocess_fn(
        cmd=cmd, cwd=homedir, env={}, slug=slug,
        stdin=stdin,
    )
"""


def _run(
    script: str, *, pythonpath: Path | None = None
) -> subprocess.CompletedProcess[str]:
    env = {"PYTHONPATH": str(pythonpath)} if pythonpath else {}
    return subprocess.run(
        [sys.executable, "-c", script],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def _fake_codejail(tmp_path: Path, jail_code_source: str) -> Path:
    package = tmp_path / "codejail"
    package.mkdir()
    (package / "__init__.py").write_text("")
    jail_code = package / "jail_code.py"
    jail_code.write_text(jail_code_source)
    return jail_code


def _patch_file(tmp_path: Path, source: str) -> tuple[Path, str]:
    target = tmp_path / "target.py"
    target.write_text(source)
    script = source_patch_script(
        path_expr=repr(str(target)),
        old="OLD",
        new="NEW",
        fixed_marker="NEW",
        name="example",
    )
    return target, script


def test_replaces_the_only_occurrence(tmp_path: Path) -> None:
    target, script = _patch_file(tmp_path, "a = OLD\n")
    result = _run(script)
    assert result.returncode == 0, result.stderr
    assert target.read_text() == "a = NEW\n"


def test_rerunning_is_a_no_op(tmp_path: Path) -> None:
    target, script = _patch_file(tmp_path, "a = OLD\n")
    assert _run(script).returncode == 0
    result = _run(script)
    assert result.returncode == 0, result.stderr
    assert target.read_text() == "a = NEW\n"


def test_fails_the_build_when_the_text_is_missing_or_repeated(tmp_path: Path) -> None:
    for source in ("a = other\n", "a = OLD\nb = OLD\n"):
        target, script = _patch_file(tmp_path, source)
        result = _run(script)
        assert result.returncode != 0
        assert "update the example fix" in result.stderr
        assert target.read_text() == source


def test_empty_env_fix_patches_edx_codejail_4_0_0(tmp_path: Path) -> None:
    jail_code = _fake_codejail(tmp_path, UNFIXED_JAIL_CODE)
    result = _run(CODEJAIL_EMPTY_ENV_FIX, pythonpath=tmp_path)
    assert result.returncode == 0, result.stderr
    patched = jail_code.read_text()
    assert "env={}" not in patched
    assert 'env={"CODEJAIL": "1"}, slug=slug' in patched


def test_empty_env_fix_rerun_is_a_no_op(tmp_path: Path) -> None:
    jail_code = _fake_codejail(tmp_path, UNFIXED_JAIL_CODE)
    assert _run(CODEJAIL_EMPTY_ENV_FIX, pythonpath=tmp_path).returncode == 0
    patched = jail_code.read_text()
    result = _run(CODEJAIL_EMPTY_ENV_FIX, pythonpath=tmp_path)
    assert result.returncode == 0, result.stderr
    assert jail_code.read_text() == patched


def test_empty_env_fix_leaves_an_upstream_fix_alone(tmp_path: Path) -> None:
    source = (
        'JAILED_PROCESS_ENV = {"CODEJAIL": "1"}\n'
        "def jail_code(run_subprocess_fn, cmd, slug):\n"
        "    run_subprocess_fn(cmd=cmd, env=JAILED_PROCESS_ENV, slug=slug)\n"
    )
    jail_code = _fake_codejail(tmp_path, source)
    result = _run(CODEJAIL_EMPTY_ENV_FIX, pythonpath=tmp_path)
    assert result.returncode == 0, result.stderr
    assert jail_code.read_text() == source


def test_unsafely_fix_makes_the_key_optional(tmp_path: Path) -> None:
    route = tmp_path / "code_exec_service.py"
    route.write_text(
        "def code_exec(payload):\n"
        '    unsafely = payload["unsafely"]\n'
        "    return unsafely\n"
    )
    assert SERVICE_ROUTE_PATH in CODEJAIL_SERVICE_UNSAFELY_FIX
    script = CODEJAIL_SERVICE_UNSAFELY_FIX.replace(SERVICE_ROUTE_PATH, repr(str(route)))
    result = _run(script)
    assert result.returncode == 0, result.stderr
    namespace: dict[str, object] = {}
    exec(route.read_text(), namespace)  # noqa: S102
    code_exec = namespace["code_exec"]
    assert callable(code_exec)
    assert code_exec({}) is None
    assert code_exec({"unsafely": False}) is False
