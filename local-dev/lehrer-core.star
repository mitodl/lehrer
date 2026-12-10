# lehrer-core.star — reusable Tilt logic for lehrer-based Open edX deployments.
#
# Usage: load this file and call setup(cfg) with a configuration dict.
#
# Every key below is read by setup(); there are no optional ones, and a key
# that stops having a consumer should be deleted here and in the callers
# rather than left as decoration that looks configurable but is not. setup()
# fails on a missing key and on one it does not read, so a caller written
# against a newer or older lehrer checkout stops at load instead of running
# with part of its config silently dropped.
#
#   load("./lehrer-core.star", "setup")
#   setup({
#     "deploy_config":   "/abs/path/to/deployments/generic",
#     "registry":        "localhost:5100",         # host-side push URL
#     "registry_k8s":    "lehrer-registry:5000",   # cluster-side pull URL
#     "namespace":       "openedx",
#     "manage_infra":    True,   # install MySQL/MongoDB/Redis via Helm
#     "mysql_managed":   True,   # install MySQL (independent of manage_infra)
#     "mongo_managed":   True,   # install MongoDB (independent of manage_infra)
#     "ingress":         "traefik",   # or "apisix"
#     "mfe_hot_reload":  False,
#     "release_name":    "master",
#     # Also picks the one MFE Site Project the stack serves: the site directory
#     # of that name, or the deployment's only one (see _active_site).
#     "deploy_name":     "generic",
#     "settings_ns":     "production",
#     # Absolute paths to local checkouts to build from, or "" to clone the
#     # build manifest's platform branch and the upstream authoring MFE.
#     "platform_source": "",   # an edx-platform checkout
#     "authoring_source": "",  # a frontend-app-authoring checkout
#     "notes_repo":     "https://github.com/openedx/edx-notes-api",
#     "helm_override_dir": "",   # path to dir with override Helm values, or ""
#     "local_dev_dir":   "/abs/path/to/lehrer/local-dev",
#     "apply_platform_configmaps": True,  # False when caller applies its own
#     # Paths to any ConfigMaps the caller layers over lms-config/cms-config
#     # (the *-config-overrides read last in envFrom). Folded into the pod
#     # fingerprint so editing one rolls the platform pods; [] when none.
#     "config_override_paths": [],
#     # Extra strings folded into that same fingerprint, for a caller whose
#     # override ConfigMaps are rendered before being applied (e.g. a
#     # find-and-replace on a hostname) — hashing config_override_paths alone
#     # hashes the pre-render file, so a render-only edit would not roll the
#     # pods. [] when the caller applies its override ConfigMaps unmodified.
#     "config_override_extra_hash_input": [],
#     # Create the openedx-secrets Secret from local-dev/secret-defaults.yaml.
#     # True for a caller whose cluster does not already have it (anyone not
#     # running `lehrer dev setup`, which creates it from the same file).
#     "manage_secrets":  False,
#   })

load("ext://helm_resource", "helm_resource", "helm_repo")

# Chart versions are pinned because an unpinned install takes whatever the
# repo serves, and valkey-helm 1.0.0 broke `lehrer dev start` that way. The
# `# renovate:` comments feed the customManager in renovate.json, which opens
# a PR for each new release; keep each one directly above its constant.
# renovate: datasource=helm registryUrl=https://helm.mariadb.com/mariadb-operator depName=mariadb-operator
MARIADB_OPERATOR_CHART_VERSION = "26.10.2"
# renovate: datasource=helm registryUrl=https://mongodb.github.io/helm-charts depName=community-operator
MONGODB_OPERATOR_CHART_VERSION = "0.13.0"
# renovate: datasource=helm registryUrl=https://valkey.io/valkey-helm/ depName=valkey
VALKEY_CHART_VERSION = "1.0.0"

# The package.json name of frontend-app-authoring, which --authoring-source has
# to point at.
AUTHORING_PACKAGE = "@edx/frontend-app-authoring"

def _dev_hosts(frontend_dir):
    """Return the deployment's local-dev hostname declarations.

    ``shared/src/dev-hosts.json`` is the one place a deployment's local-dev
    hostnames are set: every ``site.config.dev.tsx`` imports it as
    ``@shared/dev-hosts.json``, so what the tooling reads here is what the
    bundle was built with.
    """
    hosts_path = frontend_dir + "/shared/src/dev-hosts.json"
    if not os.path.exists(hosts_path):
        fail(
            "The MFE build needs " + hosts_path + ", declaring lmsBaseUrl " +
            "and a baseUrl per Site Project."
        )
    return decode_json(str(read_file(hosts_path)))


def _active_site(site_projects, dev_hosts, deploy_name, frontend_dir):
    """Return the one Site Project this stack builds or watches.

    A local stack runs a single deployment's Open edX, never two at once, so it
    serves only that deployment's site: the directory named after deploy_name
    (mit-ol: mitxonline, mitx, xpro), the one dev-hosts.json's deploymentSites
    maps it to (mitx-staging: mitx), or the only one there is (generic).
    Building the others would cost a dagger run each for sites nothing reaches.
    """
    if deploy_name in site_projects:
        return deploy_name
    mapped = dev_hosts.get("deploymentSites", {}).get(deploy_name)
    if mapped:
        if mapped not in site_projects:
            fail(
                "dev-hosts.json maps deployment '" + deploy_name + "' to Site " +
                "Project '" + mapped + "', which is not a directory in " +
                frontend_dir + "."
            )
        return mapped
    if len(site_projects) == 1:
        return site_projects[0]
    fail(
        "Deployment '" + deploy_name + "' has no Site Project in " +
        frontend_dir + " (" + ", ".join(site_projects) + "): no directory of " +
        "that name, and no entry for it under deploymentSites in " +
        "shared/src/dev-hosts.json. Local dev serves one site per stack."
    )


def _origin(url):
    """Return scheme://host[:port] of an absolute URL."""
    scheme, rest = url.split("://", 1)
    return scheme + "://" + rest.split("/")[0]


def _site_base_url(dev_hosts, site_name, frontend_dir):
    sites = dev_hosts.get("sites", {})
    if site_name not in sites:
        fail(
            "MFE site '" + site_name + "' has no baseUrl in " + frontend_dir +
            "/shared/src/dev-hosts.json."
        )
    return sites[site_name]


def _serves_under_lms(dev_hosts, site_name, frontend_dir):
    """Whether a Site Project is served as the LMS's /apps sub-path.

    That is the topology ol-infrastructure deploys (Fastly's "Handle Site
    Project routing" in applications/edxapp): the site's baseUrl is the LMS
    origin, its assets live under /apps/<site>-site/ and its routes under
    /apps/. A site with an origin of its own gets a host of its own instead,
    which is vanilla Open edX's topology.
    """
    base_url = _site_base_url(dev_hosts, site_name, frontend_dir)
    return _origin(base_url) == _origin(dev_hosts["lmsBaseUrl"])


def _base_url_port(dev_hosts, site_name, frontend_dir):
    """Return the port in a Site Project's dev ``baseUrl``, or "" if it has none."""
    base_url = _site_base_url(dev_hosts, site_name, frontend_dir)
    parts = _origin(base_url).split("://")[1].split(":")
    if len(parts) == 2 and parts[1].isdigit():
        return parts[1]
    return ""


