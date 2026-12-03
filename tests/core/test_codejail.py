from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from lehrer.core.codejail import CODEJAIL_EMPTY_ENV_FIX

# The call as edx-codejail 4.0.0 ships it, in a function so the module imports.
UNFIXED_CALL = """\
def jail_code(run_subprocess_fn, cmd, homedir, slug, stdin):
    status, stdout, stderr = run_subprocess_fn(
        cmd=cmd, cwd=homedir, env={}, slug=slug,
        stdin=stdin,
    )
"""


def _run_fix(tmp_path: Path, jail_code_source: str) -> tuple[int, str, str]:
    package = tmp_path / "codejail"
    package.mkdir()
    (package / "__init__.py").write_text("")
    jail_code = package / "jail_code.py"
    jail_code.write_text(jail_code_source)
    result = subprocess.run(
        [sys.executable, "-c", CODEJAIL_EMPTY_ENV_FIX],
        env={"PYTHONPATH": str(tmp_path)},
        capture_output=True,
        text=True,
        check=False,
    )
    return result.returncode, result.stderr, jail_code.read_text()


def test_replaces_the_empty_environment(tmp_path: Path) -> None:
    returncode, stderr, patched = _run_fix(tmp_path, UNFIXED_CALL)
    assert returncode == 0, stderr
    assert "env={}" not in patched
    assert 'env={"CODEJAIL": "1"}, slug=slug' in patched


def test_leaves_an_upstream_fix_alone(tmp_path: Path) -> None:
    source = (
        'JAILED_PROCESS_ENV = {"CODEJAIL": "1"}\n'
        "def jail_code(run_subprocess_fn, cmd, slug):\n"
        "    run_subprocess_fn(cmd=cmd, env=JAILED_PROCESS_ENV, slug=slug)\n"
    )
    returncode, stderr, patched = _run_fix(tmp_path, source)
    assert returncode == 0, stderr
    assert patched == source


def test_fails_the_build_on_an_unrecognised_jail_code(tmp_path: Path) -> None:
    source = "def jail_code(run_subprocess_fn, env):\n    run_subprocess_fn(env=env)\n"
    returncode, stderr, _ = _run_fix(tmp_path, source)
    assert returncode != 0
    assert "update the codejail empty-environment fix" in stderr
