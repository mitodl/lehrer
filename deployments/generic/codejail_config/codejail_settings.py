"""codejail settings for this deployment.

The image installs this module as codejailservice.deployment_settings and points
FLASK_APP_SETTINGS at DeploymentConfig. codejailservice's own ProductionConfig
switches every resource limit off.
"""

from codejailservice.config import ProductionConfig


class DeploymentConfig(ProductionConfig):
    """ProductionConfig with resource limits on jailed code."""

    CODE_JAIL = {
        **ProductionConfig.CODE_JAIL,
        # Runs the sandbox interpreter under Landlock and seccomp, which the
        # image installs; the 01-sandbox sudoers file lets the service user
        # run no other interpreter as the sandbox user.
        "python_bin": "/sandbox/venv/bin/codejail-confine",
        "limits": {
            # Processes and threads per UID. codejail sets it in the child it
            # starts for each run, so sudo's fork is checked against everything
            # the service user owns (gunicorn included) and jailed code against
            # everything the sandbox user owns. The count is per user namespace:
            # run the container in its own (hostUsers: false in Kubernetes), or
            # every container on the host with the same UIDs shares it, and
            # processes that jailed code leaves behind block them all.
            "NPROC": 150,
            # CPU seconds per process.
            "CPU": 4,
            # Wall-clock seconds before codejail kills the jailed process group.
            # The LMS stops waiting after 3.5 s
            # (CODE_JAIL_REST_SERVICE_READ_TIMEOUT), so a longer run is
            # already an error for the learner.
            "REALTIME": 4,
            # No address-space cap: OpenBLAS reserves address space in
            # proportion to the node's CPUs, so numpy fails at 1 GiB. The
            # container's memory limit bounds memory instead; reaching it can
            # restart the whole container, dropping its other runs.
            "VMEM": 0,
            # Bytes a jailed process may write to one file (its temp directory).
            "FSIZE": 10485760,
            # codejail's proxy process is not thread-safe.
            "PROXY": 0,
        },
    }
