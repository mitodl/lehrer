from __future__ import annotations

import errno
import struct
import subprocess
import sys
from pathlib import Path

import pytest

from lehrer.core import codejail_confine
from lehrer.core.codejail_confine import (
    ARCHES,
    BPF_RET_K,
    MIN_LANDLOCK_ABI,
    ConfinementError,
    handled_access,
    landlock_abi,
    parse_args,
    seccomp_filter,
)

WRAPPER = Path(codejail_confine.__file__)

needs_landlock = pytest.mark.skipif(
    landlock_abi() < MIN_LANDLOCK_ABI,
    reason=f"kernel lacks Landlock ABI {MIN_LANDLOCK_ABI}",
)


def _jail(
    tmp_path: Path, code: str, *, tmpdir: str | None = "tmp"
) -> tuple[int, str, str]:
    """Run ``code`` through the wrapper the way codejail starts jailed code."""
    home = tmp_path / "codejail-home"
    (home / "tmp").mkdir(parents=True)
    (home / "jailed_code").write_text(code)
    env = {"PATH": "/usr/bin:/bin"}
    if tmpdir is not None:
        env["TMPDIR"] = tmpdir
    result = subprocess.run(
        [sys.executable, "-I", "-B", str(WRAPPER), "-E", "-B", "jailed_code"],
        cwd=home,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    return result.returncode, result.stdout, result.stderr


@pytest.mark.parametrize("machine", sorted(ARCHES))
def test_seccomp_jumps_stay_inside_the_program(machine: str) -> None:
    program = seccomp_filter(machine)
    instructions = [
        struct.unpack("<HBBI", program[i : i + 8]) for i in range(0, len(program), 8)
    ]
    assert instructions[-1][0] == BPF_RET_K
    for index, (code, jt, jf, _) in enumerate(instructions):
        if code & 0x07 == 0x05:  # BPF_JMP
            assert index + 1 + max(jt, jf) < len(instructions)


def test_seccomp_refuses_an_unknown_architecture() -> None:
    with pytest.raises(ConfinementError, match="riscv64"):
        seccomp_filter("riscv64")


def test_handles_every_right_the_abi_knows() -> None:
    fs4, net4, scoped4 = handled_access(4)
    fs6, net6, scoped6 = handled_access(6)
    assert (net4, scoped4) == (0b11, 0)
    assert scoped6 == 0b11
    assert fs6 == fs4 | codejail_confine.FS_IOCTL_DEV
    assert net6 == net4


def test_parses_codejails_arguments() -> None:
    assert parse_args(["-E", "-B", "jailed_code", "a"]) == ("jailed_code", ["a"])
    with pytest.raises(ConfinementError):
        parse_args(["-c", "print(1)"])
    with pytest.raises(ConfinementError):
        parse_args(["-E", "-B"])


@needs_landlock
def test_runs_code_and_keeps_the_runs_own_directory(tmp_path: Path) -> None:
    code = (
        "import os, threading\n"
        "open('tmp/out', 'w').write('x')\n"
        "os.remove('tmp/out')\n"
        # open() truncates only regular files, so this needs no truncate right.
        "open('/dev/null', 'w').write('x')\n"
        "pid = os.fork()\n"
        "if pid == 0:\n"
        "    os._exit(0)\n"
        "os.waitpid(pid, 0)\n"
        "t = threading.Thread(target=print)\n"
        "t.start()\n"
        "t.join()\n"
        "print(sorted(os.listdir('.')))\n"
    )
    returncode, stdout, stderr = _jail(tmp_path, code)
    assert returncode == 0, stderr
    assert stdout.strip().endswith("['jailed_code', 'tmp']")


# The error codejail-service's startup checks and api_tests look for.
EACCES = f"PermissionError: [Errno {errno.EACCES}] Permission denied"


@needs_landlock
@pytest.mark.parametrize(
    "code",
    [
        "import os; os.listdir('/')",
        "open('/etc/passwd').read()",
        "import os; os.listdir('..')",
        "open('/tmp/codejail-confine-test', 'w')",
        "import subprocess; subprocess.check_output(['date', '-u'])",
        "import subprocess, sys; subprocess.run([sys.executable, '-c', '1'])",
        "import socket; socket.socket(socket.AF_INET, socket.SOCK_STREAM)",
        "import socket; socket.socket(socket.AF_INET6, socket.SOCK_DGRAM)",
        "import socket; socket.socket(socket.AF_NETLINK, socket.SOCK_RAW)",
    ],
)
def test_denies_with_eacces(tmp_path: Path, code: str) -> None:
    returncode, _, stderr = _jail(tmp_path, code)
    assert returncode != 0
    assert EACCES in stderr


@needs_landlock
def test_denies_new_namespaces(tmp_path: Path) -> None:
    returncode, _, stderr = _jail(tmp_path, "import os; os.unshare(os.CLONE_NEWUSER)")
    assert returncode != 0
    assert f"PermissionError: [Errno {errno.EPERM}]" in stderr


@needs_landlock
@pytest.mark.parametrize(
    "call", ["shmget(0, 4096, 0o1600)", "semget(0, 1, 0o1600)", "msgget(0, 0o1600)"]
)
def test_denies_system_v_ipc(tmp_path: Path, call: str) -> None:
    code = (
        "import ctypes\n"
        "libc = ctypes.CDLL(None, use_errno=True)\n"
        f"print(libc.{call}, ctypes.get_errno())\n"
    )
    returncode, stdout, stderr = _jail(tmp_path, code)
    assert returncode == 0, stderr
    assert stdout.split() == ["-1", str(errno.EPERM)]


@needs_landlock
def test_traceback_starts_at_the_jailed_code(tmp_path: Path) -> None:
    returncode, _, stderr = _jail(tmp_path, "x = 1\n1 / 0\n")
    assert returncode == 1
    assert stderr == (
        "Traceback (most recent call last):\n"
        f'  File "{tmp_path}/codejail-home/jailed_code", line 2, in <module>\n'
        "    1 / 0\n"
        "    ~~^~~\n"
        "ZeroDivisionError: division by zero\n"
    )


def test_refuses_to_run_without_tmpdir(tmp_path: Path) -> None:
    returncode, stdout, stderr = _jail(tmp_path, "print('ran')", tmpdir=None)
    assert returncode != 0
    assert "ran" not in stdout
    assert "refusing to run unconfined: TMPDIR is not set" in stderr


def test_refuses_a_tmpdir_outside_the_run(tmp_path: Path) -> None:
    returncode, stdout, stderr = _jail(tmp_path, "print('ran')", tmpdir="/tmp")
    assert returncode != 0
    assert "ran" not in stdout
    assert "is not a directory in the run's" in stderr
