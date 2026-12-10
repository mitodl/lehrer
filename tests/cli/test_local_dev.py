from __future__ import annotations

import ast
import json
import os
import re
import socket
import subprocess
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest
import yaml

from lehrer.bootstrap.spec import STEPS as BOOTSTRAP_STEPS
from lehrer.bootstrap.spec import BootstrapSpec
from lehrer.bootstrap.spec import load as load_bootstrap_spec
from lehrer.cli import _paths, local_dev
from lehrer.core.mfe_config import BuildConfig


def _cluster_json(nodes_running: list[bool]) -> str:
    return json.dumps(
        [
            {
                "name": local_dev.CLUSTER,
                "nodes": [{"State": {"Running": running}} for running in nodes_running],
            }
        ]
    )


class TestClusterState:
    def test_absent_when_no_cluster_matches(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(local_dev, "capture", lambda *a, **k: "[]")
        assert local_dev._cluster_state() == "absent"

    def test_absent_on_unparseable_output(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(local_dev, "capture", lambda *a, **k: "not json")
        assert local_dev._cluster_state() == "absent"

    def test_stopped_when_no_nodes_running(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            local_dev, "capture", lambda *a, **k: _cluster_json([False, False])
        )
        assert local_dev._cluster_state() == "stopped"

    def test_running_when_all_nodes_running(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            local_dev, "capture", lambda *a, **k: _cluster_json([True, True])
        )
        assert local_dev._cluster_state() == "running"

    def test_partial_when_some_nodes_running(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            local_dev, "capture", lambda *a, **k: _cluster_json([True, False])
        )
        assert local_dev._cluster_state() == "partial"


class TestRequiredHostPorts:
    def test_parses_host_side_of_port_mappings(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path
    ) -> None:
        config = tmp_path / "k3d-config.yaml"
        config.write_text(
            "ports:\n- port: 8000:80\n  nodeFilters: [loadbalancer]\n- port: 8090:80\n"
        )
        monkeypatch.setattr(local_dev._paths, "k3d_config", lambda: config)
        assert local_dev._required_host_ports() == [8000, 8090]

    def test_no_ports_returns_empty_list(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path
    ) -> None:
        config = tmp_path / "k3d-config.yaml"
        config.write_text("metadata:\n  name: lehrer-dev\n")
        monkeypatch.setattr(local_dev._paths, "k3d_config", lambda: config)
        assert local_dev._required_host_ports() == []


class TestPortPairs:
    def test_parses_both_sides(self, monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
        config = tmp_path / "k3d-config.yaml"
        config.write_text("ports:\n- port: 8000:8000\n- port: 8090:80\n")
        monkeypatch.setattr(local_dev._paths, "k3d_config", lambda: config)
        assert local_dev._port_pairs() == [(8000, 8000), (8090, 80)]


def _loadbalancer_json(port_mappings: dict[str, list[str]]) -> str:
    return json.dumps(
        [
            {
                "name": local_dev.CLUSTER,
                "nodes": [
                    {"role": "server", "portMappings": {}},
                    {
                        "role": "loadbalancer",
                        "portMappings": {
                            container: [
                                {"HostIp": "", "HostPort": host} for host in hosts
                            ]
                            for container, hosts in port_mappings.items()
                        },
                    },
                ],
            }
        ]
    )


class TestStaleLoadbalancerPorts:
    @pytest.fixture
    def printed(self, monkeypatch: pytest.MonkeyPatch, tmp_path) -> list[str]:
        config = tmp_path / "k3d-config.yaml"
        config.write_text("ports:\n- port: 8000:8000\n- port: 8090:80\n")
        monkeypatch.setattr(local_dev._paths, "k3d_config", lambda: config)
        lines: list[str] = []
        monkeypatch.setattr("builtins.print", lambda *a: lines.append(" ".join(a)))
        return lines

    def test_reads_host_to_loadbalancer_mappings(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            local_dev,
            "capture",
            lambda *a, **k: _loadbalancer_json(
                {"6443/tcp": ["46169"], "80/tcp": ["8000", "8090"]}
            ),
        )
        assert local_dev._loadbalancer_port_mappings() == {
            46169: 6443,
            8000: 80,
            8090: 80,
        }

    def test_warns_on_a_cluster_from_the_old_mapping(
        self, monkeypatch: pytest.MonkeyPatch, printed: list[str]
    ) -> None:
        monkeypatch.setattr(
            local_dev,
            "capture",
            lambda *a, **k: _loadbalancer_json({"80/tcp": ["8000", "8090"]}),
        )
        local_dev._warn_on_stale_loadbalancer_ports()
        assert "8000 -> 80 (want 8000)" in printed[0]
        assert "8090" not in printed[0]
        assert "lehrer dev teardown && lehrer dev setup" in printed[0]

    def test_warns_when_a_required_host_port_is_unmapped(
        self, monkeypatch: pytest.MonkeyPatch, printed: list[str]
    ) -> None:
        # A cluster created before 8000 got a mapping at all binds only 8090.
        monkeypatch.setattr(
            local_dev,
            "capture",
            lambda *a, **k: _loadbalancer_json({"80/tcp": ["8090"]}),
        )
        local_dev._warn_on_stale_loadbalancer_ports()
        assert "8000 -> unmapped (want 8000)" in printed[0]

    def test_silent_when_the_cluster_matches(
        self, monkeypatch: pytest.MonkeyPatch, printed: list[str]
    ) -> None:
        monkeypatch.setattr(
            local_dev,
            "capture",
            lambda *a, **k: _loadbalancer_json(
                {"8000/tcp": ["8000"], "80/tcp": ["8090"]}
            ),
        )
        local_dev._warn_on_stale_loadbalancer_ports()
        assert printed == []

    def test_silent_without_a_cluster(
        self, monkeypatch: pytest.MonkeyPatch, printed: list[str]
    ) -> None:
        monkeypatch.setattr(local_dev, "capture", lambda *a, **k: "[]")
        local_dev._warn_on_stale_loadbalancer_ports()
        assert printed == []


class TestTraefikEntrypoints:
    """k3d-config.yaml, traefik-config.yaml and lehrer-core.star must agree.

    A host port reaches a service only if the loadbalancer maps it to a Traefik
    exposedPort and an Ingress is pinned to that entrypoint by name. Nothing at
    runtime reports a mismatch: the request just 404s.
    """

    @pytest.fixture
    def entrypoints(self) -> dict[str, int]:
        doc = yaml.safe_load(_paths.traefik_config().read_text())
        ports = yaml.safe_load(doc["spec"]["valuesContent"])["ports"]
        return {name: spec["exposedPort"] for name, spec in ports.items()}

    def test_every_entrypoint_is_mapped_from_its_own_host_port(
        self, entrypoints: dict[str, int]
    ) -> None:
        # Asserting only that the entrypoint appears on the loadbalancer side
        # would pass on a swapped pair (8000:8010, 8010:8000), which routes
        # every LMS request to Studio and vice versa.
        mapped = dict(local_dev._port_pairs())
        assert {port: mapped.get(port) for port in entrypoints.values()} == {
            port: port for port in entrypoints.values()
        }

    def test_every_ingress_names_a_declared_entrypoint(
        self, entrypoints: dict[str, int]
    ) -> None:
        core = (_paths.local_dev_dir() / "lehrer-core.star").read_text()
        pinned = set(re.findall(r'_entrypoint_ingress\(namespace, "(\w+)"', core))
        assert pinned == set(entrypoints)

    def test_every_inline_ingress_names_a_known_entrypoint(
        self, entrypoints: dict[str, int]
    ) -> None:
        # `web` is the chart's own entrypoint, where the compiled Site
        # Projects land.
        core = (_paths.local_dev_dir() / "lehrer-core.star").read_text()
        named = set(re.findall(r"router\.entrypoints: (\w+)\\n", core))
        assert named
        assert named <= set(entrypoints) | {"web"}


class TestPortInUse:
    def test_bound_port_reports_in_use(self) -> None:
        # A loopback-only bind still blocks _port_in_use's own 0.0.0.0 bind
        # attempt on the same port (the wildcard address can't be bound while
        # any specific address already holds that port), so this avoids
        # binding to all interfaces in test code without weakening the check.
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as held:
            held.bind(("127.0.0.1", 0))
            held.listen(1)
            port = held.getsockname()[1]
            assert local_dev._port_in_use(port) is True

    def test_free_port_reports_not_in_use(self) -> None:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        assert local_dev._port_in_use(port) is False


class TestPreflightHostPorts:
    def test_raises_naming_busy_ports(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(local_dev, "_required_host_ports", lambda: [8000, 8090])
        monkeypatch.setattr(local_dev, "_port_in_use", lambda port: port == 8090)
        with pytest.raises(SystemExit, match="8090"):
            local_dev._preflight_host_ports()

    def test_passes_when_all_ports_free(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(local_dev, "_required_host_ports", lambda: [8000, 8090])
        monkeypatch.setattr(local_dev, "_port_in_use", lambda port: False)
        local_dev._preflight_host_ports()


def _deployments() -> list[Path]:
    root = _paths.repo_root() / "deployments"
    return [d for d in sorted(root.iterdir()) if (d / "mfe_slot_config").is_dir()]


def _manifest(name: str) -> dict[str, Any]:
    path = _paths.local_dev_dir() / "manifests" / "platform" / name
    return yaml.safe_load(path.read_text())


class TestAuthoringMfe:
    """Studio, the LMS and the legacy authoring MFE's build must agree.

    Studio raises ImproperlyConfigured on every page while
    COURSE_AUTHORING_MICROFRONTEND_URL is unset, and a bundle served somewhere
    other than its PUBLIC_PATH, or refused by the LMS's CORS check, loads as a
    blank page or a permanent logged-out state with nothing in the pod logs.
    """

    def test_studio_points_at_the_routed_prefix(self) -> None:
        cms = _manifest("configmap-cms.yaml")["data"]
        assert cms["COURSE_AUTHORING_MICROFRONTEND_URL"] == (
            cms["CMS_BASE_URL"] + "/authoring"
        )
        star = (_paths.local_dev_dir() / "lehrer-core.star").read_text()
        assert '"PUBLIC_PATH=/authoring/"' in star
        assert "--build-arg MFE_PATH=authoring" in star

    def test_the_route_is_on_studios_entrypoint_and_spares_its_api(self) -> None:
        # The Ingress object for the MFE, not the Deployment of the same name.
        star = (_paths.local_dev_dir() / "lehrer-core.star").read_text()
        ingress = re.search(
            r'kind: Ingress\\n"(?:(?!kind: ).)*?name: mfe-authoring\\n"'
            r"(?:(?!kind: ).)*",
            star,
            re.DOTALL,
        )
        assert ingress
        block = ingress.group(0)
        assert "router.entrypoints: cms\\n" in block
        paths = re.findall(r"path: (\S+)\\n\" \+\s+\"\s+pathType: (\w+)", block)
        # A Prefix of bare `/authoring` would also take Studio's
        # /authoring-api/ routes, since Traefik v2 prefix-matches strings.
        assert sorted(paths) == [("/authoring", "Exact"), ("/authoring/", "Prefix")]

    def test_lms_lets_studio_refresh_its_token(self) -> None:
        cms = _manifest("configmap-cms.yaml")["data"]
        lms = _manifest("configmap-lms.yaml")["data"]
        assert lms["ENABLE_CORS_HEADERS"] == "true"
        assert lms["CORS_ALLOW_CREDENTIALS"] == "true"
        assert cms["CMS_BASE_URL"] in json.loads(lms["CORS_ORIGIN_WHITELIST"])
        assert cms["CMS_BASE_URL"] in json.loads(lms["CSRF_TRUSTED_ORIGINS"])
        assert cms["CMS_BASE"] in json.loads(lms["LOGIN_REDIRECT_WHITELIST"])

    @pytest.mark.parametrize("deployment", _deployments(), ids=lambda d: d.name)
    def test_every_deployment_has_a_legacy_build_config(self, deployment: Path) -> None:
        legacy = deployment / "mfe_slot_config" / "legacy"
        BuildConfig.model_validate(
            yaml.safe_load((legacy / "build_config.yaml").read_text()) or {}
        )
        assert (legacy / "Footer.jsx").is_file()
        # lehrer-core.star loads <deploy_name>/ or default/ from here, and each
        # build_manifest cell's deployment name has to find one.
        manifest = yaml.safe_load((deployment / "build_manifest.yaml").read_text())
        for cell in manifest["cells"]:
            slot_dir = legacy / cell["deployment"]
            if not slot_dir.is_dir():
                slot_dir = legacy / "default"
            assert (slot_dir / "common-mfe-config.env.jsx").is_file(), cell


class TestProvisioningManifests:
    """Guard the CLI<->spec<->manifest coupling the provisioning Job depends on.

    The bootstrap spec names the Secret keys it reads, while the CLI (and
    lehrer-core.star's manage_secrets) creates that Secret from
    secret-defaults.yaml. Nothing at runtime would notice those drifting apart
    until the Job failed, so pin them here.
    """

    @pytest.mark.parametrize("deployment", _deployments(), ids=lambda d: d.name)
    def test_every_deployment_has_a_bootstrap_spec(self, deployment: Path) -> None:
        # Deployments are discovered by mfe_slot_config, not by provision/, so
        # that one missing the spec fails here instead of quietly dropping out
        # of the parametrisation.
        assert _paths.bootstrap_spec(deployment).is_file()

    @pytest.mark.parametrize("deployment", _deployments(), ids=lambda d: d.name)
    def test_every_deployment_spec_is_valid(self, deployment: Path) -> None:
        spec = load_bootstrap_spec(_paths.bootstrap_spec(deployment))
        assert spec.users and spec.oauth_applications and spec.waffle_flags

    @pytest.mark.parametrize("deployment", _deployments(), ids=lambda d: d.name)
    def test_secret_supplies_every_env_var_the_spec_reads(
        self, deployment: Path
    ) -> None:
        # Deliberately only users and oauth_applications. A
        # third_party_auth_providers or service_access_tokens row is inert
        # until its caller supplies the value (from_env_optional), so those
        # names are not in secret-defaults.yaml and asserting on them here
        # would fail by design.
        spec = load_bootstrap_spec(_paths.bootstrap_spec(deployment))
        read = {user.password_env for user in spec.users if user.password_env}
        for application in spec.oauth_applications:
            read |= {application.client_id_env, application.client_secret_env}
        provisioned = {key for key, _ in local_dev._load_secret_defaults()[0]}
        assert read <= provisioned

    def test_every_deployment_carries_what_generic_declares(self) -> None:
        """A shared object added to generic has to be added to the others too.

        The specs are duplicated rather than layered, so nothing but this stops
        a new waffle flag or OAuth application landing in generic alone and the
        other deployments silently losing it. Only this direction is asserted:
        a deployment carrying rows generic does not is the point of the split.
        """
        generic = _paths.repo_root() / "deployments" / "generic"
        shared = load_bootstrap_spec(_paths.bootstrap_spec(generic))
        for deployment in _deployments():
            if deployment == generic:
                continue
            spec = load_bootstrap_spec(_paths.bootstrap_spec(deployment))
            # Every step the model declares, not a hand-kept subset: a
            # shared row in a step this forgot would go missing from the
            # other deployments with nothing to catch it. The two
            # operator-specific steps are empty in generic today, so those
            # iterations assert nothing until one is not.
            for field in BootstrapSpec.model_fields:
                declared_value = getattr(shared, field)
                if not isinstance(declared_value, list):
                    # A single object (demo_course): carried means identical.
                    if declared_value is not None:
                        assert getattr(spec, field) == declared_value, (
                            f"{deployment.name} drops or changes the {field} "
                            "generic declares"
                        )
                    continue
                # Compared whole, not by name: a drifted `everyone` value or a
                # changed redirect_uri is the divergence duplication produces.
                carried = [item.model_dump() for item in getattr(spec, field)]
                for declared in getattr(shared, field):
                    assert declared.model_dump() in carried, (
                        f"{deployment.name} drops the {field} entry "
                        f"generic declares: {declared.model_dump()}"
                    )

    @pytest.mark.parametrize("deployment", _deployments(), ids=lambda d: d.name)
    def test_setup_reports_the_spec_superuser(self, deployment: Path) -> None:
        superuser = local_dev._bootstrap_superuser(deployment)
        assert superuser.superuser
        assert superuser.password_env

    @pytest.mark.parametrize(
        ("spec", "error"),
        [
            ("users: []\n", "declares no superuser"),
            (
                "users:\n- {username: a, email: a@example.com, superuser: true}\n",
                "needs a password_env",
            ),
        ],
    )
    def test_setup_refuses_a_spec_it_cannot_report(
        self,
        spec: str,
        error: str,
        tmp_path: Path,
    ) -> None:
        # A real deployment-shaped directory rather than a stubbed
        # _paths.bootstrap_spec, so the path join under test is the one that
        # runs.
        (tmp_path / "provision").mkdir()
        (tmp_path / "provision" / _paths.SPEC_NAME).write_text(spec)
        with pytest.raises(ValueError, match=error):
            local_dev._bootstrap_superuser(tmp_path)

    def test_setup_refuses_a_deployment_with_no_spec_before_touching_the_cluster(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A mistyped --deployment-config must not get as far as creating one.

        The spec is read at the very end of setup(), after the cluster,
        namespace and Secret exist, so without an up-front check a typo costs
        a half-built cluster and a traceback in place of the next-step output.
        """
        monkeypatch.setattr(local_dev, "check_deps", lambda **_: None)

        def _fail(*_: object, **__: object) -> None:
            msg = "setup reached the cluster with no spec to apply"
            raise AssertionError(msg)

        monkeypatch.setattr(local_dev, "_cluster_state", _fail)
        with pytest.raises(SystemExit, match="no bootstrap spec at"):
            local_dev.setup(deployment_config=str(tmp_path))

    @pytest.mark.parametrize("deployment", _deployments(), ids=lambda d: d.name)
    def test_the_spec_orders_the_broken_upstream_migrations_first(
        self, deployment: Path
    ) -> None:
        # edx-enterprise's blackboard.0025 and canvas.0041 ALTER these apps'
        # tables without depending on them, so on a fresh schema an unrestricted
        # migrate that reaches them first fails with "table doesn't exist".
        # Those apps' shared channel_integration.0001 has a foreign key to
        # enterprise without depending on it, so enterprise has to come first.
        # edx-submissions' 0006 cannot run on MariaDB at all, so it has to be
        # recorded before the full LMS migrate reaches it.
        spec = load_bootstrap_spec(_paths.bootstrap_spec(deployment))
        assert [(m.service, m.app_label, m.fake) for m in spec.migrate[:6]] == [
            ("lms", "enterprise", None),
            ("lms", "blackboard_channel", None),
            ("lms", "canvas_channel", None),
            ("lms", "submissions", "0006_mariadb_uuid_conversion"),
            ("lms", None, None),
            ("cms", None, None),
        ]

    @pytest.mark.parametrize("deployment", _deployments(), ids=lambda d: d.name)
    def test_the_spec_migrates_csmh(self, deployment: Path) -> None:
        # migrate only touches the alias it is given, and nothing else creates
        # the csmh tables.
        spec = load_bootstrap_spec(_paths.bootstrap_spec(deployment))
        assert any(
            m.app_label == "coursewarehistoryextended"
            and m.database == "student_module_history"
            for m in spec.migrate
        )

    @pytest.mark.parametrize(
        ("manifest", "steps"),
        [
            ("job-migrate.yaml", {"migrate"}),
            (
                "job-provision.yaml",
                {
                    "users",
                    "oauth_applications",
                    "third_party_auth_providers",
                    "service_access_tokens",
                    "waffle_flags",
                },
            ),
            ("job-search-indices.yaml", {"search_indices"}),
            ("job-demo-course.yaml", {"demo_course"}),
        ],
    )
    def test_each_job_runs_its_slice_of_the_spec(
        self, manifest: str, steps: set[str]
    ) -> None:
        pod = _manifest(manifest)["spec"]["template"]["spec"]
        container = pod["containers"][0]
        command = container["command"]
        assert command[:3] == ["python", "-m", "lehrer_bootstrap"]
        mount = container["volumeMounts"][0]
        assert command[3] == f"{mount['mountPath']}/{_paths.SPEC_NAME}"
        volume = next(v for v in pod["volumes"] if v["name"] == mount["name"])
        assert volume["configMap"]["name"] == "edxapp-bootstrap"
        # Every step defaults to on, so a Job that omits --steps would also
        # migrate and import the demo course.
        assert command[4] == "--steps"
        assert set(command[5].split(",")) == steps
        env = {e["name"]: e.get("value") for e in container["env"]}
        assert env["DJANGO_SETTINGS_MODULE"].endswith(".envs.aqueduct")

    @pytest.mark.parametrize("deployment", _deployments(), ids=lambda d: d.name)
    def test_migrate_runs_each_service_under_its_own_config(
        self, deployment: Path
    ) -> None:
        # The CMS post_migrate hook creates Studio's Meilisearch indexes from
        # whatever settings the migrating process has, so the CMS entries must
        # run with the ConfigMaps Studio runs with, after the LMS's.
        pod = _manifest("job-migrate.yaml")["spec"]["template"]["spec"]
        ordered = pod["initContainers"] + pod["containers"]
        services = []
        for container in ordered:
            command = container["command"]
            # test_each_job_runs_its_slice_of_the_spec reads only containers[0]
            # (the CMS), so the LMS init container's spec mount and steps are
            # checked here.
            assert command[:3] == ["python", "-m", "lehrer_bootstrap"]
            mount = container["volumeMounts"][0]
            assert command[3] == f"{mount['mountPath']}/{_paths.SPEC_NAME}"
            volume = next(v for v in pod["volumes"] if v["name"] == mount["name"])
            assert volume["configMap"]["name"] == "edxapp-bootstrap"
            assert command[command.index("--steps") + 1] == "migrate"
            service = command[command.index("--service") + 1]
            services.append(service)
            env = {e["name"]: e.get("value") for e in container["env"]}
            assert env["DJANGO_SETTINGS_MODULE"] == f"{service}.envs.aqueduct"
            config_maps = [
                ref["configMapRef"]["name"]
                for ref in container["envFrom"]
                if "configMapRef" in ref
            ]
            assert config_maps == [f"{service}-config", f"{service}-config-overrides"]
        assert services == ["lms", "cms"]
        spec = load_bootstrap_spec(_paths.bootstrap_spec(deployment))
        assert {m.service for m in spec.migrate} == set(services)

    def test_the_jobs_split_the_spec_between_them(self) -> None:
        covered = set()
        for manifest in (
            "job-migrate.yaml",
            "job-provision.yaml",
            "job-search-indices.yaml",
            "job-demo-course.yaml",
        ):
            command = _manifest(manifest)["spec"]["template"]["spec"]["containers"][0][
                "command"
            ]
            covered |= set(command[5].split(","))
        assert covered == set(BOOTSTRAP_STEPS)

    def test_the_configmap_carries_the_spec(self) -> None:
        star = (_paths.local_dev_dir() / "lehrer-core.star").read_text()
        assert "kubectl create configmap edxapp-bootstrap " in star
        assert f'"/{_paths.SPEC_NAME}"' in star
        # Attached to a Job resource it would wait for that Job's trigger, and
        # edxapp-migrate, the first to need it, could never start.
        assert 'objects=["edxapp-bootstrap:ConfigMap:" + namespace]' in star
        for job in ("edxapp-migrate", "edxapp-provision"):
            block = star.split(f'k8s_resource(\n        "{job}",', 1)[1].split(
                "\n    )", 1
            )[0]
            assert '"edxapp-bootstrap-spec"' in block

    def test_setup_and_tilt_agree_on_the_default_deployment(self) -> None:
        """The CLI default and the Tiltfile's are separate literals.

        `lehrer dev setup` reports a superuser from one and `tilt up` without
        --deployment-config provisions from the other, so a drift between them
        shows up as a stack provisioned from a spec nobody was shown.
        """
        tiltfile = _paths.tiltfile().read_text()
        match = re.search(r'config\.main_dir \+ "(/\.\./deployments/[\w-]+)"', tiltfile)
        assert match, "no deployment-config default found in the Tiltfile"
        tilt_default = (_paths.local_dev_dir() / match.group(1).lstrip("/")).resolve()
        assert tilt_default == _paths.default_deployment_config()


class TestOperatorSecretRefs:
    """The infra operators must read their passwords from openedx-secrets.

    A CR carrying its own hardcoded password silently ignores the matching
    environment override in ``secret-defaults.yaml``, leaving the operator's
    account disagreeing with the value every other component is handed.
    """

    @staticmethod
    def _docs(name: str) -> list[dict[str, Any]]:
        path = _paths.local_dev_dir() / "manifests" / "infra" / name
        return [doc for doc in yaml.safe_load_all(path.read_text()) if doc]

    def test_mariadb_root_password_comes_from_openedx_secrets(self) -> None:
        mariadb = next(d for d in self._docs("mariadb.yaml") if d["kind"] == "MariaDB")
        ref = mariadb["spec"]["rootPasswordSecretKeyRef"]
        assert ref["name"] == "openedx-secrets"
        assert ref["key"] in {key for key, _ in local_dev._load_secret_defaults()[0]}

    def test_mongodb_user_password_comes_from_openedx_secrets(self) -> None:
        mongodb = next(
            d for d in self._docs("mongodb.yaml") if d["kind"] == "MongoDBCommunity"
        )
        ref = mongodb["spec"]["users"][0]["passwordSecretRef"]
        assert ref["name"] == "openedx-secrets"
        assert ref["key"] in {key for key, _ in local_dev._load_secret_defaults()[0]}

    def test_no_infra_manifest_ships_its_own_password_secret(self) -> None:
        for name in ("mariadb.yaml", "mongodb.yaml"):
            secrets = [d for d in self._docs(name) if d["kind"] == "Secret"]
            assert secrets == [], f"{name} still defines its own Secret"


class TestSchemaCollation:
    """Every schema must be created on utf8mb4 / utf8mb4_unicode_ci.

    A schema's default collation is fixed at CREATE DATABASE time and does not
    follow a later collation-server change, so a table created without an
    explicit COLLATE inherits it forever and an FK across the two collations
    fails with errno 150. The Database CRD defaults to utf8/utf8_general_ci,
    which the operator writes into an explicit CHARACTER SET clause — so
    omitting these fields is not "inherit the server default", it is "get 3-byte
    utf8".
    """

    @staticmethod
    def _databases() -> list[dict[str, Any]]:
        path = _paths.local_dev_dir() / "manifests" / "infra" / "mariadb.yaml"
        docs = [doc for doc in yaml.safe_load_all(path.read_text()) if doc]
        return [doc for doc in docs if doc["kind"] == "Database"]

    def test_every_database_pins_the_expected_collation(self) -> None:
        databases = self._databases()
        assert databases
        for database in databases:
            spec = database["spec"]
            name = spec.get("name", database["metadata"]["name"])
            assert spec["characterSet"] == local_dev.EXPECTED_CHARACTER_SET, name
            assert spec["collate"] == local_dev.EXPECTED_COLLATION, name

    def test_no_database_can_be_deleted_out_from_under_its_schema(self) -> None:
        """The finalizer runs DROP DATABASE, and Delete is the CRD's default."""
        for database in self._databases():
            assert database["spec"]["cleanupPolicy"] == "Skip", database["metadata"][
                "name"
            ]

    def test_every_audited_schema_is_declared(self) -> None:
        declared = {
            d["spec"].get("name", d["metadata"]["name"]) for d in self._databases()
        }
        assert set(local_dev._SCHEMAS) == declared

    def test_edxapp_database_uses_the_key_the_operator_adopts(self) -> None:
        """``<mariadb>-database`` is where the MariaDB reconciler looks first.

        It only builds its own (collation-less) Database when that key is
        absent, so renaming this resource silently hands edxapp back to the CRD
        defaults with nothing failing.
        """
        edxapp = next(d for d in self._databases() if d["spec"].get("name") == "edxapp")
        assert edxapp["metadata"]["name"] == "mysql-database"

    def test_the_initial_user_fields_stay_together(self) -> None:
        """IsInitialUserEnabled() needs all three, or no edxapp user is made."""
        path = _paths.local_dev_dir() / "manifests" / "infra" / "mariadb.yaml"
        docs = [doc for doc in yaml.safe_load_all(path.read_text()) if doc]
        spec = next(d for d in docs if d["kind"] == "MariaDB")["spec"]
        assert spec["database"] == "edxapp"
        assert spec["username"] == "edxapp"
        assert spec["passwordSecretKeyRef"]["name"] == "openedx-secrets"


class TestMariaDBTiltGrouping:
    """Every CR in mariadb.yaml must join the `mysql` resource group.

    That group is what carries ``resource_deps=["mariadb-operator"]``. A CR left
    out of it becomes its own Tilt resource with no dependency, so on a fresh
    cluster Tilt can apply it before the chart has installed the CRDs and it
    fails with "no matches for kind". Nothing in the manifest hints that the
    Starlark has to be edited alongside it, so pin the two together here.
    """

    def test_every_mariadb_cr_is_in_the_resource_group(self) -> None:
        path = _paths.local_dev_dir() / "manifests" / "infra" / "mariadb.yaml"
        declared = {
            f"{doc['metadata']['name']}:{doc['kind']}:{doc['metadata']['namespace']}"
            for doc in yaml.safe_load_all(path.read_text())
            if doc
        }
        star = (_paths.local_dev_dir() / "lehrer-core.star").read_text()
        grouped = set(re.findall(r'"([\w-]+:(?:MariaDB|Database|Grant):[\w-]+)"', star))
        assert declared == grouped

    def test_the_group_depends_on_the_operator(self) -> None:
        star = (_paths.local_dev_dir() / "lehrer-core.star").read_text()
        assert 'resource_deps=["mariadb-operator"]' in star


class TestHelmChartsWaitForTheirRepo:
    """Every helm_resource must list the helm_repo its chart comes from.

    The helm_resource extension orders an install only after the resources in
    its resource_deps. Without the repo there, the install races `helm repo
    add` and fails with "repo not found" on a host that has never added it.
    """

    def test_every_chart_install_depends_on_its_repo(self) -> None:
        star = (_paths.local_dev_dir() / "lehrer-core.star").read_text()
        repos = set(re.findall(r'helm_repo\(\s*"([\w-]+)"', star))
        installs = re.findall(
            r'helm_resource\(\s*"([\w-]+)",\s*"([\w-]+)/[\w-]+",(.*?)\n\s*\)',
            star,
            re.S,
        )
        assert repos, "no helm_repo(...) calls parsed out of lehrer-core.star"
        assert installs, "no helm_resource(...) calls parsed out of lehrer-core.star"
        for name, repo, args in installs:
            assert repo in repos, f"{name}: chart repo {repo} has no helm_repo"
            deps = re.search(r"resource_deps=\[([^\]]*)\]", args)
            assert deps and f'"{repo}"' in deps.group(1), (
                f"{name} does not list {repo} in resource_deps"
            )


class TestHelmChartsArePinnedForRenovate:
    """Every helm_resource pins a version that Renovate can see and bump.

    An install without ``--version`` takes whatever the repo serves (valkey
    chart 1.0.0 broke local dev that way). A version constant whose
    ``# renovate:`` comment is missing, misplaced or names the wrong repo is
    pinned but never bumped. Neither failure shows up anywhere else.
    """

    @staticmethod
    def _renovate_matches(star: str) -> dict[str, dict[str, str]]:
        """Apply renovate.json's lehrer-core.star regex, keyed by constant name."""
        config = json.loads((_paths.repo_root() / "renovate.json").read_text())
        (manager,) = [
            m
            for m in config["customManagers"]
            if any("lehrer-core" in p for p in m["managerFilePatterns"])
        ]
        # Renovate's matchStrings are JS regexes; Python spells named groups (?P<.
        (pattern,) = manager["matchStrings"]
        pattern = pattern.replace("(?<", "(?P<")
        # Re-anchor on the constant's name, which the JS pattern leaves unnamed.
        pattern = pattern.replace(r"\n[A-Z_]+ = ", r"\n(?P<constant>[A-Z_]+) = ")
        return {m["constant"]: m.groupdict() for m in re.finditer(pattern, star)}

    def test_every_chart_install_pins_a_renovate_tracked_version(self) -> None:
        star = (_paths.local_dev_dir() / "lehrer-core.star").read_text()
        repo_urls = dict(re.findall(r'helm_repo\(\s*"([\w-]+)",\s*"([^"]+)"', star))
        installs = re.findall(
            r'helm_resource\(\s*"([\w-]+)",\s*"([\w-]+)/([\w-]+)",(.*?)\n\s*\)',
            star,
            re.S,
        )
        constants = set(re.findall(r"^([A-Z_]+_CHART_VERSION) = ", star, re.M))
        tracked = self._renovate_matches(star)

        assert installs, "no helm_resource(...) calls parsed out of lehrer-core.star"
        assert constants == set(tracked), (
            "every *_CHART_VERSION needs a `# renovate:` comment on the line above"
        )
        pinned = set()
        for name, repo, chart, args in installs:
            version = re.search(r'"--version",\s*([A-Z_]+_CHART_VERSION)', args)
            assert version, f"{name} installs {repo}/{chart} without --version"
            constant = version.group(1)
            assert tracked[constant]["depName"] == chart, f"{name}: depName"
            assert tracked[constant]["registryUrl"] == repo_urls[repo], (
                f"{name}: registryUrl differs from helm_repo({repo!r}, ...)"
            )
            pinned.add(constant)
        assert pinned == constants, "a *_CHART_VERSION constant is not used"


class TestMigrationJobsDoNotRetry:
    """MariaDB DDL is not transactional, so a Job-level retry compounds damage.

    A migration that dies partway leaves what it already created behind; running
    it again fails on "table already exists" and buries the original error.
    """

    @pytest.mark.parametrize(
        "manifest",
        [("platform", "job-migrate.yaml"), ("notes", "job-migrate.yaml")],
    )
    def test_backoff_limit_is_zero(self, manifest: tuple[str, str]) -> None:
        path = _paths.local_dev_dir() / "manifests" / manifest[0] / manifest[1]
        assert yaml.safe_load(path.read_text())["spec"]["backoffLimit"] == 0


class TestStaleMariaDBSecretRefWarning:
    """The guard steering developers off the immutable-field admission error.

    Its output tells them to delete a database, so the quiet branches have to
    stay quiet and the loud one has to stay context-qualified.
    """

    @staticmethod
    def _run(
        monkeypatch: pytest.MonkeyPatch, ref: str
    ) -> tuple[str, list[tuple[str, ...]]]:
        calls: list[tuple[str, ...]] = []

        def fake_capture(*argv: str, **_kwargs: object) -> str:
            calls.append(argv)
            return ref

        printed: list[str] = []
        monkeypatch.setattr(local_dev, "capture", fake_capture)
        monkeypatch.setattr("builtins.print", lambda *a: printed.append(" ".join(a)))
        local_dev._warn_on_stale_mariadb_secret_ref()
        return "\n".join(printed), calls

    def test_silent_when_no_mariadb_cr_exists(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # `kubectl get` on a missing CR (or an unreachable cluster) captures
        # empty output under check=False.
        output, _ = self._run(monkeypatch, "")
        assert output == ""

    def test_silent_when_ref_is_already_current(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        output, _ = self._run(monkeypatch, "openedx-secrets")
        assert output == ""

    def test_warns_and_names_the_stale_secret(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        output, _ = self._run(monkeypatch, "mariadb-root-secret")
        assert "mariadb-root-secret" in output
        assert "immutable" in output

    def test_recovery_command_is_pinned_to_the_local_context(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Unqualified, this deletes from whatever cluster is current — a
        # kubeconfig normally holds real ones alongside k3d.
        output, _ = self._run(monkeypatch, "mariadb-root-secret")
        assert (
            f"kubectl --context {local_dev.CONTEXT} -n {local_dev.NAMESPACE} "
            "delete mariadb mysql"
        ) in output

    def test_recovery_also_deletes_the_retained_pvc(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Without this the replacement reattaches the datadir, keeping the
        # databases and the old root password — so the CR delete alone leaves
        # the developer worse off than before following the instruction.
        output, _ = self._run(monkeypatch, "mariadb-root-secret")
        assert (
            f"kubectl --context {local_dev.CONTEXT} -n {local_dev.NAMESPACE} "
            "delete pvc storage-mysql-0"
        ) in output

    def test_probe_targets_the_local_context(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _, calls = self._run(monkeypatch, "openedx-secrets")
        assert len(calls) == 1
        assert "--context" in calls[0]
        assert calls[0][calls[0].index("--context") + 1] == local_dev.CONTEXT


class TestInitOnlyRootPasswordWarning:
    """MariaDB root is set at datadir init, so a later override never lands.

    The Secret and the operator both move to the new value while the server
    keeps the old one, and nothing in the CR is invalid — so without this
    warning the only symptom is Grant/Database reconciliation failing on auth.
    """

    @staticmethod
    def _run(
        monkeypatch: pytest.MonkeyPatch,
        previous: str,
        current: str,
        *,
        datadir: bool,
    ) -> str:
        printed: list[str] = []
        monkeypatch.setattr(local_dev, "_mariadb_datadir_exists", lambda: datadir)
        monkeypatch.setattr("builtins.print", lambda *a: printed.append(" ".join(a)))
        local_dev._warn_on_init_only_root_password(previous, current)
        return "\n".join(printed)

    def test_warns_when_an_initialized_datadir_cannot_take_the_new_value(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        output = self._run(monkeypatch, "openedx-dev", "hunter2", datadir=True)
        assert "init-only" in output or "initializes an empty datadir" in output
        assert "delete pvc storage-mysql-0" in output

    def test_silent_on_a_fresh_cluster_with_no_datadir(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # A first `setup` is exactly when an override *does* work.
        assert self._run(monkeypatch, "openedx-dev", "hunter2", datadir=False) == ""

    def test_silent_when_the_value_is_unchanged(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        assert self._run(monkeypatch, "openedx-dev", "openedx-dev", datadir=True) == ""

    def test_silent_when_there_is_no_stored_value_to_compare(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        assert self._run(monkeypatch, "", "hunter2", datadir=True) == ""

    def test_never_prints_either_password(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        output = self._run(monkeypatch, "openedx-dev", "hunter2", datadir=True)
        assert "hunter2" not in output
        assert "openedx-dev" not in output


class TestUncollatedEdxappDatabaseWarning:
    """The guard for a Database the operator generated on the CRD's utf8 default.

    Its output tells developers to delete a resource whose finalizer drops
    edxapp, so the detach step has to come first and stay in the message.
    """

    @staticmethod
    def _run(
        monkeypatch: pytest.MonkeyPatch, character_set: str, collate: str = ""
    ) -> str:
        printed: list[str] = []
        declared = f"{character_set}\t{collate}" if character_set else ""
        monkeypatch.setattr(local_dev, "capture", lambda *a, **k: declared)
        monkeypatch.setattr("builtins.print", lambda *a: printed.append(" ".join(a)))
        local_dev._warn_on_uncollated_edxapp_database()
        return "\n".join(printed)

    def test_silent_when_no_database_resource_exists(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        assert self._run(monkeypatch, "") == ""

    def test_silent_when_both_fields_already_match(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        assert (
            self._run(
                monkeypatch,
                local_dev.EXPECTED_CHARACTER_SET,
                local_dev.EXPECTED_COLLATION,
            )
            == ""
        )

    def test_warns_when_only_the_collation_differs(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Either field alone is immutable, so charset agreeing is not enough."""
        output = self._run(
            monkeypatch, local_dev.EXPECTED_CHARACTER_SET, "utf8mb4_general_ci"
        )
        assert "utf8mb4_general_ci" in output
        assert "delete database" in output

    def test_reports_both_declared_values(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        output = self._run(monkeypatch, "utf8", "utf8_general_ci")
        assert "utf8_general_ci" in output
        assert local_dev.EXPECTED_COLLATION in output

    def test_detaches_the_finalizer_before_deleting(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        output = self._run(monkeypatch, "utf8", "utf8_general_ci")
        patch = output.index("patch database")
        delete = output.index("delete database")
        assert patch < delete, "deleting first drops edxapp"
        assert "cleanupPolicy" in output
        assert "lehrer dev db-collation --fix" in output

    def test_recovery_commands_are_pinned_to_the_local_context(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        output = self._run(monkeypatch, "utf8", "utf8_general_ci")
        for line in output.splitlines():
            if "kubectl" in line:
                assert f"--context {local_dev.CONTEXT}" in line


class TestSchemaCollationDriftWarning:
    """The guard for datadirs created before the manifests pinned a collation.

    It runs on every ``setup``, so silence is the default and the loud branch
    has to name a schema and a way out.
    """

    @staticmethod
    def _run(
        monkeypatch: pytest.MonkeyPatch,
        defaults: dict[str, str] | None,
        *,
        datadir: bool = True,
    ) -> str:
        printed: list[str] = []
        monkeypatch.setattr(local_dev, "_mariadb_datadir_exists", lambda: datadir)
        monkeypatch.setattr(local_dev, "_schema_defaults", lambda: defaults)
        monkeypatch.setattr("builtins.print", lambda *a: printed.append(" ".join(a)))
        local_dev._warn_on_schema_collation_drift()
        return "\n".join(printed)

    def test_names_the_drifted_schema_and_the_repair(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        output = self._run(
            monkeypatch,
            {"edxapp": "utf8_general_ci", "notes": local_dev.EXPECTED_COLLATION},
        )
        assert "edxapp" in output
        assert "notes" not in output
        assert "lehrer dev db-collation --fix" in output

    def test_silent_when_every_schema_is_aligned(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        aligned = dict.fromkeys(local_dev._SCHEMAS, local_dev.EXPECTED_COLLATION)
        assert self._run(monkeypatch, aligned) == ""

    def test_silent_on_a_fresh_cluster_with_no_datadir(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Nothing to drift from: the manifests pin the collation at creation.
        assert (
            self._run(monkeypatch, {"edxapp": "utf8_general_ci"}, datadir=False) == ""
        )

    def test_silent_when_the_server_is_unreachable(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # MariaDB is routinely still starting during `setup`; a probe that
        # cannot connect is not evidence of drift.
        assert self._run(monkeypatch, None) == ""


class TestMysqlExec:
    """``_mysql`` must keep the root password out of every argv.

    A password passed as an argument shows up in the container's own process
    table and in whatever the CLI echoes, so it goes over stdin instead.
    """

    @staticmethod
    def _stub(
        monkeypatch: pytest.MonkeyPatch,
        result: tuple[int, str, str] = (0, "edxapp\tutf8mb4_unicode_ci", ""),
    ) -> dict[str, Any]:
        seen: dict[str, Any] = {}

        def fake_capture_result(*argv: str, **kwargs: Any) -> tuple[int, str, str]:
            seen["argv"] = argv
            seen["kwargs"] = kwargs
            return result

        monkeypatch.setattr(local_dev, "_stored_secret_value", lambda _key: "hunter2")
        monkeypatch.setattr(local_dev, "capture_result", fake_capture_result)
        return seen

    def test_password_travels_on_stdin_only(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seen = self._stub(monkeypatch)
        local_dev._mysql("SELECT 1")
        assert seen["kwargs"]["input"] == "hunter2\n"
        assert not any("hunter2" in arg for arg in seen["argv"])

    def test_exec_is_pinned_to_the_local_context(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seen = self._stub(monkeypatch)
        local_dev._mysql("SELECT 1")
        argv = seen["argv"]
        assert "--context" in argv
        assert argv[argv.index("--context") + 1] == local_dev.CONTEXT
        assert local_dev.NAMESPACE in argv

    def test_returns_none_when_the_secret_has_no_password(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(local_dev, "_stored_secret_value", lambda _key: "")
        monkeypatch.setattr(
            local_dev,
            "capture_result",
            lambda *a, **k: pytest.fail("must not exec without a password"),
        )
        assert local_dev._mysql("SELECT 1") is None

    def test_a_failed_statement_is_none_not_empty_output(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The distinction the whole audit rests on: failed != found nothing."""
        self._stub(monkeypatch, (1, "", "ERROR 1049: Unknown database"))
        assert local_dev._mysql("SELECT 1") is None

    def test_a_successful_statement_matching_nothing_is_empty_not_none(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._stub(monkeypatch, (0, "", ""))
        assert local_dev._mysql("SELECT 1") == ""

    def test_the_server_error_is_surfaced(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        printed: list[str] = []
        self._stub(monkeypatch, (1, "", "ERROR 1049: Unknown database"))
        monkeypatch.setattr("builtins.print", lambda *a: printed.append(" ".join(a)))
        local_dev._mysql("SELECT 1")
        assert "ERROR 1049" in "\n".join(printed)


class TestCollationRepairReportsFailure:
    """A repair that did not run must never print as though it did."""

    @staticmethod
    def _alter(monkeypatch: pytest.MonkeyPatch, result: str | None) -> str:
        printed: list[str] = []
        monkeypatch.setattr(local_dev, "_mysql", lambda *a, **k: result)
        monkeypatch.setattr("builtins.print", lambda *a: printed.append(" ".join(a)))
        ran = local_dev._alter_collation("edxapp")
        return f"{ran}\n" + "\n".join(printed)

    def test_a_successful_alter_reports_the_new_collation(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        output = self._alter(monkeypatch, "")
        assert output.startswith("True")
        assert "FAILED" not in output
        assert local_dev.EXPECTED_COLLATION in output

    def test_a_failed_alter_says_so(self, monkeypatch: pytest.MonkeyPatch) -> None:
        output = self._alter(monkeypatch, None)
        assert output.startswith("False")
        assert "FAILED" in output


class TestCorruptTableScanReportsFailure:
    """ "None reporting an error" has to mean the check actually ran."""

    @staticmethod
    def _scan(monkeypatch: pytest.MonkeyPatch, responses: list[str | None]) -> str:
        printed: list[str] = []
        remaining = list(responses)
        monkeypatch.setattr(local_dev, "_mysql", lambda *a, **k: remaining.pop(0))
        monkeypatch.setattr("builtins.print", lambda *a: printed.append(" ".join(a)))
        local_dev._report_corrupt_tables(["edxapp"])
        return "\n".join(printed)

    def test_a_failed_listing_is_not_a_clean_bill_of_health(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        output = self._scan(monkeypatch, [None])
        assert "not checked" in output
        assert "none reporting an error" not in output

    def test_a_failed_check_counts_as_unchecked(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Table listing succeeds; the CHECK TABLE over them does not.
        output = self._scan(monkeypatch, ["auth_user\ncourse_overviews", None])
        assert "could not be checked" in output
        assert "0 tables, none reporting an error" in output

    def test_a_clean_scan_reads_clean(self, monkeypatch: pytest.MonkeyPatch) -> None:
        output = self._scan(
            monkeypatch,
            ["auth_user", "edxapp.auth_user\tcheck\tstatus\tOK"],
        )
        assert "1 tables, none reporting an error" in output
        assert "could not be checked" not in output

    def test_a_corrupt_table_is_reported_without_a_repair_suggestion(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        output = self._scan(
            monkeypatch,
            ["auth_user", "edxapp.auth_user\tcheck\terror\tIndex is corrupted"],
        )
        assert "Index is corrupted" in output
        assert "inspect them before running" in output


class TestSetupContract:
    """The Tiltfile and lehrer-core.star must agree on setup()'s key set.

    setup() fails on a key it is missing and on one it does not read, so a
    mismatch in either direction stops the standalone stack the moment Tilt
    loads.
    """

    @staticmethod
    def _key_sets() -> tuple[set[str], set[str]]:
        local_dev_dir = _paths.local_dev_dir()
        passed = set(
            re.findall(
                r'^\s*"([a-z_]+)":', (local_dev_dir / "Tiltfile").read_text(), re.M
            )
        )
        read = set(
            re.findall(
                r'take\("([a-z_]+)"\)', (local_dev_dir / "lehrer-core.star").read_text()
            )
        )
        return passed, read

    def test_tiltfile_passes_no_keys_lehrer_core_ignores(self) -> None:
        passed, read = self._key_sets()
        assert passed, "no setup() keys parsed out of the Tiltfile"
        assert passed - read == set(), f"dead setup() keys: {sorted(passed - read)}"

    def test_tiltfile_passes_every_key_lehrer_core_reads(self) -> None:
        passed, read = self._key_sets()
        assert read, "no take(...) reads parsed out of lehrer-core.star"
        assert read - passed == set(), (
            f"setup() keys read but never passed: {sorted(read - passed)}"
        )


def _sites(deployment: Path) -> set[str]:
    frontend = deployment / "mfe_slot_config" / "frontend"
    return {
        d.name
        for d in frontend.iterdir()
        if d.is_dir() and d.name not in {"shared", "src"}
    }


def _declared_ports(deployment: Path) -> dict[str, int]:
    path = deployment / "mfe_slot_config" / "frontend" / "dev-ports.yaml"
    return yaml.safe_load(path.read_text())


def _dev_hosts(deployment: Path) -> dict:
    path = (
        deployment
        / "mfe_slot_config"
        / "frontend"
        / "shared"
        / "src"
        / "dev-hosts.json"
    )
    return json.loads(path.read_text())


def _write_dev_hosts(deployment: Path, payload: dict) -> None:
    shared = deployment / "mfe_slot_config" / "frontend" / "shared" / "src"
    shared.mkdir(parents=True, exist_ok=True)
    (shared / "dev-hosts.json").write_text(json.dumps(payload))


def _origin(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}"


def _base_url_ports(deployment: Path) -> dict[str, int | None]:
    """Per site, the port in its dev baseUrl. None for a sub-path URL."""
    return {
        site: urlsplit(base_url).port
        for site, base_url in _dev_hosts(deployment)["sites"].items()
    }


class TestMFEDevServerPorts:
    """Every Site Project's dev server needs a host port it can actually bind.

    The port is declared in dev-ports.yaml rather than read out of baseUrl,
    because an MFE served as a sub-path of the LMS — how ol-infrastructure
    deploys them — has no port of its own to read. k3d's loadbalancer holds
    its ports for the life of the cluster, and two sites naming the same port
    cannot both listen.
    """

    def test_every_site_has_a_declared_dev_port(self) -> None:
        for deployment in _deployments():
            assert set(_declared_ports(deployment)) == _sites(deployment)

    def test_no_dev_port_collides_with_the_k3d_loadbalancer(self) -> None:
        reserved = set(local_dev._required_host_ports())
        for deployment in _deployments():
            for site, port in _declared_ports(deployment).items():
                assert port not in reserved, (
                    f"{deployment.name}/{site} wants dev port {port}, which "
                    "k3d's loadbalancer binds"
                )

    def test_sites_in_a_deployment_do_not_share_a_dev_port(self) -> None:
        for deployment in _deployments():
            ports = _declared_ports(deployment)
            assert len(set(ports.values())) == len(ports), (
                f"{deployment.name} has duplicate dev ports: {ports}"
            )

    def test_a_base_url_that_names_a_port_agrees_with_the_declared_one(
        self,
    ) -> None:
        # Only applies when the site owns a host; a sub-path baseUrl carries
        # the LMS origin, and the LMS's port.
        for deployment in _deployments():
            declared = _declared_ports(deployment)
            lms = _origin(_dev_hosts(deployment)["lmsBaseUrl"])
            for site, base_port in _base_url_ports(deployment).items():
                if base_port is None:
                    continue
                if _origin(_dev_hosts(deployment)["sites"][site]) == lms:
                    continue
                assert base_port == declared[site], (
                    f"{deployment.name}/{site}: baseUrl points at {base_port} "
                    f"but dev-ports.yaml declares {declared[site]}"
                )


class TestMFEDevHostsAreTheOneSource:
    """dev-hosts.json is what both the tooling and the bundle read.

    The site configs import it as ``@shared/dev-hosts.json`` instead of
    carrying literal hostnames, so a deployment's local-dev domain is one
    edit rather than one per Site Project.
    """

    def test_every_site_has_a_dev_base_url(self) -> None:
        for deployment in _deployments():
            assert set(_dev_hosts(deployment)["sites"]) == _sites(deployment)

    def test_deployment_sites_name_real_site_projects(self) -> None:
        # lehrer-core.star serves the mapped site for a deployment with no
        # site directory of its own, and fails the load on a dangling entry.
        for deployment in _deployments():
            mapping = _dev_hosts(deployment).get("deploymentSites", {})
            assert set(mapping.values()) <= _sites(deployment), deployment.name

    def test_root_apps_are_apps_the_site_builds(self) -> None:
        # lehrer-core.star routes /<app> on the LMS to the site for each one,
        # so an entry the site does not build routes to a blank shell.
        for deployment in _deployments():
            frontend = deployment / "mfe_slot_config" / "frontend"
            root_apps = _dev_hosts(deployment).get("rootApps", {})
            assert set(root_apps) <= _sites(deployment), deployment.name
            for site, apps in root_apps.items():
                body = (frontend / site / "site.config.build.tsx").read_text()
                for app in apps:
                    assert f'"@openedx/frontend-app-{app}"' in body, (
                        f"{deployment.name}/{site} lists root app {app} but its "
                        "build config does not import it"
                    )

    def test_no_site_config_hardcodes_a_hostname(self) -> None:
        for deployment in _deployments():
            frontend = deployment / "mfe_slot_config" / "frontend"
            for config in sorted(frontend.glob("*/site.config.dev.tsx")):
                body = config.read_text()
                assert "@shared/dev-hosts.json" in body, (
                    f"{config} does not import the deployment's dev hosts"
                )
                assert not re.search(r'(baseUrl|loginUrl|logoutUrl):\s*"', body), (
                    f"{config} hardcodes a URL instead of using dev-hosts.json"
                )


class TestMITOLSiteProjectsAreServedFromTheLMSHost:
    """mit-ol serves its Site Projects as a sub-path of the LMS host.

    ol-infrastructure rewrites ``/apps/<app>/...`` on the LMS domain to the
    Site Project (applications/edxapp/__main__.py, "Handle Site Project
    routing"), so a build config naming a host of its own compiles in an
    address nothing serves: every ``apps.*.mit.edu`` these once carried was
    NXDOMAIN. ``FRONTEND_SITE_CONFIG`` supplies the per-environment origin at
    runtime; this holds the compiled default to the same shape, since it is
    what auth redirects use until that config lands.

    Deployment-specific, not universal. Vanilla Open edX gives each MFE a host,
    which is what the generic deployment's build config describes.
    """

    def test_lms_hands_site_projects_its_own_origin_at_runtime(self) -> None:
        # The compiled build carries production origins and the dev build
        # dev-hosts.json's; the LMS's FRONTEND_SITE_CONFIG replaces both. Any
        # origin but the LMS's own sends logins somewhere its cookies are not.
        data = _manifest("configmap-lms.yaml")["data"]
        assert data["ENABLE_MFE_CONFIG_API"] == "true"
        site_config = json.loads(data["FRONTEND_SITE_CONFIG"])
        lms = data["LMS_BASE_URL"]
        assert site_config["baseUrl"] == lms
        assert site_config["lmsBaseUrl"] == lms
        assert site_config["loginUrl"] == f"{lms}/login"
        assert site_config["logoutUrl"] == f"{lms}/logout"

    def test_dev_base_url_is_the_lms_origin(self) -> None:
        # lehrer-core.star reads this equality as the sub-path topology and
        # routes /apps/ on the LMS to the site, as production does.
        hosts = _dev_hosts(_paths.repo_root() / "deployments/mit-ol")
        for site, base_url in hosts["sites"].items():
            assert base_url == hosts["lmsBaseUrl"], site

    def test_build_base_url_is_the_lms_origin(self) -> None:
        frontend = _paths.repo_root() / "deployments/mit-ol/mfe_slot_config/frontend"
        configs = sorted(frontend.glob("*/site.config.build.tsx"))
        assert configs
        for config in configs:
            body = config.read_text()
            matches = {
                key: re.search(rf'{key}:\s*"([^"]+)"', body)
                for key in ("baseUrl", "lmsBaseUrl")
            }
            missing = [key for key, m in matches.items() if m is None]
            assert not missing, f"{config} is missing {missing}"
            urls = {key: m.group(1) for key, m in matches.items() if m}
            assert urls["baseUrl"] == urls["lmsBaseUrl"], (
                f"{config}: baseUrl {urls['baseUrl']} is not the LMS origin "
                f"{urls['lmsBaseUrl']}. Site Projects are served under /apps on "
                "the LMS host, not on one of their own."
            )


class TestMFEDevHostnamesFailLoudly:
    """A partial map would report success for sites it never looked at."""

    def test_a_mistyped_deployment_config_is_an_error(self, tmp_path) -> None:
        with pytest.raises(SystemExit, match="not a directory"):
            local_dev.mfe_dev_hostnames(tmp_path / "typo")

    def test_a_deployment_with_no_dev_hosts_is_an_error(self, tmp_path) -> None:
        (tmp_path / "mfe_slot_config" / "frontend").mkdir(parents=True)
        with pytest.raises(SystemExit, match="No dev-hosts.json"):
            local_dev.mfe_dev_hostnames(tmp_path)

    def test_dev_hosts_declaring_no_sites_is_an_error(self, tmp_path) -> None:
        _write_dev_hosts(tmp_path, {"lmsBaseUrl": "http://localhost:8000"})
        with pytest.raises(SystemExit, match="No sites declared"):
            local_dev.mfe_dev_hostnames(tmp_path)

    def test_a_base_url_without_a_host_is_an_error(self, tmp_path) -> None:
        _write_dev_hosts(tmp_path, {"sites": {"thing": "/just/a/path"}})
        with pytest.raises(SystemExit, match="has no host"):
            local_dev.mfe_dev_hostnames(tmp_path)


class TestMFEDevHostnames:
    def test_hostnames_are_parsed_per_site(self) -> None:
        hostnames = local_dev.mfe_dev_hostnames(
            _paths.repo_root() / "deployments/mit-ol"
        )
        assert hostnames
        assert set(hostnames.values()) == {"local.openedx.io"}

    def test_generic_stays_on_localhost(self) -> None:
        # The generic deployment must not depend on any name resolution.
        hostnames = local_dev.mfe_dev_hostnames(
            _paths.repo_root() / "deployments/generic"
        )
        assert set(hostnames.values()) == {"localhost"}


class TestSharedSecretDefaults:
    """secret-defaults.yaml is the one definition both consumers read.

    The CLI loads it here; ``setup()``'s ``manage_secrets`` in
    lehrer-core.star reads the same file so a Tilt caller composing this
    stack into its own cluster creates an identical Secret. These tests pin
    the contract between the two, since only one of them is exercised by the
    Python suite.
    """

    def test_star_and_cli_read_the_same_file(self) -> None:
        star = (_paths.local_dev_dir() / "lehrer-core.star").read_text()
        assert '"/secret-defaults.yaml"' in star
        assert _paths.secret_defaults().exists()

    def test_mirrors_resolve_to_their_source_value(self) -> None:
        defaults, mirrors = local_dev._load_secret_defaults()
        keys = {key for key, _ in defaults}
        for key, source in mirrors:
            # A mirror naming a missing source would silently KeyError at
            # cluster-creation time, long after the edit that caused it.
            assert source in keys, f"{key} mirrors unknown key {source}"
            assert key not in keys, f"{key} is both a default and a mirror"

    def test_db_password_mirrors_mysql_password(self) -> None:
        # Kept from the setup.sh this CLI replaced; edxapp reads DB_PASSWORD
        # while the MariaDB Grant reads MYSQL_PASSWORD, and they must agree.
        _, mirrors = local_dev._load_secret_defaults()
        assert ("DB_PASSWORD", "MYSQL_PASSWORD") in mirrors


class TestConfigOverrideLayer:
    """Each platform manifest offers an optional <variant>-config-overrides.

    A caller composing this stack into a cluster it already runs supplies only
    the keys it needs to change; without this layer it would have to copy the
    whole ConfigMap and then track every key added here.
    """

    @staticmethod
    def _env_from_blocks(name: str) -> list[list[dict[str, Any]]]:
        path = _paths.local_dev_dir() / "manifests" / "platform" / name
        docs = [d for d in yaml.safe_load_all(path.read_text()) if d]
        blocks = []
        for doc in docs:
            spec = doc["spec"]["template"]["spec"]
            for container in spec["containers"] + spec.get("initContainers", []):
                if container.get("envFrom"):
                    blocks.append(container["envFrom"])
        return blocks

    @pytest.mark.parametrize(
        ("manifest", "variant"),
        [
            ("deployment-lms.yaml", "lms"),
            ("deployment-cms.yaml", "cms"),
            ("deployment-worker.yaml", "lms"),
            ("deployment-cms-worker.yaml", "cms"),
            # One container per service, each reading its own pair.
            ("job-migrate.yaml", "lms"),
            ("job-migrate.yaml", "cms"),
            ("job-provision.yaml", "lms"),
            ("job-search-indices.yaml", "lms"),
            # Reads cms-config, so its override must be the cms one — naming it
            # from the filename gets this wrong.
            ("job-demo-course.yaml", "cms"),
        ],
    )
    def test_override_matches_the_base_configmap(
        self, manifest: str, variant: str
    ) -> None:
        reads_variant = False
        for block in self._env_from_blocks(manifest):
            names = [
                ref["configMapRef"]["name"] for ref in block if "configMapRef" in ref
            ]
            if f"{variant}-config" not in names:
                continue
            reads_variant = True
            assert f"{variant}-config-overrides" in names, (
                f"{manifest} reads {variant}-config but offers no matching override"
            )
        assert reads_variant, f"{manifest} does not read {variant}-config"

    @pytest.mark.parametrize(
        "manifest",
        [
            "deployment-lms.yaml",
            "deployment-cms.yaml",
            "deployment-worker.yaml",
            "deployment-cms-worker.yaml",
            "job-migrate.yaml",
            "job-provision.yaml",
            "job-search-indices.yaml",
            "job-demo-course.yaml",
        ],
    )
    def test_override_is_last_and_optional(self, manifest: str) -> None:
        for block in self._env_from_blocks(manifest):
            overrides = [
                i
                for i, ref in enumerate(block)
                if ref.get("configMapRef", {}).get("name", "").endswith("-overrides")
            ]
            if not overrides:
                continue
            # envFrom resolves in order, so an override that is not last loses
            # to the very ConfigMap it exists to override.
            assert overrides[-1] == len(block) - 1, f"{manifest}: override not last"
            # Without optional, every consumer of this stack would be forced to
            # create the ConfigMap even when overriding nothing.
            assert block[overrides[-1]]["configMapRef"]["optional"] is True


class TestRootPasswordWarningUsesTheWrittenValue:
    """The warning must compare against the value actually put in the Secret.

    Re-deriving MYSQL_ROOT_PASSWORD from the environment at the call site gives
    it a second source of truth. Both agree only while the environment is unset
    *and* the YAML default is unchanged; change the default and the run that
    changes it compares old-default against old-default, concludes nothing
    moved, and skips the warning — on exactly the run that needed it.
    """

    @staticmethod
    def _warn_call() -> ast.Call:
        source = Path(local_dev.__file__).read_text()
        for node in ast.walk(ast.parse(source)):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "_warn_on_init_only_root_password"
            ):
                return node
        pytest.fail("no call to _warn_on_init_only_root_password found")

    def test_current_value_comes_from_the_resolved_mapping(self) -> None:
        current = self._warn_call().args[1]
        assert isinstance(current, ast.Subscript), ast.dump(current)
        assert isinstance(current.value, ast.Name)
        assert current.value.id == "resolved"
        assert isinstance(current.slice, ast.Constant)
        assert current.slice.value == "MYSQL_ROOT_PASSWORD"

    def test_no_hardcoded_password_default_survives_in_the_module(self) -> None:
        # secret-defaults.yaml is the only place a default belongs now.
        source = Path(local_dev.__file__).read_text()
        assert "openedx-dev" not in source


class TestPlatformConfigChecksum:
    """Platform pods must roll when their config changes.

    envFrom never triggers a rollout, so without a changing pod-template
    annotation an edit to lms-config/cms-config — or to a caller's
    *-config-overrides — updates the ConfigMap and leaves every running pod on
    the old values, with nothing reporting it.
    """

    PLACEHOLDER = "__PLATFORM_CONFIG_CHECKSUM__"
    DEPLOYMENTS = (
        "deployment-lms.yaml",
        "deployment-cms.yaml",
        "deployment-worker.yaml",
        "deployment-cms-worker.yaml",
    )

    @pytest.mark.parametrize("manifest", DEPLOYMENTS)
    def test_annotation_is_on_the_pod_template(self, manifest: str) -> None:
        path = _paths.local_dev_dir() / "manifests" / "platform" / manifest
        doc = next(d for d in yaml.safe_load_all(path.read_text()) if d)
        # On the pod template, not the Deployment's own metadata — annotating
        # the latter changes nothing about the pods.
        annotations = doc["spec"]["template"]["metadata"]["annotations"]
        assert annotations["lehrer.mit.edu/config-checksum"] == self.PLACEHOLDER

    @pytest.mark.parametrize("manifest", DEPLOYMENTS)
    def test_the_star_substitutes_this_manifest(self, manifest: str) -> None:
        # A manifest carrying the placeholder that lehrer-core.star does not
        # substitute would ship the literal string to the cluster, pinning the
        # annotation to a constant and silently never rolling.
        star = (_paths.local_dev_dir() / "lehrer-core.star").read_text()
        assert self.PLACEHOLDER in star
        assert manifest in star

    def test_overrides_are_folded_into_the_checksum(self) -> None:
        # Hashing only lehrer's own ConfigMaps would miss exactly the edits a
        # composing caller makes most often — its override files.
        star = (_paths.local_dev_dir() / "lehrer-core.star").read_text()
        assert "config_override_paths" in star
        assert "platform_config_files.extend(config_override_paths)" in star


def _inject_aqueduct_settings_body() -> str:
    source = (
        _paths.repo_root() / "src" / "lehrer" / "core" / "platform.py"
    ).read_text()
    return source.split("def inject_aqueduct_settings(", 1)[1].split(
        "\n    @function", 1
    )[0]


class TestPlatformLiveUpdate:
    """Settings edits must reach running pods without a full image rebuild.

    The sync table restates inject_aqueduct_settings()'s placement of the
    settings modules the servers import (everything under */envs/). A sync
    pointed at a path the build does not use leaves the pod running the old
    file with nothing reporting it; a settings module no sync covers costs a
    full rebuild. Pin the two together.

    Build-time files (assets.py, i18n.py, the env.yml files) stay out of the
    table: syncing one would skip the collectstatic run it feeds and serve
    stale static files.
    """

    STAR = _paths.local_dev_dir() / "lehrer-core.star"

    def _synced(self) -> set[tuple[str, str]]:
        star = self.STAR.read_text()
        table = star.split("platform_settings_syncs = [", 1)[1].split("\n    ]", 1)[0]
        return set(re.findall(r'\("([^"]+)", "(/openedx/[^"]+)"\)', table))

    def test_sync_table_matches_the_settings_modules_the_build_injects(
        self,
    ) -> None:
        injected = {
            (settings_path, container_path)
            for container_path, settings_path in re.findall(
                r'\.with_file\(\s*"(/openedx/[^"]+)",\s*custom_settings\.file\("([^"]+)"\)',
                _inject_aqueduct_settings_body(),
            )
            if "/envs/" in container_path
        }
        assert injected, "no custom_settings settings modules parsed out of platform.py"
        assert self._synced() == injected

    def test_job_consumed_code_is_not_synced(self) -> None:
        # The edxapp-* Jobs run lehrer_bootstrap from the image. Synced, an
        # edit would update copies in the long-running pods and skip the
        # rebuild the Job needs to see it.
        synced_targets = {container_path for _, container_path in self._synced()}
        assert not any("lehrer_bootstrap" in path for path in synced_targets)
        star = self.STAR.read_text()
        build_deps = star.split("live_update=platform_live_update", 1)[0].rsplit(
            "deps=[", 1
        )[1]
        assert "lehrer_bootstrap" in build_deps

    def test_the_image_carries_the_bootstrap_runner(self) -> None:
        body = _inject_aqueduct_settings_body()
        assert '.directory("src/lehrer/bootstrap")' in body
        assert '"/openedx/edx-platform/lehrer_bootstrap"' in body

    def test_every_image_tarball_is_removed_on_exit(self) -> None:
        # Without the trap a build that fails after the export leaves a
        # multi-GB tarball behind in $TMPDIR.
        star = self.STAR.read_text()
        tarballs = re.findall(
            r'mktemp \\"\$\{TMPDIR:-/tmp\}/(lehrer-[a-z]+)-XXXXXX\.tar', star
        )
        assert sorted(tarballs) == [
            "lehrer-codejail",
            "lehrer-notes",
            "lehrer-platform",
        ]
        assert star.count('"trap \'rm -f \\"$tmp\\"\' EXIT && "') == len(tarballs)

    def test_every_build_prunes_its_older_images(self) -> None:
        # skips_local_docker hides these tags from Tilt's docker_prune, so a
        # build that pushes without pruning accumulates one image per rebuild.
        star = self.STAR.read_text()
        assert star.count("custom_build(") == star.count("push_and_prune\n")
        assert star.count("docker push $EXPECTED_REF") == 1

    _EXPECTED_REF = "localhost:5100/openedx-x:tilt-build-3"
    _LISTED = f"{_EXPECTED_REF}\nlocalhost:5100/openedx-x:tilt-build-1\n"
    _STUB_DOCKER = """#!/bin/sh
case "$1" in
push) exit "${PUSH_RC:-0}";;
images) [ -z "$IMAGES_FAIL" ] || exit 1; printf '%s' "$IMAGES_OUT";;
rmi) shift; echo "rmi $*"; exit "${RMI_RC:-0}";;
esac
"""

    def _run_push_and_prune(
        self, tmp_path: Path, **env: str
    ) -> subprocess.CompletedProcess[str]:
        # The Starlark expression is also a valid Python one.
        expr = re.search(
            r"push_and_prune = (\(.*?\n    \))", self.STAR.read_text(), re.DOTALL
        )
        assert expr
        command = eval(expr.group(1))  # noqa: S307 - our own source file
        docker = tmp_path / "docker"
        docker.write_text(self._STUB_DOCKER)
        docker.chmod(0o755)
        return subprocess.run(  # noqa: S603
            ["sh", "-c", f"set -e && EXPECTED_REF={self._EXPECTED_REF} && {command}"],  # noqa: S607
            env={"PATH": f"{tmp_path}:{os.environ['PATH']}", **env},
            capture_output=True,
            text=True,
            check=False,
        )

    def test_push_and_prune_removes_only_older_tags(self, tmp_path: Path) -> None:
        result = self._run_push_and_prune(tmp_path, IMAGES_OUT=self._LISTED)
        assert result.returncode == 0
        assert result.stdout == "rmi localhost:5100/openedx-x:tilt-build-1\n"

    def test_push_and_prune_fails_on_a_failed_push(self, tmp_path: Path) -> None:
        result = self._run_push_and_prune(
            tmp_path, PUSH_RC="1", IMAGES_OUT=self._LISTED
        )
        assert result.returncode != 0
        assert result.stdout == ""

    @pytest.mark.parametrize("failure", [{"IMAGES_FAIL": "1"}, {"RMI_RC": "1"}])
    def test_push_and_prune_warns_on_a_failed_prune(
        self, tmp_path: Path, failure: dict[str, str]
    ) -> None:
        result = self._run_push_and_prune(tmp_path, IMAGES_OUT=self._LISTED, **failure)
        assert result.returncode == 0
        assert "WARNING: could not prune" in result.stderr

    def test_push_and_prune_skips_rmi_with_nothing_older(self, tmp_path: Path) -> None:
        result = self._run_push_and_prune(tmp_path, IMAGES_OUT=self._EXPECTED_REF)
        assert result.returncode == 0
        assert result.stdout == ""

    def test_teardown_removes_only_pushed_build_images(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        captured: list[tuple[str, ...]] = []
        removed: list[tuple[str, ...]] = []

        def fake_capture(*argv: str, **_: Any) -> str:
            captured.append(argv)
            return "localhost:5100/openedx-platform:tilt-build-2\n"

        monkeypatch.setattr(local_dev, "capture", fake_capture)
        monkeypatch.setattr(local_dev, "run", lambda *a, **k: removed.append(a))
        local_dev._remove_pushed_images()
        assert "reference=localhost:5100/openedx-*:tilt-build-*" in captured[0]
        assert removed == [
            ("docker", "rmi", "localhost:5100/openedx-platform:tilt-build-2")
        ]

    def test_teardown_skips_rmi_with_no_pushed_images(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        removed: list[tuple[str, ...]] = []
        monkeypatch.setattr(local_dev, "capture", lambda *a, **k: "")
        monkeypatch.setattr(local_dev, "run", lambda *a, **k: removed.append(a))
        local_dev._remove_pushed_images()
        assert removed == []

    def test_teardown_looks_where_the_build_writes(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        # ${TMPDIR:-/tmp}, not gettempdir(): that would also follow $TEMP.
        build_dir, other_dir = tmp_path / "build", tmp_path / "other"
        build_dir.mkdir()
        other_dir.mkdir()
        leftover = build_dir / "lehrer-platform-abc123.tar"
        decoy = other_dir / "lehrer-platform-def456.tar"
        leftover.touch()
        decoy.touch()
        monkeypatch.setenv("TMPDIR", str(build_dir))
        monkeypatch.setenv("TEMP", str(other_dir))
        monkeypatch.setattr(local_dev.shutil, "rmtree", lambda *a, **k: None)
        local_dev._clean_temp_artifacts()
        assert not leftover.exists()
        assert decoy.exists()

    def test_lehrer_base_reaches_both_services(self) -> None:
        # The build injects lehrer's base.py into lms and cms; the star syncs
        # it to one and copies it to the other in-pod.
        injected = set(
            re.findall(
                r'\.with_file\(\s*"(/openedx/[^"]+)",\s*lehrer_base,',
                _inject_aqueduct_settings_body(),
            )
        )
        lms, cms = (
            "/openedx/edx-platform/lms/envs/models/base.py",
            "/openedx/edx-platform/cms/envs/models/base.py",
        )
        assert injected == {lms, cms}
        star = self.STAR.read_text()
        assert f'sync(lehrer_base, "{lms}")' in star
        # A plain cp fails in the pod: the image's file is root-owned and the
        # pod runs as app, which can only replace it, not write into it.
        assert f'"cp --remove-destination {lms}" +\n            " {cms}"' in star

    @pytest.mark.parametrize(
        "job", ["edxapp-migrate", "edxapp-search-indices", "edxapp-provision"]
    )
    def test_platform_image_jobs_wait_for_a_trigger(self, job: str) -> None:
        # A finished Job's pod cannot be live-updated, and Tilt rebuilds the
        # image for that resource instead, undoing the live update.
        star = self.STAR.read_text()
        block = star.split(f'k8s_resource(\n        "{job}",', 1)[1].split(
            "\n    )", 1
        )[0]
        assert "trigger_mode=TRIGGER_MODE_MANUAL" in block

    def test_every_platform_image_job_is_covered(self) -> None:
        platform = _paths.local_dev_dir() / "manifests" / "platform"
        jobs = {
            doc["metadata"]["name"]
            for path in platform.glob("job-*.yaml")
            for doc in yaml.safe_load_all(path.read_text())
            if doc and "openedx-platform" in json.dumps(doc)
        }
        # edxapp-demo-course is manual already (it clones over the network).
        assert jobs == {
            "edxapp-migrate",
            "edxapp-search-indices",
            "edxapp-provision",
            "edxapp-demo-course",
        }


# Real first lines from each tool, so a format change shows up as a parse
# failure here rather than as a silently skipped check.
_CURRENT_TOOL_OUTPUT = {
    "k3d": "k3d version v5.8.3\nk3s version v1.31.5-k3s1 (default)",
    "kubectl": "Client Version: v1.36.4\nKustomize Version: v5.8.1",
    "tilt": "v0.37.7, built 2026-08-15",
    "helm": "v4.2.2+gb05881c",
    "dagger": "dagger v0.21.9 (image://registry.dagger.io/engine:v0.21.9) linux/amd64",
    "docker": "Docker version 29.7.2, build a7dcaa6fdb",
}


class TestToolVersions:
    """`lehrer dev check` must reject a tool that is present but too old.

    Checking presence alone let an old k3d/tilt/dagger through, which then
    failed inside `setup` or Tilt with an error that never names the version.
    """

    @pytest.mark.parametrize(
        ("cmd", "expected"),
        [
            ("k3d", (5, 8, 3)),
            ("kubectl", (1, 36, 4)),
            ("tilt", (0, 37, 7)),
            ("helm", (4, 2, 2)),
            ("dagger", (0, 21, 9)),
            ("docker", (29, 7, 2)),
        ],
    )
    def test_parses_real_version_output(
        self, cmd: str, expected: tuple[int, int, int]
    ) -> None:
        assert local_dev._parse_version(_CURRENT_TOOL_OUTPUT[cmd]) == expected

    def test_every_tool_has_sample_output(self) -> None:
        checked = {cmd for cmd, _, _ in local_dev._dependencies()}
        assert checked == set(_CURRENT_TOOL_OUTPUT)

    def test_dagger_floor_is_the_module_engine_version(self) -> None:
        engine = json.loads((_paths.repo_root() / "dagger.json").read_text())
        floors = {cmd: floor for cmd, floor, _ in local_dev._dependencies()}
        assert floors["dagger"] == engine["engineVersion"].removeprefix("v")

    def test_k3d_floor_matches_the_cluster_config_schema(self) -> None:
        # k3d.io/v1alpha5 first shipped in k3d 5.5.0. Moving the config to a
        # newer schema means raising the floor with it.
        api_version = yaml.safe_load(_paths.k3d_config().read_text())["apiVersion"]
        floors = {cmd: floor for cmd, floor, _ in local_dev._dependencies()}
        assert (api_version, floors["k3d"]) == ("k3d.io/v1alpha5", "5.5")

    def _check(self, monkeypatch: pytest.MonkeyPatch, outputs: dict[str, str]) -> None:
        monkeypatch.setattr(local_dev, "have", lambda cmd: cmd in outputs)
        monkeypatch.setattr(
            local_dev, "capture", lambda cmd, *args, **kwargs: outputs[cmd]
        )
        local_dev.check_deps()

    def test_current_tools_pass(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        self._check(monkeypatch, _CURRENT_TOOL_OUTPUT)
        assert "OK:      k3d 5.8.3" in capsys.readouterr().out

    def test_too_old_tool_fails(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        outputs = {**_CURRENT_TOOL_OUTPUT, "k3d": "k3d version v5.4.9"}
        with pytest.raises(SystemExit):
            self._check(monkeypatch, outputs)
        assert "TOO OLD: k3d 5.4.9 (need >= 5.5)" in capsys.readouterr().out

    def test_missing_tool_fails(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        outputs = {k: v for k, v in _CURRENT_TOOL_OUTPUT.items() if k != "tilt"}
        with pytest.raises(SystemExit):
            self._check(monkeypatch, outputs)
        assert "MISSING: tilt" in capsys.readouterr().out

    def test_unreadable_version_is_reported_not_fatal(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        self._check(monkeypatch, {**_CURRENT_TOOL_OUTPUT, "tilt": "dev build"})
        assert "UNKNOWN: tilt" in capsys.readouterr().out


def _start_tilt_args(monkeypatch: pytest.MonkeyPatch, **kwargs: Any) -> list[str]:
    """Return the arguments ``lehrer dev start`` passes after ``tilt up --``."""
    ran: list[tuple[str, ...]] = []
    for warning in (
        "_warn_on_stale_mariadb_secret_ref",
        "_warn_on_uncollated_edxapp_database",
        "_warn_on_stale_loadbalancer_ports",
    ):
        monkeypatch.setattr(local_dev, warning, lambda: None)
    monkeypatch.setattr(local_dev, "_cluster_state", lambda: "absent")
    monkeypatch.setattr(local_dev, "run", lambda *a, **k: ran.append(a))
    local_dev.start(**kwargs)
    (tilt_up,) = ran
    return list(tilt_up[tilt_up.index("--") + 1 :]) if "--" in tilt_up else []


class TestPlatformSource:
    """``lehrer dev start --platform-source`` builds the image from a checkout."""

    STAR = _paths.local_dev_dir() / "lehrer-core.star"

    def test_a_relative_checkout_reaches_tilt_as_an_absolute_path(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        # Tilt resolves a relative path against its own cwd, not the caller's.
        (tmp_path / "edx-platform").mkdir()
        monkeypatch.chdir(tmp_path)
        args = _start_tilt_args(monkeypatch, platform_source="edx-platform")
        assert args == ["--platform-source", str(tmp_path / "edx-platform")]

    def test_omitted_leaves_the_cell_repo_in_charge(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        assert "--platform-source" not in _start_tilt_args(monkeypatch)

    def test_the_platform_build_passes_the_checkout_as_source(self) -> None:
        star = self.STAR.read_text()
        build = star.split("ref=platform_image,", 1)[1].split("custom_build(", 1)[0]
        assert "platform_source_flag +" in build
        assert 'platform_source_flag = " --source \'" + platform_source + "\'"' in star

    def test_only_dependency_manifests_of_the_checkout_are_watched(self) -> None:
        # Watching the whole tree would turn every edit into a full build.
        star = self.STAR.read_text()
        build = star.split("ref=platform_image,", 1)[1].split("custom_build(", 1)[0]
        assert "] + platform_source_deps," in build
        assert "platform_source," not in build


class TestAuthoringSource:
    """``lehrer dev start --authoring-source`` builds the authoring MFE from a checkout."""

    STAR = _paths.local_dev_dir() / "lehrer-core.star"

    def _build(self) -> str:
        star = self.STAR.read_text()
        return star.split('ref="openedx-mfe-authoring",', 1)[1].split(
            "skips_local_docker", 1
        )[0]

    def test_a_relative_checkout_reaches_tilt_as_an_absolute_path(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        (tmp_path / "frontend-app-authoring").mkdir()
        monkeypatch.chdir(tmp_path)
        args = _start_tilt_args(monkeypatch, authoring_source="frontend-app-authoring")
        assert args == [
            "--authoring-source",
            str(tmp_path / "frontend-app-authoring"),
        ]

    def test_the_checkout_replaces_the_upstream_clone(self) -> None:
        star = self.STAR.read_text()
        assert "authoring_source_flag +" in self._build()
        assert (
            'authoring_source_flag = " --mfe-source \'" + authoring_source + "\'"'
            in star
        )
        # The upstream repo and branch are the fallback, not passed alongside.
        assert "--mfe-repo" not in self._build()

    def test_only_package_manifests_of_the_checkout_are_watched(self) -> None:
        star = self.STAR.read_text()
        assert "] + authoring_source_deps," in self._build()
        deps = star.split("authoring_source_deps = [", 1)[1].split("]", 1)[0]
        assert set(re.findall(r'"/([^"]+)"', deps)) == {
            "package.json",
            "package-lock.json",
        }

    def test_the_checkout_must_be_frontend_app_authoring(self) -> None:
        # The name the star checks is the one upstream publishes.
        star = self.STAR.read_text()
        assert 'AUTHORING_PACKAGE = "@edx/frontend-app-authoring"' in star
        assert ').get("name") != AUTHORING_PACKAGE' in star
