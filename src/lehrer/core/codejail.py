"""Generic codejail service build for Open edX operators."""

import shlex

import dagger
import yaml
from dagger import dag, function, object_type

from lehrer.core.build_manifest import BuildManifest
from lehrer.core.pip_compile_bridge import python_deps_install_script

# openedx-platform 3ae28f70ba5 ("feat!: remove local codejail") deleted
# requirements/edx-sandbox. Its parent is the last commit that still carries
# the frozen per-release exports (quince through verawood).
EDX_SANDBOX_RELEASES_URL = (
    "https://raw.githubusercontent.com/openedx/openedx-platform/"
    "f6c4a7f3898f05b09394efa26bf2905f0e848a54/requirements/edx-sandbox/releases"
)
# Where the master sandbox requirements moved: a standalone uv project.
CODEJAIL_SERVICE_SANDBOX_URL = (
    "https://raw.githubusercontent.com/openedx/codejail-service/main/"
    "requirements/sandbox"
)
# UIDs and GIDs of the sandbox user and of the service user that calls sudo.
# RLIMIT_NPROC counts every process and thread a UID owns in its user
# namespace, and codejail sets it before running sudo, so both users count it.
# Without a user namespace per container, a common UID such as 1000 would count
# the host's or other containers' processes. They stay below 65536 because a
# Kubernetes pod with hostUsers: false maps only that many IDs.
SANDBOX_ID = 51873
SANDBOX_CALLER_ID = 51874
# Imported by every interpreter that runs from the sandbox venv, jailed code
# included (codejail's `python -E` ignores PYTHON* variables, not
# sitecustomize). sudo clears the environment, so this is where the thread
# caps can be set. OpenBLAS otherwise starts one thread per node CPU, and
# RLIMIT_NPROC and RLIMIT_CPU count every thread.
#
# It also takes the network away from jailed code. Jailed code shares the
# pod's network namespace with the service, and a Kubernetes NetworkPolicy
# only starts applying some time after the pod does, so the sandbox user gets
# a seccomp filter of its own: socket() fails with EACCES for anything but
# AF_UNIX, io_uring (which can open sockets without calling socket()) and the
# keyring calls are refused, and a syscall from any other ABI kills the
# process.
#
# Other sandbox-UID processes run without that filter: codejail's cleanup
# `find` after each run, and every jailed interpreter until it reaches this
# file. On nodes with kernel.yama.ptrace_scope 0 (seen on Amazon Linux 2023 EKS nodes), jailed
# code could ptrace one of them or write its /proc/<pid>/mem and get the
# network back. So jailed code first enters a Landlock domain (ABI 6, Linux
# 6.12+): a process in it can't ptrace, read or write the memory of, or signal
# anything outside it, and can't connect or bind TCP. Both carry over to every
# process jailed code starts, and nothing can lift them. The service runs from
# this venv too, so they only go on for the sandbox UID. If either can't be
# installed, the jailed process exits rather than running unconfined.
_SANDBOX_SITECUSTOMIZE_TEMPLATE = """\
import os

for _variable in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS"):
    os.environ.setdefault(_variable, "1")


def _confine() -> None:
    import ctypes
    import errno
    import platform
    import socket

    # Audit arch, socket, io_uring_setup, add_key, request_key, keyctl.
    arch, socket_nr, io_uring_setup_nr, *key_nrs = {
        "x86_64": (0xC000003E, 41, 425, 248, 249, 250),
        "aarch64": (0xC00000B7, 198, 425, 217, 218, 219),
    }[platform.machine()]
    add_key_nr, request_key_nr, keyctl_nr = key_nrs
    load = 0x20  # BPF_LD | BPF_W | BPF_ABS
    jeq = 0x15  # BPF_JMP | BPF_JEQ | BPF_K
    jge = 0x35  # BPF_JMP | BPF_JGE | BPF_K
    ret = 0x06  # BPF_RET | BPF_K
    allow = 0x7FFF0000
    deny = 0x00050000 | errno.EACCES
    kill = 0x80000000
    # Offsets into struct seccomp_data: nr 0, arch 4, low half of args[0] 16.
    # Jump targets count from the instruction after the jump.
    # The keyring calls are refused because request_key("dns_resolver", ...)
    # has the host run a DNS lookup for the caller where that upcall is set up.
    program = [
        (load, 0, 0, 4),
        (jeq, 0, 12, arch),  # another ABI: kill
        (load, 0, 0, 0),
        (jge, 10, 0, 0x40000000),  # x32 syscall: kill
        (jeq, 7, 0, io_uring_setup_nr),  # deny
        (jeq, 6, 0, add_key_nr),  # deny
        (jeq, 5, 0, request_key_nr),  # deny
        (jeq, 4, 0, keyctl_nr),  # deny
        (jeq, 1, 0, socket_nr),
        (ret, 0, 0, allow),
        (load, 0, 0, 16),  # socket()'s domain
        (jeq, 1, 0, socket.AF_UNIX),  # allow
        (ret, 0, 0, deny),
        (ret, 0, 0, allow),
        (ret, 0, 0, kill),
    ]

    class SockFilter(ctypes.Structure):
        _fields_ = [
            ("code", ctypes.c_uint16),
            ("jt", ctypes.c_uint8),
            ("jf", ctypes.c_uint8),
            ("k", ctypes.c_uint32),
        ]

    class SockFprog(ctypes.Structure):
        _fields_ = [
            ("len", ctypes.c_uint16),
            ("filter", ctypes.POINTER(SockFilter)),
        ]

    class LandlockRulesetAttr(ctypes.Structure):
        _fields_ = [
            ("handled_access_fs", ctypes.c_uint64),
            ("handled_access_net", ctypes.c_uint64),
            ("scoped", ctypes.c_uint64),
        ]

    filters = (SockFilter * len(program))(*program)
    fprog = SockFprog(len(program), filters)
    libc = ctypes.CDLL(None, use_errno=True)
    pr_set_no_new_privs, pr_set_seccomp, seccomp_mode_filter = 38, 22, 2
    one, zero = ctypes.c_ulong(1), ctypes.c_ulong(0)
    if libc.prctl(pr_set_no_new_privs, one, zero, zero, zero) != 0:
        raise OSError(ctypes.get_errno(), "PR_SET_NO_NEW_PRIVS")

    # Same numbers on x86_64 and aarch64.
    create_ruleset_nr, restrict_self_nr = 444, 446
    create_ruleset_version = 1
    abi = libc.syscall(create_ruleset_nr, None, ctypes.c_size_t(0),
                       ctypes.c_uint32(create_ruleset_version))
    if abi < 6:
        raise OSError(ctypes.get_errno(), f"Landlock ABI {abi}, need 6")
    ruleset = LandlockRulesetAttr(
        handled_access_fs=0,
        handled_access_net=0b11,  # BIND_TCP, CONNECT_TCP; no rules allow either
        scoped=0b11,  # abstract unix sockets, signals
    )
    ruleset_fd = libc.syscall(create_ruleset_nr, ctypes.byref(ruleset),
                              ctypes.c_size_t(ctypes.sizeof(ruleset)),
                              ctypes.c_uint32(0))
    if ruleset_fd < 0:
        raise OSError(ctypes.get_errno(), "landlock_create_ruleset")
    try:
        if libc.syscall(restrict_self_nr, ruleset_fd, ctypes.c_uint32(0)) != 0:
            raise OSError(ctypes.get_errno(), "landlock_restrict_self")
    finally:
        os.close(ruleset_fd)

    fprog_pointer = ctypes.cast(ctypes.pointer(fprog), ctypes.c_void_p)
    if libc.prctl(pr_set_seccomp, ctypes.c_ulong(seccomp_mode_filter),
                  fprog_pointer, zero, zero) != 0:
        raise OSError(ctypes.get_errno(), "PR_SET_SECCOMP")


if os.getuid() == {sandbox_uid}:
    try:
        _confine()
    except BaseException as _error:
        try:
            os.write(2, f"sandbox confinement failed: {_error!r}\\n".encode())
        finally:
            os._exit(1)
"""


