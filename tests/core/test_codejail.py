from __future__ import annotations

import os
import platform
import subprocess
import sys
from pathlib import Path

import pytest

from lehrer.core.codejail import (
    CODEJAIL_EMPTY_ENV_FIX,
    CODEJAIL_REAP_LEFTOVERS_FIX,
    CODEJAIL_SERVICE_UNSAFELY_FIX,
    CODEJAIL_SETTINGS_FILE,
    SANDBOX_ID,
    SANDBOX_SITECUSTOMIZE,
    require_codejail_settings,
    sandbox_sitecustomize,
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


# The part of edx-codejail 4.0.0's jail_code around the subprocess call, with
# the module-level names the reaper reads.
UNREAPED_JAIL_CODE = """\
LIMITS = {"REALTIME": 4}
LIMIT_OVERRIDES = {}


def jail_code(user):
    if True:
        # Run the subprocess.
        return "ran"
"""


def _reaper_calls(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    user: str | None,
    limits: dict[str, int],
    overrides: dict[str, dict[str, int]],
) -> list[list[str]]:
    jail_code = _fake_codejail(tmp_path, UNREAPED_JAIL_CODE)
    result = _run(CODEJAIL_REAP_LEFTOVERS_FIX, pythonpath=tmp_path)
    assert result.returncode == 0, result.stderr
    namespace: dict[str, object] = {}
    exec(jail_code.read_text(), namespace)  # noqa: S102
    namespace["LIMITS"] = limits
    namespace["LIMIT_OVERRIDES"] = overrides
    calls: list[list[str]] = []

    def fake_call(cmd: list[str], **_kwargs: object) -> int:
        calls.append(cmd)
        return 1

    monkeypatch.setattr(subprocess, "call", fake_call)
    run = namespace["jail_code"]
    assert callable(run)
    assert run(user) == "ran"
    return calls


def test_reaper_kills_sandbox_processes_older_than_twice_realtime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _reaper_calls(
        tmp_path, monkeypatch, user="sandbox", limits={"REALTIME": 4}, overrides={}
    )
    assert calls == [["sudo", "pkill", "-9", "-u", "sandbox", "--older", "9"]]


def test_reaper_waits_for_the_longest_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _reaper_calls(
        tmp_path,
        monkeypatch,
        user="sandbox",
        limits={"REALTIME": 4},
        overrides={"course-v1:A": {"REALTIME": 30}, "course-v1:B": {"CPU": 9}},
    )
    assert calls == [["sudo", "pkill", "-9", "-u", "sandbox", "--older", "61"]]


@pytest.mark.parametrize(
    ("user", "limits", "overrides"),
    [
        ("sandbox", {"REALTIME": 0}, {}),
        ("sandbox", {"REALTIME": 4}, {"course-v1:A": {"REALTIME": 0}}),
        (None, {"REALTIME": 4}, {}),
    ],
)
def test_reaper_does_nothing_without_a_time_limit_or_a_sandbox_user(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    user: str | None,
    limits: dict[str, int],
    overrides: dict[str, dict[str, int]],
) -> None:
    calls = _reaper_calls(
        tmp_path, monkeypatch, user=user, limits=limits, overrides=overrides
    )
    assert calls == []


def test_reaper_rerun_is_a_no_op(tmp_path: Path) -> None:
    jail_code = _fake_codejail(tmp_path, UNREAPED_JAIL_CODE)
    assert _run(CODEJAIL_REAP_LEFTOVERS_FIX, pythonpath=tmp_path).returncode == 0
    patched = jail_code.read_text()
    result = _run(CODEJAIL_REAP_LEFTOVERS_FIX, pythonpath=tmp_path)
    assert result.returncode == 0, result.stderr
    assert jail_code.read_text() == patched


def test_codejail_config_must_ship_settings() -> None:
    require_codejail_settings(["01-sandbox", CODEJAIL_SETTINGS_FILE])
    with pytest.raises(ValueError, match=CODEJAIL_SETTINGS_FILE):
        require_codejail_settings(["01-sandbox"])


seccomp_platform = pytest.mark.skipif(
    sys.platform != "linux" or platform.machine() not in {"x86_64", "aarch64"},
    reason="the sandbox network filter is Linux seccomp for x86_64 and aarch64",
)

# Run under the rendered sitecustomize. Prints one line per probe.
NETWORK_PROBE = """\
import ctypes, errno, platform, socket, subprocess, sys

def probe(name, family):
    try:
        socket.socket(family, socket.SOCK_STREAM).close()
        print(name, "allowed")
    except PermissionError:
        print(name, "denied")

probe("inet", socket.AF_INET)
probe("inet6", socket.AF_INET6)
probe("unix", socket.AF_UNIX)
libc = ctypes.CDLL(None, use_errno=True)
params = ctypes.create_string_buffer(120)
result = libc.syscall(425, 1, params)
print("io_uring", "denied" if result == -1 and ctypes.get_errno() == errno.EACCES else "allowed")
# request_key, keyctl: x86_64 then aarch64 numbers.
request_key_nr, keyctl_nr = {"x86_64": (249, 250), "aarch64": (218, 219)}[platform.machine()]
result = libc.syscall(request_key_nr, b"user", b"probe", None, 0)
print("request_key", "denied" if result == -1 and ctypes.get_errno() == errno.EACCES else "allowed")
result = libc.syscall(keyctl_nr, 0, -3, 0)  # KEYCTL_GET_KEYRING_ID, session keyring
print("keyctl", "denied" if result == -1 and ctypes.get_errno() == errno.EACCES else "allowed")
child = subprocess.run(
    [sys.executable, "-S", "-c",
     "import socket\\ntry:\\n socket.socket(socket.AF_INET); print('allowed')\\n"
     "except PermissionError: print('denied')"],
    capture_output=True, text=True, check=True,
)
print("child-inet", child.stdout.strip())
"""


def _probe_network(tmp_path: Path, sandbox_uid: int) -> dict[str, str]:
    (tmp_path / "sitecustomize.py").write_text(sandbox_sitecustomize(sandbox_uid))
    result = _run(NETWORK_PROBE, pythonpath=tmp_path)
    assert result.returncode == 0, result.stderr
    return dict(line.split() for line in result.stdout.splitlines())


@seccomp_platform
def test_sandbox_uid_gets_no_network(tmp_path: Path) -> None:
    assert _probe_network(tmp_path, os.getuid()) == {
        "inet": "denied",
        "inet6": "denied",
        "unix": "allowed",
        "io_uring": "denied",
        "request_key": "denied",
        "keyctl": "denied",
        "child-inet": "denied",
    }


@seccomp_platform
def test_other_uids_keep_the_network(tmp_path: Path) -> None:
    probes = _probe_network(tmp_path, os.getuid() + 1)
    assert probes["inet"] == "allowed"
    assert probes["keyctl"] == "allowed"
    assert probes["child-inet"] == "allowed"


def test_image_sitecustomize_targets_the_sandbox_user() -> None:
    assert f"os.getuid() == {SANDBOX_ID}:" in SANDBOX_SITECUSTOMIZE


# An unconfined process of the same UID, attachable by any process the way
# every process is under kernel.yama.ptrace_scope 0.
ATTACHABLE_TARGET = """\
import ctypes, sys, time
ctypes.CDLL(None).prctl(0x59616D61, ctypes.c_ulong(-1 % 2**64), 0, 0, 0)  # PR_SET_PTRACER_ANY
print("ready", flush=True)
time.sleep(30)
"""

HIJACK_PROBE = """\
import os, sys
pid = int(sys.argv[1])
try:
    open(f"/proc/{pid}/mem", "rb").close()
    print("mem allowed")
except PermissionError:
    print("mem denied")
try:
    os.kill(pid, 0)
    print("signal allowed")
except PermissionError:
    print("signal denied")
"""


def _probe_hijack(tmp_path: Path, sandbox_uid: int) -> dict[str, str]:
    (tmp_path / "sitecustomize.py").write_text(sandbox_sitecustomize(sandbox_uid))
    target = subprocess.Popen(
        [sys.executable, "-S", "-c", ATTACHABLE_TARGET],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert target.stdout is not None
        assert target.stdout.readline().strip() == "ready"
        result = subprocess.run(
            [sys.executable, "-c", HIJACK_PROBE, str(target.pid)],
            env={"PYTHONPATH": str(tmp_path)},
            capture_output=True,
            text=True,
            check=False,
        )
    finally:
        target.kill()
        target.wait()
    assert result.returncode == 0, result.stderr
    return dict(line.split() for line in result.stdout.splitlines())


@seccomp_platform
def test_sandbox_uid_cannot_reach_unconfined_processes(tmp_path: Path) -> None:
    assert _probe_hijack(tmp_path, os.getuid()) == {
        "mem": "denied",
        "signal": "denied",
    }


@seccomp_platform
def test_other_uids_can_reach_their_own_processes(tmp_path: Path) -> None:
    assert _probe_hijack(tmp_path, os.getuid() + 1) == {
        "mem": "allowed",
        "signal": "allowed",
    }


def _run_with_failing_confinement(
    tmp_path: Path, *, close_stderr: bool
) -> subprocess.CompletedProcess[str]:
    source = sandbox_sitecustomize(os.getuid()).replace(
        "def _confine() -> None:\n",
        "def _confine() -> None:\n    raise OSError('confinement unavailable')\n",
        1,
    )
    (tmp_path / "sitecustomize.py").write_text(source)
    return subprocess.run(
        [sys.executable, "-c", "print('jailed code ran')"],
        env={"PYTHONPATH": str(tmp_path)},
        capture_output=not close_stderr,
        stdout=subprocess.PIPE if close_stderr else None,
        text=True,
        check=False,
        preexec_fn=(lambda: os.close(2)) if close_stderr else None,  # noqa: PLW1509
    )


@seccomp_platform
def test_failed_confinement_stops_jailed_code(tmp_path: Path) -> None:
    result = _run_with_failing_confinement(tmp_path, close_stderr=False)
    assert result.returncode == 1
    assert "jailed code ran" not in result.stdout
    assert "sandbox confinement failed" in result.stderr


@seccomp_platform
def test_failed_confinement_stops_jailed_code_without_stderr(tmp_path: Path) -> None:
    result = _run_with_failing_confinement(tmp_path, close_stderr=True)
    assert result.returncode == 1
    assert "jailed code ran" not in result.stdout
