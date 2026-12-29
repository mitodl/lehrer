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
SANDBOX_SITECUSTOMIZE = """\
import os

for _variable in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS"):
    os.environ.setdefault(_variable, "1")
"""
# Required file in a deployment's codejail_config: a Python module defining a
# DeploymentConfig class, which the service loads in place of its own settings.
CODEJAIL_SETTINGS_FILE = "codejail_settings.py"
SANDBOX_PYTHON = "/sandbox/venv/bin/python"
# Where the image installs codejail_confine.py, run by SANDBOX_PYTHON. A
# deployment's codejail settings point python_bin here, and its sudoers lets
# the service user run only this as the sandbox user, so jailed code runs under
# Landlock and seccomp. Our EKS nodes have no AppArmor, which codejail's
# documented setup relies on.
CODEJAIL_CONFINE_PATH = "/sandbox/venv/bin/codejail-confine"
CODEJAIL_CONFINE_SOURCE = "src/lehrer/core/codejail_confine.py"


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
            .with_new_file(
                CODEJAIL_CONFINE_PATH,
                # -I keeps the run's directory and PYTHON* variables out of
                # the wrapper's imports; -B is codejail's own flag.
                f"#!{SANDBOX_PYTHON} -IB\n"
                + await dag.current_module()
                .source()
                .file(CODEJAIL_CONFINE_SOURCE)
                .contents(),
                permissions=0o755,
            )
        )

        # Set permissions and ownership
        container = container.with_exec(
            ["chmod", "0440", "/etc/sudoers.d/01-sandbox"]
        ).with_exec(["chown", "-R", "debian:debian", "/codejail"])

        # Switch to debian user
        container = container.with_user("debian")

        # Set entrypoint
        container = container.with_entrypoint(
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