def sandbox_sitecustomize(sandbox_uid: int) -> str:
    """Render the sandbox venv's sitecustomize.py for a sandbox UID.

    :param sandbox_uid: UID whose processes get the network filter.
    :returns: Source of sitecustomize.py.
    :rtype: str
    """
    return _SANDBOX_SITECUSTOMIZE_TEMPLATE.replace("{sandbox_uid}", str(sandbox_uid))


SANDBOX_SITECUSTOMIZE = sandbox_sitecustomize(SANDBOX_ID)
# Required file in a deployment's codejail_config: a Python module defining a
# DeploymentConfig class, which the service loads in place of its own settings.
CODEJAIL_SETTINGS_FILE = "codejail_settings.py"


def source_patch_script(
    *, path_expr: str, old: str, new: str, fixed_marker: str, name: str
) -> str:
    """Return a Python script that replaces ``old`` with ``new`` in one file.

    The script is a no-op when the file already contains ``fixed_marker``
    (upstream shipped the fix) or ``new`` (the patch already ran), and exits non-zero
    unless ``old`` occurs exactly once, so a changed upstream file fails the
    build instead of shipping unpatched.

    :param path_expr: Python expression evaluating to the file's path.
    :param old: Text to replace.
    :param new: Replacement text.
    :param fixed_marker: Text whose presence means no patch is needed.
    :param name: Name of the fix, used in the failure message.
    :returns: Source for ``python -c``.
    :rtype: str
    """
    failure = f" does not contain {old!r} exactly once; update the {name} fix"
    return f"""\
import importlib.util
import pathlib
import sys

path = pathlib.Path({path_expr})
source = path.read_text()
if {fixed_marker!r} in source or {new!r} in source:
    sys.exit(0)
if source.count({old!r}) != 1:
    sys.exit(str(path) + {failure!r})
path.write_text(source.replace({old!r}, {new!r}))
"""