def _dev_server_port(frontend_dir, site_name):
    """Return the host port a site's hot-reload dev server binds.

    Declared in ``dev-ports.yaml`` next to the Site Projects rather than
    derived from the site's baseUrl, since the two answer different questions
    — see the comments in that file.
    """
    ports_path = frontend_dir + "/dev-ports.yaml"
    if not os.path.exists(ports_path):
        fail(
            "--mfe-hot-reload needs " + ports_path + ", declaring a host port " +
            "for " + site_name + "."
        )
    declared = decode_yaml(read_file(ports_path))
    if site_name not in declared:
        fail(
            "MFE site '" + site_name + "' has no dev-server port in " +
            ports_path + "."
        )
    return str(declared[site_name])

def secret_manifest(local_dev, namespace):
    """Build the openedx-secrets Secret from the shared secret-defaults.yaml.

    The same file `lehrer dev setup` reads, so a caller composing this stack
    into a cluster it already owns gets a Secret identical to the one lehrer's
    own cluster gets, instead of hand-maintaining a second copy that drifts.

    Values come from the environment when set, falling back to the committed
    local-dev default. stringData keeps them literal — no base64 in Starlark.
    """
    path = local_dev + "/secret-defaults.yaml"
    parsed = decode_yaml(read_file(path))

    data = {}
    for entry in parsed["secrets"]:
        key = entry["key"]
        data[key] = str(os.environ.get(key, entry["default"]))
    # A mirrored key copies the resolved source value, so an override reaches
    # both it and its source.
    for entry in parsed.get("mirrors") or []:
        data[entry["key"]] = data[entry["from"]]

    return encode_yaml({
        "apiVersion": "v1",
        "kind": "Secret",
        "metadata": {"name": "openedx-secrets", "namespace": namespace},
        "type": "Opaque",
        "stringData": data,
    })


def _entrypoint_ingress(namespace, service, port):
    """Ingress sending everything on the Traefik entrypoint named after service to it.

    The entrypoints are declared in local-dev/manifests/traefik-config.yaml.
    """
    return (
        "---\n" +
        "apiVersion: networking.k8s.io/v1\n" +
        "kind: Ingress\n" +
        "metadata:\n" +
        "  name: " + service + "\n" +
        "  namespace: " + namespace + "\n" +
        "  annotations:\n" +
        "    kubernetes.io/ingress.class: traefik\n" +
        "    traefik.ingress.kubernetes.io/router.entrypoints: " + service + "\n" +
        "spec:\n" +
        "  rules:\n" +
        "  - http:\n" +
        "      paths:\n" +
        "      - path: /\n" +
        "        pathType: Prefix\n" +
        "        backend:\n" +
        "          service:\n" +
        "            name: " + service + "\n" +
        "            port:\n" +
        "              number: " + str(port) + "\n"
    )


def _mfe_workload(namespace, name, image, ready_path):
    """Deployment and Service for an nginx image serving a built MFE on port 80.

    ready_path is a path that image serves 200 on, which differs by how the
    bundle is laid out inside it.
    """
    labels = {"app": name}
    deployment = {
        "apiVersion": "apps/v1",
        "kind": "Deployment",
        "metadata": {"name": name, "namespace": namespace},
        "spec": {
            "replicas": 1,
            "selector": {"matchLabels": labels},
            "template": {
                "metadata": {"labels": labels},
                "spec": {"containers": [{
                    "name": "mfe",
                    "image": image,
                    "ports": [{"containerPort": 80}],
                    "readinessProbe": {
                        "httpGet": {"path": ready_path, "port": 80},
                        "initialDelaySeconds": 5,
                        "periodSeconds": 10,
                    },
                    "resources": {
                        "requests": {"memory": "64Mi", "cpu": "50m"},
                        "limits": {"memory": "128Mi", "cpu": "200m"},
                    },
                }]},
            },
        },
    }
    service = {
        "apiVersion": "v1",
        "kind": "Service",
        "metadata": {"name": name, "namespace": namespace},
        "spec": {
            "selector": labels,
            "ports": [{"name": "http", "port": 80, "targetPort": 80}],
            "type": "ClusterIP",
        },
    }
    return encode_yaml_stream([deployment, service])


