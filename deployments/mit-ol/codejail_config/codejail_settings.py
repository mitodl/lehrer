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
        "limits": {
            # Processes and threads per UID on the node. codejail sets it before
            # sudo, so it caps both the service user (gunicorn and sudo in every
            # codejail pod on the node) and the sandbox user. 30 already failed
            # sudo with 8 concurrent runs.
            "NPROC": 150,
            # CPU seconds per process.
            "CPU": 4,
            # Wall-clock seconds before codejail kills the jailed process group.
            # The LMS stops waiting after 3.5 s
            # (CODE_JAIL_REST_SERVICE_READ_TIMEOUT), so a longer run is
            # already an error for the learner.
            "REALTIME": 4,
            # No address-space cap: OpenBLAS reserves address space in
            # proportion to the node's CPUs, so numpy fails at 1 GiB. The pod's
            # memory limit bounds memory instead.
            "VMEM": 0,
            # Bytes a jailed process may write to one file (its temp directory).
            "FSIZE": 10485760,
            # codejail's proxy process is not thread-safe.
            "PROXY": 0,
        },
    }