# edx-codejail starts `sudo -u <sandbox user>` with env={}, and Debian trixie's
# sudo 1.9.16p2-3+deb13u5 segfaults on an empty environment, so every jailed
# run exits with status -11. glibc strips TMPDIR and LD_* from a setuid
# program's environment, so the replacement must be a variable glibc keeps;
# sudo's env_reset then drops it before the jailed code runs. Fixed upstream in
# https://github.com/openedx/codejail/pull/347 (JAILED_PROCESS_ENV).
CODEJAIL_EMPTY_ENV_FIX = source_patch_script(
    path_expr='importlib.util.find_spec("codejail.jail_code").origin',
    old="env={}, slug=slug",
    new='env={"CODEJAIL": "1"}, slug=slug',
    fixed_marker="JAILED_PROCESS_ENV",
    name="codejail empty-environment",
)

# codejailservice reads payload["unsafely"] as a required key, but
# openedx-platform master's remote-exec client stopped sending it when local
# codejail was removed (xblocks-core 3.0.0), so every request from a master LMS
# fails with KeyError and a 500. codejailservice is deprecated after Ulmo and
# won't get this fix upstream.
CODEJAIL_SERVICE_UNSAFELY_FIX = source_patch_script(
    path_expr='"/codejail/codejailservice/routes/code_exec_service.py"',
    old='unsafely = payload["unsafely"]',
    new='unsafely = payload.get("unsafely")',
    fixed_marker='payload.get("unsafely")',
    name="codejailservice optional unsafely",
)

# codejail kills a run at REALTIME by its process group, so processes jailed
# code moves into a new session survive, and while they sleep RLIMIT_CPU never
# fires. They hold the sandbox user's NPROC quota until the container restarts,
# and once it is full every jailed run fails. Each run kills them first: every
# legitimate run ends within its REALTIME, so a sandbox process older than
# twice the longest REALTIME (overrides included) is left over. With REALTIME
# off anywhere the age says nothing, so nothing is killed. pkill sees only the
# container's own processes; the image's sudoers lets the service user run it.
CODEJAIL_REAP_LEFTOVERS_MARKER = "# lehrer: kill sandbox processes left over"
CODEJAIL_REAP_LEFTOVERS_FIX = source_patch_script(
    path_expr='importlib.util.find_spec("codejail.jail_code").origin',
    old="        # Run the subprocess.\n",
    new=f"""\
        {CODEJAIL_REAP_LEFTOVERS_MARKER} by earlier runs.
        _realtimes = [LIMITS["REALTIME"]] + [
            _overrides.get("REALTIME", LIMITS["REALTIME"])
            for _overrides in LIMIT_OVERRIDES.values()
        ]
        if user and all(_realtimes):
            import subprocess

            subprocess.call(
                ["sudo", "pkill", "-9", "-u", user,
                 "--older", str(2 * max(_realtimes) + 1)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )

        # Run the subprocess.
""",
    fixed_marker=CODEJAIL_REAP_LEFTOVERS_MARKER,
    name="codejail leftover-process reaper",
)