def setup(cfg):
    """Deploy the full Open edX local dev stack from the given configuration."""

    # ------------------------------------------------------------------ #
    # Config helpers
    # ------------------------------------------------------------------ #

    unread = dict(cfg)
    skew = " The lehrer checkout is likely older or newer than the caller's Tiltfile expects."

    def take(key):
        if key not in unread:
            fail("setup() needs cfg key " + key + "." + skew)
        return unread.pop(key)

    deploy_config = take("deploy_config")
    registry = take("registry")
    registry_k8s = take("registry_k8s")
    namespace = take("namespace")
    manage_infra = take("manage_infra")
    mysql_managed = take("mysql_managed")
    mongo_managed = take("mongo_managed")
    ingress = take("ingress")
    mfe_hot_reload = take("mfe_hot_reload")
    release_name = take("release_name")
    deploy_name = take("deploy_name")
    settings_ns = take("settings_ns")
    platform_source = take("platform_source")
    authoring_source = take("authoring_source")
    notes_repo = take("notes_repo")
    helm_override_dir = take("helm_override_dir")
    local_dev = take("local_dev_dir")
    apply_configmaps = take("apply_platform_configmaps")
    manage_secrets = take("manage_secrets")
    config_override_paths = take("config_override_paths")
    config_override_extra_hash_input = take("config_override_extra_hash_input")

    if unread:
        fail(
            "setup() does not read cfg key(s) " + ", ".join(sorted(unread.keys())) +
            "." + skew
        )

    # Lehrer core settings — injected directly into the container by inject_aqueduct_settings
    # (dag.current_module().source().file("src/lehrer/settings/base.py")).
    # Must be in deps so Tilt notices when base.py changes. Only that file: the
    # build reads nothing else from the package, so anything wider is a change
    # no sync matches, which costs a full rebuild for nothing.
    lehrer_base = local_dev + "/../src/lehrer/settings/base.py"
    lehrer_bootstrap = local_dev + "/../src/lehrer/bootstrap"

    # Every image build shells out to `dagger call`, which resolves its module
    # from the working directory. Tilt runs custom_build commands in the cwd of
    # whichever Tiltfile started the run, so under composition that is the
    # caller's repo -- which has no dagger.json, so dagger loads only the core
    # API and every build dies with `unknown command "platform" for "dagger
    # call"`. Pin it to the repo that owns dagger.json. A no-op for lehrer's own
    # standalone path, where the two are already the same directory.
    lehrer_root = local_dev + "/.."

    # Absolute path to the deployment config directory.
    # Relative paths are treated as relative to local_dev (where tilt up is run from).
    if deploy_config.startswith("/"):
        dep_cfg = deploy_config.rstrip("/")
    else:
        dep_cfg = (local_dev + "/" + deploy_config).rstrip("/")

    # A local edx-platform checkout to build from instead of the cell's
    # platform_repo/platform_branch. Relative paths resolve like
    # deploy_config's.
    if platform_source and not platform_source.startswith("/"):
        platform_source = local_dev + "/" + platform_source
    platform_source = platform_source.rstrip("/")
    if platform_source and not os.path.exists(platform_source + "/manage.py"):
        fail(
            "--platform-source " + platform_source + " has no manage.py. " +
            "Point it at the root of an edx-platform checkout."
        )

    # Likewise a local frontend-app-authoring checkout for the legacy authoring
    # MFE, instead of the upstream branch for the release.
    if authoring_source and not authoring_source.startswith("/"):
        authoring_source = local_dev + "/" + authoring_source
    authoring_source = authoring_source.rstrip("/")
    if authoring_source and ingress != "traefik":
        fail(
            "--authoring-source only applies to the standalone (Traefik) stack; " +
            "a caller with its own ingress builds its own authoring MFE."
        )
    if authoring_source:
        authoring_package = authoring_source + "/package.json"
        if not os.path.exists(authoring_package) or decode_json(
            read_file(authoring_package)
        ).get("name") != AUTHORING_PACKAGE:
            fail(
                "--authoring-source " + authoring_source + " has no package.json " +
                "named " + AUTHORING_PACKAGE + ". Point it at the root of a " +
                "frontend-app-authoring checkout."
            )

    # Both paths go into the custom_build shell commands, single-quoted so a
    # path with a space stays one argument. A single quote can't be quoted
    # that way, so it is refused here instead of breaking the command.
    for flag, path in [("--platform-source", platform_source), ("--authoring-source", authoring_source)]:
        if "'" in path:
            fail(flag + " " + path + " contains a single quote; use a path without one.")

    # Images are built and referenced (here and in the static manifests) by bare
    # name, e.g. "openedx-platform", and Tilt prepends the registry. A registry
    # host in the ref would tie the manifests to one caller's registry, and Tilt
    # escapes a foreign host into the repo name ("lehrer-registry_5000_...").
    #
    # Tilt takes the registry from the cluster's local-registry-hosting
    # ConfigMap when there is one (k3d writes it), and from default_registry
    # otherwise. Either way $EXPECTED_REF is the host-side ref the build pushes
    # to, and the pods get the in-cluster one.
    default_registry(registry, host_from_cluster=registry_k8s)

    # Push, then drop this repo's older tilt-build-* tags from host Docker.
    # Every build leaves its image there under a fresh tag, and
    # skips_local_docker keeps Tilt's own docker_prune from considering them;
    # at ~6GB per platform build, one session's worth filled the disk until
    # k3s evicted the pods. The pods pull from lehrer-registry, not the host,
    # so only the newest tag is kept (for inspecting what was just deployed).
    # A failed prune warns rather than failing a build whose push succeeded.
    # The listing is captured before filtering because sh has no pipefail: in
    # a pipeline, a failed `docker images` would skip the prune silently.
    push_and_prune = (
        "docker push $EXPECTED_REF && { " +
        "imgs=$(docker images --format '{{.Repository}}:{{.Tag}}'" +
        " --filter \"reference=${EXPECTED_REF%:*}:tilt-build-*\") && " +
        "old=$(echo \"$imgs\" | grep -vxF \"$EXPECTED_REF\" || :) && " +
        "{ [ -z \"$old\" ] || docker rmi $old; } || " +
        "echo \"WARNING: could not prune older ${EXPECTED_REF%:*} images\" >&2; }"
    )

    def helm_values(filename):
        if helm_override_dir:
            override = helm_override_dir + "/" + filename
            if os.path.exists(override):
                return override
        return local_dev + "/helm/" + filename

    # ------------------------------------------------------------------ #
    # Infrastructure (Helm)
    # ------------------------------------------------------------------ #

    # Each helm_repo registers a local_resource named after the repo that runs
    # `helm repo add`. The extension only orders a helm_resource after the
    # resources named in its resource_deps, so every chart install names its
    # repo there; otherwise it races the add and fails with "repo not found".

    # The MariaDB CR reads MYSQL_ROOT_PASSWORD from this Secret and the MongoDB
    # CR reads MONGO_PASSWORD, so it has to land before either operator CR is
    # applied — hence its own resource, named in their resource_deps below.
    secret_deps = []
    if manage_secrets:
        k8s_yaml(secret_manifest(local_dev, namespace))
        k8s_resource(
            new_name="openedx-secrets",
            objects=["openedx-secrets:Secret:" + namespace],
            labels=["infra"],
        )
        secret_deps = ["openedx-secrets"]

    if manage_infra or mysql_managed:
        # Install the MariaDB operator in its own namespace, then apply the
        # MariaDB CR (+ Database/Grant CRs) in the application namespace.
        helm_repo("mariadb", "https://helm.mariadb.com/mariadb-operator", labels=["infra"])
        helm_resource(
            "mariadb-operator",
            "mariadb/mariadb-operator",
            namespace="mariadb-operator",
            flags=[
                "--values",
                helm_values("mariadb-operator-values.yaml"),
                "--create-namespace",
                "--version",
                MARIADB_OPERATOR_CHART_VERSION,
            ],
            resource_deps=["mariadb"],
            labels=["infra"],
        )
        k8s_yaml(local_dev + "/manifests/infra/mariadb.yaml")
        # Group all MariaDB CRs so Tilt waits for the operator CRDs before
        # applying them (Database/Grant kinds don't exist until the chart installs).
        k8s_resource(
            new_name="mysql",
            objects=[
                "mysql:MariaDB:openedx",
                "mysql-database:Database:openedx",
                "notes:Database:openedx",
                "edxapp-csmh:Database:openedx",
                "edxapp-grant-edxapp:Grant:openedx",
                "edxapp-grant-notes:Grant:openedx",
                "edxapp-grant-csmh:Grant:openedx",
            ],
            resource_deps=["mariadb-operator"] + secret_deps,
            labels=["infra"],
        )

    if manage_infra or mongo_managed:
        # Install the MongoDB Community Operator, then apply the MongoDBCommunity CR.
        helm_repo("mongodb", "https://mongodb.github.io/helm-charts", labels=["infra"])
        helm_resource(
            "mongodb-operator",
            "mongodb/community-operator",
            namespace="mongodb-operator",
            flags=[
                "--values",
                helm_values("mongodb-operator-values.yaml"),
                "--create-namespace",
                "--version",
                MONGODB_OPERATOR_CHART_VERSION,
            ],
            resource_deps=["mongodb"],
            labels=["infra"],
        )
        k8s_yaml(local_dev + "/manifests/infra/mongodb.yaml")
        # Group MongoDB CRs so Tilt waits for the operator CRDs before applying.
        # Name is "mongodb-cr" (not "mongodb") to avoid collision with the
        # helm_repo("mongodb", ...) local_resource that Tilt registers.
        k8s_resource(
            new_name="mongodb-cr",
            objects=[
                "mongodb:MongoDBCommunity:openedx",
            ],
            resource_deps=["mongodb-operator"] + secret_deps,
            labels=["infra"],
        )

    if manage_infra:
        # Valkey (Redis-compatible fork), standalone. The chart names its
        # Service "<release>-valkey", so release "redis" yields "redis-valkey"
        # — the host CELERY_BROKER_HOSTNAME points at in the platform
        # configmaps.
        helm_repo("valkey", "https://valkey.io/valkey-helm/", labels=["infra"])
        helm_resource(
            "redis",
            "valkey/valkey",
            namespace=namespace,
            flags=[
                "--values",
                helm_values("valkey-values.yaml"),
                "--create-namespace",
                "--version",
                VALKEY_CHART_VERSION,
            ],
            resource_deps=["valkey"],
            labels=["infra"],
        )

    # Platform depends on the database CRs being submitted (not just the operators),
    # so Tilt won't start platform pods before the MariaDB/MongoDB CRDs exist.
    infra_deps = []
    if manage_infra or mysql_managed:
        infra_deps.append("mysql")
    if manage_infra or mongo_managed:
        infra_deps.append("mongodb-cr")
    if manage_infra:
        infra_deps.append("redis")

    # Typesense (forum search, edx-search's engine, and Studio content search
    # on openedx-search) and Meilisearch (notes, and Studio content search
    # either way) are not gated on manage_infra: a cluster this
    # stack composes into runs neither, so lehrer runs both in its own
    # namespace either way. Their keys come from openedx-secrets.
    k8s_yaml(local_dev + "/manifests/search/typesense.yaml")
    # Studio search on openedx-search has the browser query Typesense directly
    # when it is the selected backend (TYPESENSE_PUBLIC_URL in cms-config),
    # the same way as Meilisearch below.
    k8s_resource(
        "typesense",
        port_forwards=["8108:8108"] if ingress == "traefik" else [],
        resource_deps=secret_deps,
        labels=["infra"],
    )
    # The search-only key Studio signs the browser's Typesense keys with. It
    # stays out of infra_deps: only a Studio pointed at Typesense needs it,
    # and a cluster set up before TYPESENSE_SEARCH_API_KEY existed has no
    # value for it until `lehrer dev setup` runs again, which would otherwise
    # hold every platform resource on a Job that cannot start.
    k8s_yaml(local_dev + "/manifests/search/typesense-search-key-job.yaml")
    k8s_resource(
        "typesense-search-key",
        resource_deps=["typesense"],
        labels=["infra"],
    )
    k8s_yaml(local_dev + "/manifests/search/meilisearch.yaml")
    # The browser queries Meilisearch directly (MEILISEARCH_PUBLIC_URL in
    # cms-config). Behind Traefik that is this port-forward; a caller with its
    # own ingress routes to the Service and overrides the URL instead.
    k8s_resource(
        "meilisearch",
        port_forwards=["7700:7700"] if ingress == "traefik" else [],
        resource_deps=secret_deps,
        labels=["infra"],
    )
    # Studio and notes both fail without their API key, so everything that
    # waits for Meilisearch waits for the key.
    k8s_yaml(local_dev + "/manifests/search/meilisearch-key-job.yaml")
    k8s_resource(
        "meilisearch-key",
        resource_deps=["meilisearch"],
        labels=["infra"],
    )
    infra_deps += [
        "typesense", "meilisearch", "meilisearch-key",
    ]

    # ------------------------------------------------------------------ #
    # Namespace
    # ------------------------------------------------------------------ #

    k8s_yaml(local_dev + "/manifests/namespace.yaml")

    # ------------------------------------------------------------------ #
    # edx-platform image build
    # ------------------------------------------------------------------ #

    platform_image = "openedx-platform"

    # Runtime settings edits are synced into the running pods instead of
    # rebuilt. A rebuild re-runs dagger, exports the whole image to a tarball,
    # loads and pushes it, and rolls every platform pod; a sync copies the
    # changed file and signals the servers.
    #
    # The table covers the settings modules inject_aqueduct_settings() in
    # src/lehrer/core/platform.py places under */envs/, which the servers
    # import; tests/cli/test_local_dev.py pins the two together. Every other
    # file under deps matches no sync on purpose, and Tilt stops a live update
    # on a file no sync covers and does the full build:
    # - assets.py, i18n.py, the *.env.yml files and build_manifest.yaml feed
    #   collectstatic or dependency resolution.
    # - lehrer_bootstrap (src/lehrer/bootstrap) is run by the edxapp-migrate,
    #   edxapp-search-indices, edxapp-provision and edxapp-demo-course Jobs,
    #   whose pods start from the
    #   image, so an edit has to reach the image. Nothing long-running imports
    #   it, set_waffle_flags.py, process_scheduled_emails.py or saml_pull.py,
    #   so syncing them would only update copies nothing executes.
    # (path under the deployment's settings/, path in the container)
    platform_settings_syncs = [
        ("lms/aqueduct.py", "/openedx/edx-platform/lms/envs/aqueduct.py"),
        ("lms/models/aqueduct.py", "/openedx/edx-platform/lms/envs/models/aqueduct.py"),
        ("cms/aqueduct.py", "/openedx/edx-platform/cms/envs/aqueduct.py"),
        ("cms/models/aqueduct.py", "/openedx/edx-platform/cms/envs/models/aqueduct.py"),
    ]
    platform_live_update = [
        sync(dep_cfg + "/settings/" + local_path, container_path)
        for local_path, container_path in platform_settings_syncs
    ]
    # Tilt maps a changed file to the first sync that matches it, so one local
    # file cannot land in two places; the CMS copy of base.py is made in-pod.
    platform_live_update += [
        sync(lehrer_base, "/openedx/edx-platform/lms/envs/models/base.py"),
        # --remove-destination because the image's copy is root-owned and the
        # pod runs as app, which may replace the file (app owns the directory)
        # but not write into it. The sync above gets away with it only because
        # tar unlinks before extracting.
        run(
            "cp --remove-destination /openedx/edx-platform/lms/envs/models/base.py" +
            " /openedx/edx-platform/cms/envs/models/base.py",
            trigger=[lehrer_base],
        ),
        # PID 1 is the server itself, since opentelemetry-instrument execs it.
        # gunicorn answers HUP by starting new workers, which import the
        # settings afresh; celery answers it by re-exec'ing itself in place.
        # Neither restarts the container, which would throw the synced files
        # away.
        run("kill -HUP 1"),
    ]

    # With --platform-source, only the checkout's dependency manifests are
    # deps, so moving a pin (uv.lock, package-lock.json) rebuilds the image.
    # The rest of the tree is not watched: the checkout is the root of the
    # build's dependency chain, so any edit to it re-runs the dependency
    # install, asset compilation and export, the same ~30 minute build a
    # build_manifest.yaml bump costs. `tilt trigger` forces that build when
    # an edit should reach the image.
    platform_source_flag = ""
    platform_source_deps = []
    if platform_source:
        platform_source_flag = " --source '" + platform_source + "'"
        platform_source_deps = [
            platform_source + "/" + manifest
            for manifest in [
                "pyproject.toml",
                "uv.lock",
                "setup.py",
                "requirements/edx/base.txt",
                "requirements/edx/assets.txt",
                "package.json",
                "package-lock.json",
            ]
            if os.path.exists(platform_source + "/" + manifest)
        ]

    custom_build(
        ref=platform_image,
        command=(
            "set -e && " +
            # The platform image is several GB, and /tmp is RAM-backed tmpfs
            # wherever systemd's tmp.mount is active; $TMPDIR lets a
            # developer put the tarball on disk instead.
            "tmp=$(mktemp \"${TMPDIR:-/tmp}/lehrer-platform-XXXXXX.tar\") && " +
            # Removes the tarball on a failed step too, not just after the push.
            "trap 'rm -f \"$tmp\"' EXIT && " +
            "dagger --progress=plain call platform build-platform" +
            " --deployment-name " + deploy_name +
            " --release-name " + release_name +
            " --settings-namespace " + settings_ns +
            " --build-manifest " + dep_cfg + "/build_manifest.yaml" +
            " --custom-settings " + dep_cfg + "/settings" +
            platform_source_flag +
            " export --path $tmp && " +
            "loaded=$(docker load -i $tmp | awk '{print $NF}') && " +
            "docker tag $loaded $EXPECTED_REF && " +
            push_and_prune
        ),
        deps=[
            dep_cfg + "/build_manifest.yaml",
            dep_cfg + "/settings",
            lehrer_base,
            lehrer_bootstrap,
        ] + platform_source_deps,
        skips_local_docker=True,
        live_update=platform_live_update,
        dir=lehrer_root,
    )

    # ------------------------------------------------------------------ #
    # codejail image build
    # ------------------------------------------------------------------ #

    codejail_image = "openedx-codejail"

    custom_build(
        ref=codejail_image,
        command=(
            "set -e && " +
            "tmp=$(mktemp \"${TMPDIR:-/tmp}/lehrer-codejail-XXXXXX.tar\") && " +
            "trap 'rm -f \"$tmp\"' EXIT && " +
            "dagger --progress=plain call codejail build" +
            " --release-name " + release_name +
            " --codejail-config " + dep_cfg + "/codejail_config" +
            " --build-manifest " + dep_cfg + "/build_manifest.yaml" +
            " export --path $tmp && " +
            "loaded=$(docker load -i $tmp | awk '{print $NF}') && " +
            "docker tag $loaded $EXPECTED_REF && " +
            push_and_prune
        ),
        deps=[dep_cfg + "/codejail_config", dep_cfg + "/build_manifest.yaml"],
        skips_local_docker=True,
        dir=lehrer_root,
    )

    # ------------------------------------------------------------------ #
    # edx-notes-api image build
    # ------------------------------------------------------------------ #

    notes_image = "openedx-notes"

    custom_build(
        ref=notes_image,
        command=(
            "set -e && " +
            "tmp=$(mktemp \"${TMPDIR:-/tmp}/lehrer-notes-XXXXXX.tar\") && " +
            "trap 'rm -f \"$tmp\"' EXIT && " +
            "dagger --progress=plain call notes build" +
            " --release-name " + release_name +
            " --notes-repo " + notes_repo +
            " --notes-config " + dep_cfg + "/notes_config" +
            " export --path $tmp && " +
            "loaded=$(docker load -i $tmp | awk '{print $NF}') && " +
            "docker tag $loaded $EXPECTED_REF && " +
            push_and_prune
        ),
        deps=[dep_cfg + "/notes_config"],
        skips_local_docker=True,
        dir=lehrer_root,
    )

    # ------------------------------------------------------------------ #
    # MFE compiled builds (one nginx image per site project)
    # ------------------------------------------------------------------ #

    frontend_dir = dep_cfg + "/mfe_slot_config/frontend"
    shared_src = frontend_dir + "/shared"
    has_shared = os.path.exists(shared_src)
    shared_src_flag = (" --shared-src " + shared_src) if has_shared else ""
    mfe_deps_base = [shared_src] if has_shared else []

    site_projects = [
        p.split("/")[-1]
        for p in str(local(
            "find " + frontend_dir + " -maxdepth 1 -mindepth 1 -type d" +
            " -not -name shared -not -name src",
            quiet=True,
        )).strip().splitlines()
        if p
    ]

    dev_hosts = _dev_hosts(frontend_dir)
    active_site = _active_site(site_projects, dev_hosts, deploy_name, frontend_dir)
    site_dir = frontend_dir + "/" + active_site
    under_lms = _serves_under_lms(dev_hosts, active_site, frontend_dir)
    # The asset prefix production builds with (ol-infrastructure's
    # site_pipeline.py), so a bundle that only works at "/" fails here too.
    # Named after the deployment, not the site directory: mitx-staging builds
    # frontend/mitx into /apps/mitx-staging-site/.
    public_path = "/apps/" + deploy_name + "-site/" if under_lms else ""
    public_path_flag = (" --public-path " + public_path) if under_lms else ""
    mfe_service = "mfe-" + active_site

    if not mfe_hot_reload:
        # Hot reload serves the site from a host dev server instead, so the
        # compiled image and its Deployment are skipped for the duration.
        mfe_image = "openedx-mfe-" + active_site
        # Under the LMS the bundle sits at its public path inside the image,
        # and a copy of its index.html at the root is what nginx's SPA
        # fallback serves for every other /apps/ route. That is the rewrite
        # Fastly does in production.
        #
        # A private directory per build, as for codejail and notes above: a
        # fixed /tmp path would be one another local user could pre-create,
        # and a fresh one leaves no previous bundle behind to clear out.
        export_dir = '"$tmp"/dist' + public_path.rstrip("/")
        spa_index = (
            " && cp " + export_dir + '/index.html "$tmp"/dist/index.html'
            if under_lms else ""
        )

        custom_build(
            ref=mfe_image,
            command=(
                "set -e && " +
                "tmp=$(mktemp -d \"${TMPDIR:-/tmp}/lehrer-mfe-XXXXXX\") && " +
                "trap 'rm -rf \"$tmp\"' EXIT && " +
                "dagger --progress=plain call mfe build-site" +
                " --site-project " + site_dir +
                shared_src_flag +
                public_path_flag +
                " export --path " + export_dir +
                spa_index + " && " +
                # dagger export creates directories 0700, which the nginx
                # worker cannot traverse once the bundle sits below /apps/.
                'chmod -R a+rX "$tmp"/dist && ' +
                "cp " + local_dev + '/nginx-mfe.conf "$tmp"/nginx-mfe.conf && ' +
                "docker build -t $EXPECTED_REF" +
                " -f " + local_dev + "/Dockerfile.mfe" +
                ' "$tmp" && ' +
                push_and_prune
            ),
            deps=[site_dir] + mfe_deps_base,
            skips_local_docker=True,
            dir=lehrer_root,
        )

    if mfe_hot_reload:
        # The dev server binds the host port declared for the site in
        # dev-ports.yaml. That port must stay clear of the ones k3d's
        # loadbalancer binds (see k3d-config.yaml), which it holds for as long
        # as the cluster is up.
        reserved = {}
        for match in str(read_file(local_dev + "/k3d-config.yaml")).split("- port: ")[1:]:
            reserved[match.split(":")[0].strip()] = True

        ports_path = frontend_dir + "/dev-ports.yaml"
        dev_port = _dev_server_port(frontend_dir, active_site)
        if dev_port in reserved:
            fail(
                "MFE site '" + active_site + "' asks for dev-server port " +
                dev_port + ", which k3d's loadbalancer binds for the cluster " +
                "ingress. Pick a free port in " + ports_path + "."
            )

        # A site with a host of its own is reached at its baseUrl directly, so
        # a dev server listening anywhere else serves a site that points at
        # nothing. Under the LMS the browser reaches it through the ingress
        # below instead, and the baseUrl's port is the LMS's.
        base_port = _base_url_port(dev_hosts, active_site, frontend_dir)
        if not under_lms and base_port and base_port != dev_port:
            fail(
                "MFE site '" + active_site + "' serves on port " + dev_port +
                " per " + ports_path + ", but its baseUrl in " +
                "shared/src/dev-hosts.json points at port " + base_port +
                ". The app would load from an address nothing is " +
                "listening on."
            )

        # A baseUrl host that does not resolve is checked by
        # `lehrer dev check --deployment-config ...`, not here: a Tiltfile
        # print() only lands in the Tilt log, mixed in with build output.
        local_resource(
            name="mfe-dev-" + active_site,
            serve_cmd=(
                "dagger --progress=plain call mfe watch-site" +
                " --site-project " + site_dir +
                shared_src_flag +
                public_path_flag +
                " up --ports " + dev_port + ":8080"
            ),
            # Same reason as lehrer_root on every custom_build above:
            # serve_cmd otherwise runs in the caller's Tiltfile directory,
            # which under composition has no dagger.json.
            serve_dir=lehrer_root,
            deps=[site_dir] + mfe_deps_base,
            labels=["mfe"],
        )

        if under_lms:
            # The cluster's way back out to the dev server on the host. k3d
            # adds host.k3d.internal to CoreDNS; Traefik follows an
            # ExternalName Service only with allowExternalNameServices, which
            # traefik-config.yaml turns on.
            k8s_yaml(encode_yaml({
                "apiVersion": "v1",
                "kind": "Service",
                "metadata": {"name": mfe_service, "namespace": namespace},
                "spec": {
                    "type": "ExternalName",
                    "externalName": "host.k3d.internal",
                    "ports": [{"name": "http", "port": int(dev_port)}],
                },
            }))

    # ------------------------------------------------------------------ #
    # K8s manifests — platform
    # ------------------------------------------------------------------ #

    if apply_configmaps:
        k8s_yaml(local_dev + "/manifests/platform/configmap-lms.yaml")
        k8s_yaml(local_dev + "/manifests/platform/configmap-cms.yaml")

    k8s_yaml(local_dev + "/manifests/platform/job-migrate.yaml")

    # The bootstrap spec the edxapp-migrate, -provision and -demo-course Jobs
    # apply is kept as a real file rather than inlined into a ConfigMap
    # manifest, so it stays schema-checked and readable. kubectl renders it
    # into the ConfigMap; --dry-run=client never contacts the cluster.
    #
    # Scoped to the deployment, like settings/, codejail_config/, notes_config/
    # and mfe_slot_config/ -- operator-specific provisioning does not belong on
    # the generic path. Unlike those four this one feeds a ConfigMap rather
    # than a custom_build, so it is watched explicitly instead of through a
    # build's deps=.
    provision_dir = dep_cfg + "/provision"
    # Checked before anything reads it, so a deployment without the file is
    # told what is missing and why, rather than failing further down in
    # whichever of kubectl, sha256sum or the watcher gets there first.
    if not os.path.exists(provision_dir + "/bootstrap.yaml"):
        fail(
            "no bootstrap.yaml in " + provision_dir + ". Every deployment " +
            "carries its own provisioning spec; copy one from another " +
            "deployment's provision/ directory to start from."
        )
    watch_file(provision_dir)
    k8s_yaml(local(
        "kubectl create configmap edxapp-bootstrap --namespace " + namespace +
        " --from-file=" + provision_dir + "/bootstrap.yaml" +
        " --dry-run=client -o yaml",
        quiet=True,
    ))
    bootstrap_spec_checksum = str(local(
        "sha256sum " + provision_dir + "/bootstrap.yaml | cut -c1-16",
        quiet=True,
    )).strip()
    for spec_job in ["job-provision.yaml", "job-search-indices.yaml"]:
        k8s_yaml(blob(str(read_file(
            local_dev + "/manifests/platform/" + spec_job
        )).replace("__BOOTSTRAP_SPEC_CHECKSUM__", bootstrap_spec_checksum)))

    k8s_yaml(local_dev + "/manifests/platform/job-demo-course.yaml")
    k8s_yaml(local_dev + "/manifests/platform/service-lms.yaml")
    k8s_yaml(local_dev + "/manifests/platform/service-cms.yaml")

    # Stamp a config hash into every platform pod template, same reason as the
    # notes deployment above: envFrom does not trigger a rollout, so without
    # this a config edit updates the ConfigMap and leaves every running pod on
    # the old values — silently, since nothing reports it.
    #
    # Covers the caller's override ConfigMaps as well as ours. A composing
    # caller applies those itself, so hashing only our files would miss exactly
    # the edits that caller makes most often.
    platform_config_files = []
    if apply_configmaps:
        platform_config_files.append(
            local_dev + "/manifests/platform/configmap-lms.yaml")
        platform_config_files.append(
            local_dev + "/manifests/platform/configmap-cms.yaml")
    platform_config_files.extend(config_override_paths)

    if platform_config_files or config_override_extra_hash_input:
        # read_file registers a Tilt watch on each path, so an edit re-runs the
        # Tiltfile and recomputes this; `cat` alone would hash the file without
        # ever being told it changed. config_override_extra_hash_input carries
        # no such watch — it exists for a value a caller already has in hand
        # (e.g. an env var it substitutes into its override ConfigMaps before
        # applying them), not a file, so an edit to it is a caller restart.
        platform_config_checksum = str(hash("\n".join(
            [str(read_file(path)) for path in platform_config_files] +
            list(config_override_extra_hash_input)
        )))
    else:
        platform_config_checksum = "none"

    for name in [
        "deployment-lms.yaml",
        "deployment-cms.yaml",
        "deployment-worker.yaml",
        "deployment-cms-worker.yaml",
    ]:
        k8s_yaml(blob(str(read_file(
            local_dev + "/manifests/platform/" + name
        )).replace("__PLATFORM_CONFIG_CHECKSUM__", platform_config_checksum)))

    # The spec all four Jobs mount. Its own resource, applied automatically,
    # because each Job resource waits for a trigger after the first run and
    # would hold back a spec edit until then. Attached to edxapp-provision, it
    # would also never be applied ahead of edxapp-migrate, which needs it first.
    k8s_resource(
        new_name="edxapp-bootstrap-spec",
        objects=["edxapp-bootstrap:ConfigMap:" + namespace],
        labels=["platform"],
    )

    # Run DB migrations once the database is up, before the services start.
    #
    # The Jobs below run on the platform image. edxapp-migrate and
    # edxapp-provision run when `tilt up` starts; after that they wait for a
    # trigger, and edxapp-demo-course only ever runs when triggered. A
    # finished Job's pod cannot be live-updated, and Tilt answers that by
    # rebuilding the whole image for the resource, so leaving them automatic
    # would turn every settings edit back into the full rebuild the
    # live_update above exists to avoid. Trigger
    # edxapp-migrate yourself after a change that brings new migrations (a
    # build_manifest.yaml bump), and edxapp-provision after editing the
    # deployment's provision/.
    k8s_resource(
        "edxapp-migrate",
        resource_deps=infra_deps + ["edxapp-bootstrap-spec"],
        trigger_mode=TRIGGER_MODE_MANUAL,
        labels=["platform"],
    )

    # Superuser, notes OAuth client and waffle flags. Needs the schema, so it
    # follows the migration Job; the LMS/CMS do not need it to boot, but the
    # stack is not usable until it has run, so it gates them too.
    k8s_resource(
        "edxapp-provision",
        resource_deps=["edxapp-migrate", "edxapp-bootstrap-spec"],
        trigger_mode=TRIGGER_MODE_MANUAL,
        labels=["platform"],
    )

    # The forum's search collection. Not in platform_deps: a cell whose forum
    # cannot use the configured backend (Ulmo, see job-search-indices.yaml)
    # fails this Job and nothing else.
    k8s_resource(
        "edxapp-search-indices",
        resource_deps=["edxapp-migrate", "edxapp-bootstrap-spec"],
        trigger_mode=TRIGGER_MODE_MANUAL,
        labels=["platform"],
    )

    # Demo course import — opt-in. It clones the course repo over the network,
    # so it is left for the developer to trigger from the Tilt UI rather than
    # added to the critical path of every `tilt up`.
    k8s_resource(
        "edxapp-demo-course",
        resource_deps=["edxapp-provision"],
        trigger_mode=TRIGGER_MODE_MANUAL,
        auto_init=False,
        labels=["platform"],
    )

    # The platform services depend on a migrated and provisioned schema, so
    # they wait for both Jobs to complete (in addition to the infra services).
    platform_deps = infra_deps + ["edxapp-migrate", "edxapp-provision"]
    # The k3d loadbalancer holds host ports 8000/8010/8001 and hands each to a
    # Traefik entrypoint of its own (see the Ingresses below). LMS, CMS and
    # notes get no port-forwards, since one on those ports fails with
    # "address already in use".
    k8s_resource(
        "lms",
        resource_deps=platform_deps,
        labels=["platform"],
    )
    k8s_resource(
        "cms",
        resource_deps=platform_deps,
        labels=["platform"],
    )
    k8s_resource(
        "lms-worker",
        resource_deps=platform_deps,
        labels=["platform"],
    )
    k8s_resource(
        "cms-worker",
        resource_deps=platform_deps,
        labels=["platform"],
    )

    # ------------------------------------------------------------------ #
    # K8s manifests — codejail
    # ------------------------------------------------------------------ #

    k8s_yaml(local_dev + "/manifests/codejail/deployment.yaml")
    k8s_yaml(local_dev + "/manifests/codejail/service.yaml")

    k8s_resource(
        "codejail",
        port_forwards=["8002:8000"],
        labels=["codejail"],
    )

    # ------------------------------------------------------------------ #
    # K8s manifests — notes
    # ------------------------------------------------------------------ #

    notes_configmap = local_dev + "/manifests/notes/configmap.yaml"
    k8s_yaml(notes_configmap)
    k8s_yaml(local_dev + "/manifests/notes/job-migrate.yaml")

    # Stamp the ConfigMap's hash into the notes pod template. Without it a
    # config edit re-runs notes-migrate against the new values while the
    # running pod keeps the old ones — envFrom does not trigger a rollout.
    notes_config_checksum = str(local(
        "sha256sum " + notes_configmap + " | cut -c1-16",
        quiet=True,
    )).strip()
    k8s_yaml(blob(str(read_file(
        local_dev + "/manifests/notes/deployment.yaml"
    )).replace("__NOTES_CONFIG_CHECKSUM__", notes_config_checksum)))

    k8s_yaml(local_dev + "/manifests/notes/service.yaml")

    # The notes database and grant come from the MariaDB CR, but the schema and
    # the search index do not — the service 500s on every annotator request
    # until this Job has run.
    k8s_resource(
        "notes-migrate",
        objects=["notes-config:ConfigMap:openedx"],
        resource_deps=infra_deps,
        labels=["notes"],
    )

    k8s_resource(
        "notes",
        resource_deps=infra_deps + ["notes-migrate"],
        labels=["notes"],
    )

    # ------------------------------------------------------------------ #
    # K8s manifests — MFE nginx deployments (generated inline)
    # ------------------------------------------------------------------ #

    if not mfe_hot_reload:
        k8s_yaml(_mfe_workload(namespace, mfe_service, mfe_image, "/"))

        k8s_resource(
            mfe_service,
            labels=["mfe"],
        )

    # ------------------------------------------------------------------ #
    # Legacy authoring MFE (Traefik standalone only)
    # ------------------------------------------------------------------ #

    # Studio's home view redirects to COURSE_AUTHORING_MICROFRONTEND_URL and
    # its header template resolves the same URL on every page, so without an
    # authoring MFE every Studio page raises ImproperlyConfigured. No release
    # publishes a frontend-base authoring app yet (frontend-app-authoring is
    # on frontend-platform on master, release/verawood and release/ulmo), so
    # the Site Projects cannot carry it and every release builds the legacy
    # one. Once a release ships a frontend-base authoring app, that release's
    # Site Project should serve it instead and this build should skip it.
    #
    # Served at /authoring on Studio's own origin, as production does
    # (ol-infrastructure's mfe pipeline builds it with BASE_URL
    # https://<studio>/authoring). On the same origin as Studio, the bundle
    # reads the LMS's host-only localhost cookies and calls Studio's APIs
    # without CORS; only its /login_refresh to the LMS is cross-origin, which
    # configmap-lms.yaml allows.
    #
    # An APISIX caller builds and routes its own (ol-infrastructure's
    # local-dev/apps/openedx/Tiltfile), with its hostnames baked in.
    if ingress == "traefik":
        legacy_slot_config = dep_cfg + "/mfe_slot_config/legacy"
        if not os.path.exists(legacy_slot_config + "/build_config.yaml"):
            fail(
                "no build_config.yaml in " + legacy_slot_config + ". Local dev " +
                "builds the legacy authoring MFE from it; an empty `mfes: {}` " +
                "is enough (see deployments/generic)."
            )
        # The slot config directory holding <deployment>/common-mfe-config.env.jsx.
        # The generic deployment keeps its as default/, the name its Site
        # Project goes by too.
        legacy_deployment = deploy_name
        if not os.path.exists(legacy_slot_config + "/" + deploy_name):
            legacy_deployment = "default"
        if not os.path.exists(
            legacy_slot_config + "/" + legacy_deployment + "/common-mfe-config.env.jsx"
        ):
            fail(
                "no " + deploy_name + "/ or default/ directory with a " +
                "common-mfe-config.env.jsx in " + legacy_slot_config + ". The " +
                "legacy authoring MFE build loads its slot config from there."
            )

        # The bundle bakes these in, so they come from the ConfigMap the
        # platform reads rather than being restated here.
        cms_urls = decode_yaml(read_file(
            local_dev + "/manifests/platform/configmap-cms.yaml"
        ))["data"]
        lms_url = cms_urls["LMS_BASE_URL"]
        studio_url = cms_urls["CMS_BASE_URL"]
        authoring_env = [
            "APP_ID=authoring",
            "PUBLIC_PATH=/authoring/",
            "BASE_URL=" + studio_url + "/authoring",
            "LMS_BASE_URL=" + lms_url,
            "STUDIO_BASE_URL=" + studio_url,
            "LOGIN_URL=" + lms_url + "/login",
            "LOGOUT_URL=" + lms_url + "/logout",
            "REFRESH_ACCESS_TOKEN_ENDPOINT=" + lms_url + "/login_refresh",
            # The names the LMS sets (JWT_AUTH_COOKIE_HEADER_PAYLOAD and
            # EDXMKTG_USER_INFO_COOKIE_NAME defaults). frontend-app-authoring's
            # .env leaves these and CSRF_TOKEN_API_PATH empty, which matches
            # no cookie and no endpoint.
            "ACCESS_TOKEN_COOKIE_NAME=edx-jwt-cookie-header-payload",  # pragma: allowlist secret
            "USER_INFO_COOKIE_NAME=edx-user-info",
            "LANGUAGE_PREFERENCE_COOKIE_NAME=openedx-language-preference",  # pragma: allowlist secret
            "CSRF_TOKEN_API_PATH=/csrf/api/v1/token",  # pragma: allowlist secret
            "SITE_NAME=Open edX",
            "DEPLOYMENT_NAME=" + deploy_name,
        ]
        authoring_branch = "master" if release_name == "master" else "release/" + release_name
        authoring_ctx = "/tmp/lehrer-mfe-dist/authoring"
        # With --authoring-source only its package manifests are deps, so a
        # dependency change rebuilds the image. Other edits do not: the
        # checkout is mounted before `npm install`, so any change to it re-runs
        # the install and the production webpack build, and saves made while
        # editing would queue one build after another. `tilt trigger
        # mfe-authoring` builds when an edit should reach the bundle.
        if authoring_source:
            authoring_source_flag = " --mfe-source '" + authoring_source + "'"
            authoring_source_deps = [
                authoring_source + "/package.json",
                authoring_source + "/package-lock.json",
            ]
        else:
            authoring_source_flag = (
                " --mfe-repo https://github.com/openedx/frontend-app-authoring" +
                " --mfe-branch " + authoring_branch
            )
            authoring_source_deps = []

        custom_build(
            ref="openedx-mfe-authoring",
            command=(
                "set -e && " +
                "rm -rf " + authoring_ctx + " && " +
                "mkdir -p " + authoring_ctx + " && " +
                "dagger --progress=plain call mfe build-legacy-configured" +
                " --mfe-name authoring" +
                authoring_source_flag +
                " --release-name " + release_name +
                " --deployment-name " + legacy_deployment +
                " --slot-config " + legacy_slot_config +
                # The function defaults to 20; frontend-app-authoring's .nvmrc
                # asks for 24 on master, release/verawood and release/ulmo.
                " --node-version 24" +
                # dagger takes a list argument comma-separated, so no value
                # above may contain a comma.
                " --env-vars '" + ",".join(authoring_env) + "'" +
                " export --path " + authoring_ctx + "/dist && " +
                "cp " + local_dev + "/nginx-mfe-legacy.conf.template " + authoring_ctx + "/ && " +
                "docker build -t $EXPECTED_REF --build-arg MFE_PATH=authoring" +
                " -f " + local_dev + "/Dockerfile.mfe-legacy " + authoring_ctx + " && " +
                push_and_prune
            ),
            # Without --authoring-source the upstream source is cloned inside
            # dagger, so nothing of it is watched here; with it, only the
            # checkout's package manifests are (see authoring_source_deps).
            # Dagger caches that clone by its arguments, so a trigger rebuilds
            # from the cached checkout; new upstream commits arrive once the
            # engine's cache drops it.
            deps=[
                legacy_slot_config,
                local_dev + "/Dockerfile.mfe-legacy",
                local_dev + "/nginx-mfe-legacy.conf.template",
            ] + authoring_source_deps,
            skips_local_docker=True,
            dir=lehrer_root,
        )

        # Ready on the prefix: the nginx config 404s everything outside it.
        k8s_yaml(_mfe_workload(
            namespace, "mfe-authoring", "openedx-mfe-authoring", "/authoring/"))
        k8s_resource("mfe-authoring", labels=["mfe"])

    # ------------------------------------------------------------------ #
    # Ingress (Traefik standalone only; APISIX handled by caller)
    # ------------------------------------------------------------------ #

    if ingress == "traefik":
        # LMS, Studio and notes each get the Traefik entrypoint their host port
        # lands on (local-dev/manifests/traefik-config.yaml) and match no host,
        # so whatever name a deployment's dev-hosts.json gives the LMS reaches
        # it.
        ingress_yaml = (
            _entrypoint_ingress(namespace, "lms", 8000) +
            _entrypoint_ingress(namespace, "cms", 8010) +
            _entrypoint_ingress(namespace, "notes", 8000) +
            # /authoring on Studio's entrypoint goes to the legacy authoring
            # MFE. A router of its own, so Traefik's default priority (rule
            # length) puts it ahead of the cms Ingress's `/`. Prefix
            # `/authoring/` plus Exact `/authoring` rather than Prefix
            # `/authoring`: Traefik v2 matches a Prefix path as a plain string
            # prefix, which would also take Studio's own /authoring-api/.
            "---\n" +
            "apiVersion: networking.k8s.io/v1\n" +
            "kind: Ingress\n" +
            "metadata:\n" +
            "  name: mfe-authoring\n" +
            "  namespace: " + namespace + "\n" +
            "  annotations:\n" +
            "    kubernetes.io/ingress.class: traefik\n" +
            "    traefik.ingress.kubernetes.io/router.entrypoints: cms\n" +
            "spec:\n" +
            "  rules:\n" +
            "  - http:\n" +
            "      paths:\n" +
            "      - path: /authoring/\n" +
            "        pathType: Prefix\n" +
            "        backend:\n" +
            "          service:\n" +
            "            name: mfe-authoring\n" +
            "            port:\n" +
            "              number: 80\n" +
            "      - path: /authoring\n" +
            "        pathType: Exact\n" +
            "        backend:\n" +
            "          service:\n" +
            "            name: mfe-authoring\n" +
            "            port:\n" +
            "              number: 80\n"
        )
        if under_lms:
            # /apps/ on the LMS's own entrypoint, as production serves it.
            # Traefik v2 ranks routers by the length of their rule string, not
            # their path, so Path(`/ws`) would lose to the LMS's
            # PathPrefix(`/`). An explicit priority puts every path here above
            # that catch-all.
            mfe_port = int(dev_port) if mfe_hot_reload else 80
            mfe_paths = [("/apps/", "Prefix")]
            # Apps the site serves at the LMS root (dev-hosts.json rootApps),
            # matched like Fastly's ^/<app>(/|$): the bare path or below it,
            # never a longer name that starts the same way.
            for app in dev_hosts.get("rootApps", {}).get(active_site, []):
                mfe_paths += [("/" + app, "Exact"), ("/" + app + "/", "Prefix")]
            if mfe_hot_reload:
                # webpack-dev-server's client opens its reload socket at /ws on
                # the page's own origin, which is the LMS's here. Exact, since
                # Traefik matches a Prefix path as a string prefix and would
                # take any LMS path that starts with /ws.
                mfe_paths.append(("/ws", "Exact"))
            ingress_yaml += "---\n" + str(encode_yaml({
                "apiVersion": "networking.k8s.io/v1",
                "kind": "Ingress",
                "metadata": {
                    "name": "mfe",
                    "namespace": namespace,
                    "annotations": {
                        "kubernetes.io/ingress.class": "traefik",
                        "traefik.ingress.kubernetes.io/router.entrypoints": "lms",
                        "traefik.ingress.kubernetes.io/router.priority": "1000",
                    },
                },
                "spec": {"rules": [{"http": {"paths": [
                    {
                        "path": path,
                        "pathType": path_type,
                        "backend": {"service": {
                            "name": mfe_service,
                            "port": {"number": mfe_port},
                        }},
                    }
                    for path, path_type in mfe_paths
                ]}}]},
            }))
        elif not mfe_hot_reload:
            # A site with a host of its own is told apart by host on the
            # default `web` entrypoint, which k3d-config.yaml maps to 8090.
            ingress_yaml += (
                "---\n" +
                "apiVersion: networking.k8s.io/v1\n" +
                "kind: Ingress\n" +
                "metadata:\n" +
                "  name: mfe\n" +
                "  namespace: " + namespace + "\n" +
                "  annotations:\n" +
                "    kubernetes.io/ingress.class: traefik\n" +
                "    traefik.ingress.kubernetes.io/router.entrypoints: web\n" +
                "spec:\n" +
                "  rules:\n" +
                "  - host: " + active_site + ".localhost\n" +
                "    http:\n" +
                "      paths:\n" +
                "      - path: /\n" +
                "        pathType: Prefix\n" +
                "        backend:\n" +
                "          service:\n" +
                "            name: " + mfe_service + "\n" +
                "            port:\n" +
                "              number: 80\n"
            )
        k8s_yaml(blob(ingress_yaml))