def require_codejail_settings(config_entries: list[str]) -> None:
    """Fail unless a deployment's codejail_config ships its settings module.

    codejailservice's own settings switch every resource limit off, so a
    deployment without its own would run jailed code unlimited.

    :param config_entries: File names in the deployment's codejail_config.
    :raises ValueError: When codejail_settings.py is missing.
    """
    if CODEJAIL_SETTINGS_FILE not in config_entries:
        msg = (
            f"codejail_config has no {CODEJAIL_SETTINGS_FILE}: it must define "
            "DeploymentConfig with resource limits for jailed code (see "
            "docs/creating-a-deployment.md)"
        )
        raise ValueError(msg)


@object_type
class OpenedxCodejail:
    """Build the codejail sandboxed execution service for Open edX.

    Usage::

        dagger call codejail build \\
          --release-name sumac \\
          --codejail-config ./my-operator/codejail_config
    """

    @function
    async def build(
        self,
        release_name: str = "master",
        python_version: str | None = None,
        codejail_config: dagger.Directory | None = None,
        build_manifest: dagger.File | None = None,
    ) -> dagger.Container:
        """Build codejail service container

        The codejail service provides a sandboxed Python execution environment
        for Open edX. It runs student-submitted code in a secure container.

        Args:
            release_name: Open edX release name (e.g., master, sumac, redwood)
            python_version: Python version to use (default: the manifest's
                release_python for this release, else master=3.12, others=3.11)
            codejail_config: Directory containing the 01-sandbox sudoers file and
                codejail_settings.py
            build_manifest: Optional ``build_manifest.yaml``, read only for
                its ``release_python`` map


        Returns:
            Built codejail container
        """
        return await self._build(
            release_name=release_name,
            python_version=python_version,
            codejail_config=codejail_config,
            build_manifest=build_manifest,
        )

    async def _build(
        self,
        release_name: str = "master",
        python_version: str | None = None,
        codejail_config: dagger.Directory | None = None,
        build_manifest: dagger.File | None = None,
    ) -> dagger.Container:
        """Assemble the codejail container (shared by ``build`` and ``test``).

        Kept undecorated so other methods can ``await`` it: the ``@function``
        decorator's type erases the coroutine return, making a decorated
        ``build`` un-awaitable from within the module.
        """
        # Default to codejail_config directory if not provided
        if codejail_config is None:
            raise ValueError(
                "codejail_config is required — pass the directory containing the "
                f"01-sandbox sudoers file and {CODEJAIL_SETTINGS_FILE} "
                "(see your operator config) "
                "(e.g. --codejail-config /path/to/codejail_config)"
            )

        # Explicit arg > manifest release_python > 3.12-for-master/3.11 fallback,
        # the same order the platform build uses. A release's sandbox pins
        # follow its Python floor (verawood's need 3.12).
        if python_version is None and build_manifest is not None:
            manifest = BuildManifest.model_validate(
                yaml.safe_load(await build_manifest.contents())
            )
            python_version = manifest.release_python.get(release_name)
        if python_version is None:
            python_version = "3.12" if release_name == "master" else "3.11"

        # Start with Python slim image
        container = (
            dag.container()
            .from_(f"python:{python_version}-slim-trixie")
            .with_exec(["bash", "-c", "echo 'shell configured'"], use_entrypoint=True)
            .with_env_variable("DEBIAN_FRONTEND", "noninteractive")
            .with_env_variable("DEBCONF_NONINTERACTIVE_SEEN", "true")
        )

        # Define codejail environment variables
        container = (
            container.with_env_variable("CODEJAIL_GROUP", "sandbox")
            .with_env_variable("CODEJAIL_SANDBOX_CALLER", "debian")
            .with_env_variable("CODEJAIL_USER", "sandbox")
            .with_env_variable("CODEJAIL_VENV", "/sandbox/venv")
            .with_env_variable("OPEN_EDX_RELEASE", release_name)
            .with_env_variable("OPEN_EDX_BRANCH", release_name)
        )

        # Install system dependencies and create users
        container = (
            container.with_exec(["apt-get", "update"])
            .with_exec(
                [
                    "apt",
                    "install",
                    "-y",
                    "--no-install-recommends",
                    "build-essential",
                    "curl",
                    "python3-virtualenv",
                    "python3-pip",
                    "git",
                    "sudo",
                    "libxslt-dev",
                    # codejail runs `sudo pkill` to stop jailed code that runs
                    # past its time limit.
                    "procps",
                ]
            )
            .with_exec(["apt", "clean"])
            .with_exec(["rm", "-rf", "/var/lib/apt/lists/*"])
        )

        # Create virtualenv
        container = container.with_exec(
            [
                "virtualenv",
                "-p",
                f"python{python_version}",
                "--always-copy",
                "/sandbox/venv",
            ]
        )

        # Create sandbox user and group
        container = (
            container.with_exec(["addgroup", "--gid", str(SANDBOX_ID), "sandbox"])
            .with_exec(
                [
                    "adduser",
                    "--disabled-login",
                    "--disabled-password",
                    "--uid",
                    str(SANDBOX_ID),
                    "sandbox",
                    "--ingroup",
                    "sandbox",
                ]
            )
            .with_exec(["addgroup", "--gid", str(SANDBOX_CALLER_ID), "debian"])
            .with_exec(
                [
                    "adduser",
                    "--disabled-login",
                    "--disabled-password",
                    "--uid",
                    str(SANDBOX_CALLER_ID),
                    "debian",
                    "--ingroup",
                    "debian",
                ]
            )
        )
        # /sandbox/venv stays owned by root: the sandbox user only needs to read
        # and execute it, as in codejail's documented setup.

        # Update PATH to use virtualenv. VIRTUAL_ENV is also needed by any
        # `uv sync --active` call below (python_deps_install_script's
        # uv.lock path) -- it targets that env var, not just PATH.
        container = container.with_env_variable(
            "PATH", "/sandbox/venv/bin:/usr/local/bin:/usr/bin:/bin"
        ).with_env_variable("VIRTUAL_ENV", "/sandbox/venv")

        # Clone codejail service
        container = container.with_workdir("/codejail").with_exec(
            [
                "git",
                "clone",
                "https://github.com/eduNEXT/codejailservice/",
                "--branch",
                "main",
                "--depth",
                "1",
                "/codejail",
            ]
        )

        # Copy sudoers configuration
        sudoers_file = codejail_config.file("01-sandbox")
        container = container.with_file("/etc/sudoers.d/01-sandbox", sudoers_file)

        require_codejail_settings(await codejail_config.entries())
        container = container.with_file(
            "/codejail/codejailservice/deployment_settings.py",
            codejail_config.file(CODEJAIL_SETTINGS_FILE),
        ).with_env_variable(
            "FLASK_APP_SETTINGS",
            "codejailservice.deployment_settings.DeploymentConfig",
        )

        # Install dependencies. codejailservice has no uv.lock today (plain
        # pip-compile requirements/), but sourcing it through the same
        # uv.lock-vs-legacy bridge as every other Python build here means
        # this keeps working with no lehrer change if that ever changes --
        # see python_deps_install_script.
        container = container.with_exec(
            [
                "sh",
                "-c",
                python_deps_install_script(
                    workdir="/codejail",
                    legacy_requirements=["requirements/base.txt"],
                    ensure_uv=True,
                ),
            ]
        ).with_exec(["pip", "install", "--no-cache-dir", "gunicorn"])

        # Install the sandbox requirements in the virtualenv.
        #
        # Named releases read their frozen per-release export. master syncs
        # codejail-service's sandbox uv project. --inexact on that sync is
        # required: codejailservice's own requirements/base.txt and gunicorn
        # (installed above, into this same /sandbox/venv) aren't part of the
        # sandbox project's uv.lock, and a plain sync would prune them back
        # out, leaving the image without its gunicorn entrypoint.
        if release_name != "master":
            sandbox_req_url = f"{EDX_SANDBOX_RELEASES_URL}/{release_name}.txt"
            install_sandbox_reqs = (
                f"pip install --no-cache-dir -r {shlex.quote(sandbox_req_url)}"
            )
        else:
            pyproject_url = f"{CODEJAIL_SERVICE_SANDBOX_URL}/pyproject.toml"
            lock_url = f"{CODEJAIL_SERVICE_SANDBOX_URL}/uv.lock"
            install_sandbox_reqs = (
                "set -eu && "
                "mkdir -p /tmp/sandbox-uv && cd /tmp/sandbox-uv && "
                f"curl -fsSL -o pyproject.toml {shlex.quote(pyproject_url)} && "
                f"curl -fsSL -o uv.lock {shlex.quote(lock_url)} && "
                "pip install --quiet uv && "
                # --compile-bytecode: codejail runs `python -B`, so without
                # shipped .pyc files every run recompiles numpy and sympy.
                "uv sync --no-cache --locked --active --no-install-project --inexact "
                "--compile-bytecode && "
                # uv is only a build tool; keep it out of the venv that runs
                # course code.
                "pip uninstall --quiet --yes uv"
            )

        container = (
            container.with_exec(
                [
                    "bash",
                    "-c",
                    f"source /sandbox/venv/bin/activate && "
                    f"{install_sandbox_reqs} && "
                    f"deactivate",
                ]
            )
            .with_new_file(
                f"/sandbox/venv/lib/python{python_version}/site-packages/"
                "sitecustomize.py",
                SANDBOX_SITECUSTOMIZE,
            )
            .with_exec(["/sandbox/venv/bin/python", "-c", CODEJAIL_EMPTY_ENV_FIX])
            .with_exec(["/sandbox/venv/bin/python", "-c", CODEJAIL_REAP_LEFTOVERS_FIX])
            .with_exec(
                ["/sandbox/venv/bin/python", "-c", CODEJAIL_SERVICE_UNSAFELY_FIX]
            )
        )

        # Set permissions and ownership
        container = container.with_exec(
            ["chmod", "0440", "/etc/sudoers.d/01-sandbox"]
        ).with_exec(["chown", "-R", "debian:debian", "/codejail"])

        # Switch to debian user
        container = container.with_user("debian")

        # Start one interpreter as the sandbox user before the service. Its
        # sitecustomize exits non-zero when it can't confine jailed code (e.g.
        # a kernel without Landlock ABI 6), so the container exits and never
        # becomes ready, rather than serving and failing every grading run.
        container = container.with_entrypoint(
            [
                "sh",
                "-c",
                'sudo -u sandbox /sandbox/venv/bin/python -c pass && exec "$@"',
                "sh",
            ]
        ).with_default_args(
            [
                "gunicorn",
                "-b",
                "0.0.0.0:8000",
                "--workers",
                "2",
                "--max-requests=1000",
                "wsgi",
            ]
        )

        return container

    @function
    async def test(
        self,
        release_name: str = "master",
        python_version: str | None = None,
        codejail_config: dagger.Directory | None = None,
        test_paths: list[str] | None = None,
        build_manifest: dagger.File | None = None,
    ) -> str:
        """Run the codejailservice test suite inside the built image.

        The codejail suite is small, so it runs wholesale in the same container
        a build produces — verifying the service actually imports and passes its
        own tests under the release's pinned sandbox requirements, rather than
        only that the image assembles.

        Args:
            release_name: Open edX release name (e.g., master, sumac, redwood).
            python_version: Python version (default: as for ``build``).
            codejail_config: Directory containing the 01-sandbox sudoers file and
                codejail_settings.py.
            test_paths: pytest target paths (default: auto-discover from the repo
                root at ``/codejail``).
            build_manifest: Optional ``build_manifest.yaml`` (see ``build``).

        Returns:
            The pytest stdout (a failing suite exits non-zero and fails the call).
        """
        container = await self._build(
            release_name=release_name,
            python_version=python_version,
            codejail_config=codejail_config,
            build_manifest=build_manifest,
        )
        # Install as root (system site-packages), then drop back to the
        # non-root `debian` user the service actually runs as, so the suite
        # runs under the same permissions as production rather than masking
        # permission issues by running as root.
        return await (
            container.with_user("root")
            .with_workdir("/codejail")
            .with_exec(
                [
                    "sh",
                    "-c",
                    "if [ -f requirements/test.txt ]; then "
                    "pip install --no-cache-dir -r requirements/test.txt; "
                    "else pip install --no-cache-dir pytest; fi",
                ]
            )
            .with_user("debian")
            .with_exec(
                [
                    "python",
                    "-m",
                    "pytest",
                    *(test_paths if test_paths is not None else []),
                ]
            )
            .stdout()
        )
