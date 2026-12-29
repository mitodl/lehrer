# Lehrer - OpenEdx Platform Build Pipeline

A Dagger module for building and deploying Open edX platform images, services, and micro-frontends.

## Overview

This module provides:

- **Composable functions** - Build steps can be used independently or chained together
- **Flexibility** - Support for multiple deployments with different configurations
- **Multiple services** - Build platform, codejail, edx-notes, and MFEs
- **Local development** - Watch containers for testing MFE slot configs
- **Reproducibility** - Consistent builds across environments
- **Efficiency** - Leverages Dagger's caching and parallelization

## The `lehrer` CLI

`lehrer` is the single entrypoint for working in this repository. It is a
[cyclopts](https://cyclopts.readthedocs.io/) CLI that is intended to grow to
cover every routine task — today it manages the local k3d dev environment and
drives the Dagger build pipelines.

```bash
uv sync            # install the CLI into the project venv
uv run lehrer --help
```

Top-level command groups:

| Command | Purpose |
|---|---|
| `lehrer dev`    | Manage the local k3d Open edX dev environment |
| `lehrer build`  | Run the Dagger build pipelines |
| `lehrer compat` | Enumerate the build cells a diff affects, for the CI matrices |
| `lehrer features` | Validate and inspect feature manifests (`plans/08-feature-manifest.md`) |

### Local development

The local dev environment runs on [k3d](https://k3d.io) + [Tilt](https://tilt.dev).
The cluster lifecycle is:

```bash
lehrer dev check       # verify required tools (k3d, kubectl, tilt, helm, dagger, docker)
lehrer dev setup       # create the k3d cluster + bootstrap secrets (run once)
lehrer dev start       # tilt up — build & deploy the services
lehrer dev stop        # tilt down — remove deployed resources, keep the cluster
lehrer dev teardown    # delete the cluster and clean up all local state
lehrer dev status      # show cluster / pod state

lehrer dev db-collation  # audit MariaDB schema-collation drift (see below)
```

`setup`, `start` and `check` each take `--deployment-config <dir>`. `setup`
and `start` default to `deployments/generic`; `check` skips its deployment
hostname checks entirely when the flag is omitted. For `setup` the flag only
selects the bootstrap spec whose superuser gets reported — the cluster and the
Secret are shared — so pass `start` the same one.

Use a deployment-specific config and MFE hot-reload. `--deployment-name` picks
the `build_manifest.yaml` cell, and with it the one Site Project the stack
serves:

```bash
lehrer dev start --deployment-config ./deployments/mit-ol \
  --deployment-name mitxonline --mfe-hot-reload
```

Once the stack is up, the port picks the service, so any hostname that
resolves to 127.0.0.1 reaches it (`localhost`, or `local.openedx.io` for
mit-ol). Log in at `localhost`, though: the LMS and Studio base URLs in the
platform ConfigMaps name it, and Studio's SSO callback is registered for
`http://localhost:8010` only.

| Service | URL |
|---|---|
| LMS    | http://localhost:8000 |
| Studio | http://localhost:8010 (logs in through the LMS) |
| Course authoring MFE | http://localhost:8010/authoring |
| notes  | http://localhost:8001 |

Studio's pages live in the course-authoring MFE, which no release yet
publishes as a frontend-base app, so the Site Projects cannot carry it. The
standalone stack builds the legacy `frontend-app-authoring` for the
platform's release (`master`, or `release/<name>`) and serves it at
`/authoring` on Studio's port, where production serves it too. Dagger caches
its clone of the source, so the bundle follows upstream only as often as the
dagger engine's cache is pruned.

Each of those host ports reaches a Traefik entrypoint of its own
(`local-dev/manifests/traefik-config.yaml`), which k3d wires up when it creates
the cluster. A cluster created before that change sends all three to one
host-routed entrypoint where nothing matches, so every request 404s.
`lehrer dev setup` and `lehrer dev start` print a warning when they find one;
recreate it with `lehrer dev teardown && lehrer dev setup` (this deletes the
cluster's databases).

#### MFEs (Site Projects)

A stack serves one Site Project, the one for its deployment: the site directory
named after `--deployment-name`, the one `deploymentSites` in
`mfe_slot_config/frontend/shared/src/dev-hosts.json` maps it to (mit-ol:
`mitx-staging` uses `mitx`), or the deployment's only site (generic). Where
the site is served depends on its dev `baseUrl` in that file:

- **A sub-path of the LMS** (mit-ol). The `baseUrl` is the LMS origin, which is
  how ol-infrastructure deploys Site Projects: `/apps/<app>/...` on the LMS
  host serves the site, and its assets live under `/apps/<deployment>-site/`.
  Local dev routes `/apps/` on the LMS's port (8000) the same way, so open e.g.
  http://localhost:8000/apps/instructor-dashboard/. Apps a site serves at the
  LMS root instead (`rootApps` in `dev-hosts.json`, e.g. mitxonline's
  `/admin-console/` and `/gradebook/`) are routed there too. The compiled
  build uses the production `PUBLIC_PATH`, so a bundle that only works at `/`
  fails here too. At startup the site loads `FRONTEND_SITE_CONFIG` from the
  LMS (`configmap-lms.yaml`), which replaces the origins it was built with
  (production's, or `dev-hosts.json`'s under hot reload) with the LMS's
  `localhost:8000`. Use `localhost`, then: that is where you log in.
- **A host of its own** (generic, vanilla Open edX). The compiled site is at
  `http://<site>.localhost:8090`, and the hot-reload dev server at its
  `baseUrl`.

`--mfe-hot-reload` serves the site from a dev server on your machine *instead
of* from the cluster, so no image is built for a site you are editing live.
Under the LMS, Traefik reaches it through an ExternalName Service on
`host.k3d.internal` (`lehrer dev start` enables that in Traefik), and `/ws`
on the LMS's port carries its reload socket.

The dev server binds the port declared for the site in
`mfe_slot_config/frontend/dev-ports.yaml`. Keep it clear of the ports k3d's
loadbalancer binds (`k3d-config.yaml`: 8000, 8001, 8010, 8090); the Tiltfile
refuses to load otherwise. Defaults:

| Deployment | Site | Dev port | Dev `baseUrl` |
|---|---|---|---|
| generic | default    | 8100 | http://localhost:8100 |
| mit-ol  | mitx       | 8101 | http://local.openedx.io:8000 (LMS) |
| mit-ol  | mitxonline | 8102 | http://local.openedx.io:8000 (LMS) |
| mit-ol  | xpro       | 8103 | http://local.openedx.io:8000 (LMS) |

The port is declared rather than read out of `baseUrl` because the two answer
different questions: the port is where webpack-dev-server listens on your
machine, while `baseUrl` is where the browser reaches the app. They coincide
only when a site has a host to itself, and then the Tiltfile checks they
match.

Every `site.config.dev.tsx` imports `dev-hosts.json` as
`@shared/dev-hosts.json`, and both `lehrer dev check` and the Tiltfile read the
same file, so changing a deployment's local-dev domain is one edit and the
tooling cannot end up checking something the bundle was not built with.

mit-ol's defaults need no setup because upstream Open edX publishes
`*.local.openedx.io` as a public A record pointing at `127.0.0.1`. That does
make local dev depend on public DNS, so it breaks offline or behind a resolver
that filters the name. To check before starting:

```bash
lehrer dev check --deployment-config ./deployments/mit-ol
```

If a name does not resolve, either map it to `127.0.0.1` in `/etc/hosts` or
point `dev-hosts.json` at a name that does. A deployment whose production LMS is
`learn.mit.edu` may prefer a subdomain of it so local dev mirrors production.

To run plugins from a local checkout instead of their pinned releases, point
`--plugin-source` at a plugin monorepo laid out one package per
`src/<dir>/pyproject.toml` (open-edx-plugins is):

```bash
lehrer dev start --deployment-config ./deployments/mit-ol \
  --deployment-name mitxonline --plugin-source ../open-edx-plugins
```

Every package the cell pins that the checkout also holds is installed editable
from it, and the build log names each one it replaced. The rest of the checkout
is left out, so a plugin the deployment does not run is not registered by
accident, and a checkout holding none of the cell's packages fails the build.
Only `src/` is copied into the image, minus `.env` files, virtualenvs and build
output. Dependencies are not re-resolved: the cell's pinned environment stays
as it is and only the plugins' code changes, so a plugin change that needs a
new dependency raises an ImportError until the cell pins it (the build's boot
check catches that for code Django imports at startup). An edit
under `src/` rebuilds the platform image; it is not synced into the running
pods yet. Only the platform build takes `--plugin-source`: `lehrer build
check`, `build test` and `build test-report` still install the cell's pinned
releases.

`--plugin-source` reads a directory on your machine, so it cannot build an
image somewhere else (CI, or a QA deploy) from an unreleased plugin. For that,
push the plugin branch and temporarily replace the package's pinned line in the
cell's `packages` in `build_manifest.yaml` with a `git+` requirement:

```yaml
- git+https://github.com/mitodl/open-edx-plugins@my-branch#subdirectory=src/ol_openedx_chat
```

Keep `#subdirectory=`: without it pip builds the repository root, which in a
monorepo is not the package you changed. Do not merge that line, since it pins
the deployment to a personal branch. The two do not combine: `--plugin-source`
only replaces requirement lines that start with the package's name, not `git+`
or URL lines, so a plugin on a `git+` line stays on that branch. Restore the
pinned line before building with `--plugin-source`.

Secret values are read from the environment (`MYSQL_ROOT_PASSWORD`,
`DJANGO_SECRET_KEY`, `MONGO_PASSWORD`, `PROVISION_SUPERUSER_PASSWORD`, ...) and
fall back to safe local-dev defaults. They all land in the `openedx-secrets`
Secret, which the MariaDB and MongoDB CRs read too — so an override reaches the
operators rather than only the application.

That includes the RSA pair the LMS signs every JWT with
(`JWT_PRIVATE_SIGNING_JWK` / `JWT_PUBLIC_SIGNING_JWK_SET`). Without it no login
completes.

Search runs on Typesense (forum search, and edx-search's engine) and
Meilisearch (Studio content search for Libraries V2, and notes) in the
`openedx` namespace, keyed by `TYPESENSE_API_KEY`, `MEILISEARCH_MASTER_KEY` and
`MEILISEARCH_API_KEY`. A cluster set up before those keys existed has a Secret
without them, and the search pods stay in `CreateContainerConfigError` until
`lehrer dev setup` is re-run to rewrite the Secret. Tilt also leaves the
OpenSearch Helm release such a cluster used to run in place; remove it with
`helm --kube-context k3d-lehrer-dev uninstall opensearch -n openedx`.

Courseware search stays off: `ENABLE_COURSEWARE_INDEX` (Studio) and
`ENABLE_COURSEWARE_SEARCH` (LMS) keep their default of false, and turning them
on indexes into Typesense on the next Studio publish. edx-search has a
Typesense engine only from 5.0.0 (master and verawood), so on an Ulmo cell
neither courseware search nor forum search has a working backend here (see
`edxapp-search-indices` below).

Studio content search is on. The `meilisearch-key` Job creates the key Studio
and notes present, and `edxapp-migrate` creates Studio's indexes, in a CMS
`post_migrate` hook that only logs a warning if Meilisearch fails it. If Studio
search reports a missing index, look for "Meilisearch reconciliation" in the
`edxapp-migrate` log and trigger that Job again. Content created after that is
indexed as it is saved. A cluster that already had courses or libraries before
this has to index them once:

```bash
kubectl --context k3d-lehrer-dev -n openedx exec deploy/cms -- \
    python manage.py cms reindex_studio --settings=aqueduct
```

The browser queries Meilisearch directly, at `MEILISEARCH_PUBLIC_URL`
(`http://localhost:7700`, port-forwarded by Tilt). The Libraries V2 pages
themselves are in the course-authoring MFE at
`http://localhost:8010/authoring`.

> **Existing clusters:** the MariaDB CR used to carry its own root-password
> Secret, and `spec.rootPasswordSecretKeyRef` is immutable. A cluster created
> before that change rejects the new manifest and `lehrer dev start` fails on
> the `mysql` resource. Both `lehrer dev setup` and `lehrer dev start` detect
> this and print the fix:
>
> ```bash
> kubectl --context k3d-lehrer-dev -n openedx delete mariadb mysql
> kubectl --context k3d-lehrer-dev -n openedx delete pvc storage-mysql-0
> ```
>
> which drops the edxapp databases and lets the migrate and provision Jobs
> rebuild them. Both lines matter: the PVC is retained when the CR goes, and a
> replacement that reattaches it keeps the old databases *and* the old root
> password. Keep the `--context` too — an unqualified delete lands on whichever
> cluster your kubeconfig currently points at.

`MYSQL_ROOT_PASSWORD` is init-only. MariaDB sets root's password when it
initializes an empty datadir and never rotates it, so an override has to be set
before the **first** `lehrer dev setup`; changing it later moves the Secret but
not the server. `lehrer dev setup` notices and prints the same recreate steps.
`MONGO_PASSWORD` has no such limitation — the MongoDB operator rotates SCRAM
credentials when the referenced Secret changes.

#### Provisioning

`edxapp-migrate` creates the edxapp schema; four more Jobs turn that into a
usable stack:

| Job | Trigger | What it does |
|---|---|---|
| `edxapp-search-indices` | on `tilt up`, then manual | Forum search collection in Typesense |
| `edxapp-provision`  | on `tilt up`, then manual | Superuser, notes and Studio OAuth clients, waffle flags |
| `notes-migrate`     | automatic | edx-notes-api schema and search index |
| `edxapp-demo-course`| manual    | Imports the Open edX demo course |

`edxapp-migrate`, `edxapp-search-indices` and `edxapp-provision` run by
themselves when `tilt up` starts; after that they wait for a trigger (see
[Iterating on platform settings](#iterating-on-platform-settings) for why).
Trigger `edxapp-migrate` after a change that brings new migrations, such as a
`build_manifest.yaml` bump.

All four edxapp Jobs apply a slice of the selected deployment's
`provision/bootstrap.yaml` (`deployments/generic/provision/bootstrap.yaml`
unless `--deployment-config` names another), picked with `--steps`:

- `edxapp-migrate` runs its `migrate` step: LMS and CMS migrations, and the
  csmh database, which `migrate` never touches unless asked by alias. The LMS
  entries run in an init container with the LMS's ConfigMaps, then the CMS
  entries (`--service cms`) with Studio's, so the CMS `post_migrate` hook
  creates Studio's search indexes from the settings Studio itself runs with.
  `enterprise` and then two enterprise-integrated-channels apps are migrated
  first: two edx-enterprise migrations alter those apps' tables without
  depending on them, and the apps in turn need `enterprise`'s tables without
  depending on it. edx-submissions' `0006_mariadb_uuid_conversion`, which
  cannot run on MariaDB, is recorded as applied (`fake:`) rather than run. The
  spec's comments say why each entry exists and when it can go.
- `edxapp-search-indices` runs `search_indices`: the forum's Typesense
  collection, which forum indexes every post into and never creates. The LMS
  and Studio do not wait for it, so a cell whose forum cannot use Typesense
  (Ulmo: its forum predates the typesense client it pins) fails this Job and
  nothing else.
- `edxapp-provision` runs `users`, `oauth_applications`,
  `third_party_auth_providers`, `service_access_tokens` and `waffle_flags`: the
  `edx` / `edx` superuser (override the password with
  `PROVISION_SUPERUSER_PASSWORD` before `lehrer dev setup`), the DOT OAuth
  Application that LMS↔notes SSO signs its tokens with, the `cms-sso`
  Application Studio logs in through, and the waffle flags. The mit-ol spec
  adds the `mitxonline-api` Application MITx Online creates learners' LMS
  accounts through, an optional entry skipped unless the caller sets
  `MITXONLINE_OAUTH_REDIRECT_URIS`. It re-runs whenever the spec changes.
- `edxapp-demo-course` runs `demo_course`.

Add users, OAuth clients, flags or migrations to the spec;
`bootstrap.schema.json` describes the format, and secrets are named by the
`openedx-secrets` key that holds them, never inlined. Every step is idempotent,
so re-running is always safe.

Each deployment carries its own spec, so provisioning an operator's identity
provider or service account does not land on the generic path. A deployment's
spec repeats what the generic one declares and adds its own rows on top; a
test asserts none of them drops a shared object, so an addition to the generic
spec has to be made in each of the others too.

The runner is `src/lehrer/bootstrap`, which the platform image carries as
`lehrer_bootstrap`, so a deployed environment can apply its own spec the same
way, from the edx-platform checkout:

```bash
DJANGO_SETTINGS_MODULE=lms.envs.aqueduct python -m lehrer_bootstrap bootstrap.yaml \
    --steps migrate,users,oauth_applications,waffle_flags
```

It prints one JSON line per object applied (`{"step", "target", "result"}`) on
stdout, and everything else, including the output of `manage.py migrate`, on
stderr.

`notes-migrate` creates the tables in the `notes` database (the MariaDB CR
creates the database and the grant, but nothing creates the schema) and the
Meilisearch index, then indexes the notes already in the database (on a
cluster that used OpenSearch, those would otherwise drop out of search).
edx-notes-api writes to the index on every save, so the Job fails if
Meilisearch is unreachable or rejects the key, rather than leave a notes
service running that cannot be written to.

`edxapp-demo-course` resolves the demo course branch from the platform's own
`RELEASE_LINE`, so a named-release stack does not import master content. Set
`demo_course.branch` in the spec to pin a branch instead. It is left off
the critical path because it clones the course repo over the network. Trigger
it from the Tilt UI, or:

```bash
tilt trigger edxapp-demo-course
```

Neither migrate Job retries. MariaDB DDL is not transactional, so a migration
that dies partway leaves the tables and columns it already created behind, and a
second attempt fails on "table already exists" — burying whatever the first, real
error was. `backoffLimit: 0` keeps the original failure on screen.

#### Iterating on platform settings

Edits to these files are live-updated into the running platform pods instead of
rebuilding the image:

- `settings/{lms,cms}/aqueduct.py` and `settings/{lms,cms}/models/aqueduct.py`
- `src/lehrer/settings/base.py`

Tilt copies the changed file into every running LMS, CMS and worker container
and sends PID 1 a `HUP`. gunicorn answers by starting new workers, which import
the settings again; celery re-execs itself in place. The container is not
restarted, so the synced files stay.

Everything else the platform build reads still runs the full Dagger build.
`assets.py`, `i18n.py`, the `*.env.yml` files and `build_manifest.yaml` feed
collectstatic, compilemessages or dependency resolution, which a file copy
cannot redo. The edxapp Jobs run `lehrer_bootstrap` (`src/lehrer/bootstrap`)
from the image, so an edit to it has to reach the image before you re-trigger
them.

| Edit | Full rebuild (before) | Live update (after) |
|---|---|---|
| `settings/lms/aqueduct.py` | 31m 26s | 8s |

Measured 2026-09-14 on an i7-13800H / 49 GB WSL2 host with Tilt v0.37.7 and
Dagger v0.21.9, the second build of the same inputs on that Dagger engine.
"Full rebuild" runs from `tilt up` until the LMS answers `/heartbeat` on the new
image, with the codejail, notes and MFE images building alongside it. 1641s of it
was the platform image step: Dagger evaluating and exporting the image, then
`docker load` and a push that re-uploaded 63 of the image's 71 layers. The rest was the migrate
and provision Jobs and the pod rollout. "Live update" runs from saving the file
until the same pod answers `/heartbeat` after gunicorn has booted new workers.

The full rebuild exports the platform image, about 6 GB, as a tarball under
`$TMPDIR` (default `/tmp`). Where `/tmp` is tmpfs (systemd's `tmp.mount`
makes it one), that tarball sits in RAM; point it at disk instead:

```bash
TMPDIR=/var/tmp lehrer dev start
```

`edxapp-migrate` and `edxapp-provision` wait for a trigger once `tilt up` has
started them. A finished Job's pod cannot be live-updated, and Tilt answers that
by rebuilding the image for that resource, which would turn every settings edit
back into a full build.

#### Database collation

Every schema is created as `utf8mb4` / `utf8mb4_unicode_ci`, pinned explicitly in
`local-dev/manifests/infra/mariadb.yaml`. This is not a detail the server config
can cover for you: a schema's default collation is stored once, at
`CREATE DATABASE` time, and never follows a later change to `collation-server`.
Any `CREATE TABLE` that omits an explicit `COLLATE` inherits whatever the schema
was created with, and a foreign key between two tables on different collations is
rejected with errno 150, "Foreign key constraint is incorrectly formed" — a
migration failure that reads like a MariaDB bug and is really schema metadata
drift. It is a longstanding source of migration failures in residential MITx.

The mariadb-operator makes this easy to get wrong. `spec.database` on the MariaDB
CR does not create the schema itself; the operator turns it into a `Database` CR
named `<mariadb>-database` with no `characterSet`/`collate`, the CRD defaults
(`utf8` / `utf8_general_ci`) get stamped on, and it issues an explicit
`CREATE DATABASE edxapp CHARACTER SET = 'utf8' COLLATE = 'utf8_general_ci'`.
Declaring `mysql-database` ourselves is what stops that: the reconciler only
builds its own when that key is absent. Anything that provisions a MariaDB schema
for a lehrer deployment needs the same treatment — set the collation at creation,
and do not rely on a parameter group, which only reaches schemas created after it.

To check an existing cluster:

```bash
lehrer dev db-collation                 # report schema and table collations
lehrer dev db-collation --fix           # ALTER DATABASE drifted schemas
lehrer dev db-collation --check-tables  # also CHECK TABLE for corruption
```

`--fix` only realigns the schema-level default, which is a metadata change that
rewrites nothing — new tables land on the right collation, existing ones keep
theirs. Converting those in place is the risky half, so it is not automated; on a
dev cluster, recreate the instance and let the Jobs rebuild the schema.
`--check-tables` reports and never repairs: rebuilding a corrupt unique index can
delete the duplicate rows it was masking. This mirrors ol-infrastructure's
`bin/mariadb-collation-guard`, which is the version to reach for against deployed
environments.

`lehrer dev setup` runs the schema-level audit on an already-initialized datadir
and points here if it finds drift.

> **Existing clusters:** if your cluster predates this, the operator already
> generated a `mysql-database` Database resource on `utf8`, and `characterSet` /
> `collate` are immutable — `lehrer dev start` fails on it. Both `setup` and
> `start` detect that and print the way out. Delete the resource *after* patching
> its `cleanupPolicy` to `Skip`: the Database finalizer runs `DROP DATABASE`, so
> deleting it on the CRD's `Delete` default takes edxapp with it. The manifests
> now set `cleanupPolicy: Skip` on all three databases for that reason.

### Builds

`lehrer build` is a thin, consistent facade over the Dagger module — it saves
you from remembering the object-scoped `dagger call` paths, and any trailing
arguments are forwarded straight to Dagger. `lehrer build --help` groups the
commands the way you reason about them:

| Command | Wraps | Purpose |
|---|---|---|
| `lehrer build platform`      | `platform build-platform`   | Build the edx-platform LMS/CMS image |
| `lehrer build codejail`      | `codejail build`            | Build the codejail service image |
| `lehrer build notes`         | `notes build`               | Build the edx-notes-api image |
| `lehrer build mfe-legacy`    | `mfe build-legacy`          | Build a legacy (webpack) MFE `dist/` |
| `lehrer build mfe-site`      | `mfe build-site`            | Build an OEP-65 Site Project |
| `lehrer build check`         | `platform check-deployment` | Verify a cell's requirements install + import |
| `lehrer build verify-settings` | `platform verify-settings` | Boot a cell's committed aqueduct settings + Django system checks |
| `lehrer build test`          | `platform test`             | Run edx-platform + installed plugin tests in a built image |
| `lehrer build test-report`   | `platform test-report`      | The same run, returning an exportable JUnit + per-plugin summary |
| `lehrer build codejail-test` | `codejail test`             | Run the codejail test suite |
| `lehrer build notes-test`    | `notes test`                | Run the edx-notes-api test suite |
| `lehrer build cells`         | —                           | Print the `(release, deployment)` cells in a manifest |
| `lehrer build functions`     | `dagger functions`          | List every Dagger function |
| `lehrer build call ...`      | `dagger call ...`           | Raw passthrough for any function without a wrapper |

The cell-scoped commands (`platform`, `check`, `test`) accept a single
`<group>/<release>/<deployment>` **cell** that expands to `--build-manifest
deployments/<group>/build_manifest.yaml --release-name <release>
--deployment-name <deployment>`, so you don't repeat them:

```bash
uv sync                                          # install the CLI into the venv

# Build the edx-platform image for a cell (the manifest supplies the rest):
uv run lehrer build platform --cell mit-ol/master/mitxonline \
  --custom-settings ./deployments/mit-ol/settings

# Verify a cell (cheap → thorough):
uv run lehrer build check --cell mit-ol/master/mitxonline
uv run lehrer build test  --cell mit-ol/master/mitxonline \
  --custom-settings ./deployments/mit-ol/settings

# Other services and MFEs:
uv run lehrer build codejail --release-name master
uv run lehrer build mfe-legacy --mfe-name learning ... export --path ./dist

# Raw escape hatch for anything without a wrapper (e.g. publish, watch-site):
uv run lehrer build call mfe watch-site ...
```

The rest of this README documents the underlying Dagger functions directly;
each common one has a `lehrer build` shortcut per the table above.

## Architecture

`build-platform` is a two-base build, the way a multi-stage Dockerfile would
be. Dependencies are resolved on one base, and only `/openedx/venv`,
`/openedx/edx-platform` and `/openedx/nodeenv` are copied onto a fresh one —
so the intermediate state of the dependency resolution (uv and npm caches,
build artifacts, discarded layers) never reaches the shipped image. The
compilers and `-dev` headers do: the second base is another `apt-base`, which
installs the same toolchain the first one did.

1. **apt-base** - Base Python container with system dependencies and uv
2. **get-code** - Get edx-platform source (local or Git) and create the venv
3. **install-deps** - Install Python (uv) and Node.js (nodeenv) dependencies

then, on a second `apt-base`, with the venv and source copied across:

4. **locales** - openedx-i18n locale files (skipped by `--include-locales false`)
5. **themes** - Get theme files (local or Git)
6. **collected** - Assemble artifacts and configure the container. Takes its
   inputs from **tutor-utils** (Tutor's bin scripts) and **dockerize**
7. **fetch-translations** - Pull and compile translations
8. **build-static-assets** - Build and collect static assets
9. **inject-aqueduct-settings** - Install the aqueduct settings models
10. **docker-image** - Finalize for deployment

Unless `--verify-boot false`, the finished image is then started and Django's
system checks are run for both LMS and CMS. `publish-platform` chains onto the
returned `Container` to push it.

### Key Optimizations

- **uv for Python dependencies** - Uses Astral's uv instead of pip for significantly faster dependency resolution and installation
- **Bytecode compilation** - Pre-compiles Python bytecode during dependency installation for faster startup
- **Docker caching** - Leverages Dagger's caching for efficient rebuilds

## Functions

Every Dagger function is namespaced under a service object — `platform`, `mfe`,
`codejail`, or `notes`. Run `lehrer build functions` (or `dagger functions`) to
list them, and `dagger call <object> <function> --help` for a function's flags.

### `platform` — edx-platform

`build-platform` assembles the whole image the way a multi-stage Docker build
would: it first builds dependencies on one base (`apt-base` → `get-code` →
`install-deps`), then starts a **fresh** clean base and copies only the needed
directories across, conditionally applies `locales` (unless
`--include-locales false`) and `themes`, and finishes with `collected` →
`fetch-translations` → `build-static-assets` → `inject-aqueduct-settings` →
`docker-image`, then verifies the finished image can actually start by running
Django's system checks for both services (`--verify-boot false` to skip while
iterating). The other functions are those individual stages, plus
`check-deployment` / `verify-settings` / `test` (verification),
`publish-platform`, and `regenerate-aqueduct-settings`.

The simplest way to drive a full build is a **cell** — the deployment's
`build_manifest.yaml` supplies the platform/theme/translation repos, Python and
Node versions, and requirement pins, so you pass only the cell coordinate and
the settings directory:

```bash
# Recommended: the lehrer CLI resolves the manifest for you.
uv run lehrer build platform --cell mit-ol/master/mitxonline \
  --custom-settings ./deployments/mit-ol/settings

# The same thing as a raw dagger call:
dagger call platform build-platform \
  --build-manifest ./deployments/mit-ol/build_manifest.yaml \
  --release-name master \
  --deployment-name mitxonline \
  --custom-settings ./deployments/mit-ol/settings
```

Without a manifest, pass the build parameters explicitly:

```bash
dagger call platform build-platform \
  --deployment-name mitxonline \
  --release-name master \
  --pip-package-lists ./pip_package_lists \
  --pip-package-overrides ./pip_package_overrides \
  --custom-settings ./settings \
  --platform-repo "https://github.com/openedx/edx-platform" \
  --platform-branch master \
  --theme-repo "https://github.com/mitodl/mitxonline-theme" \
  --theme-branch main \
  --python-version 3.12
```

`build-platform` returns a `Container`; chain `publish-platform` to push it
(there is no dedicated CLI wrapper — use `lehrer build call` or a raw
`dagger call`):

```bash
dagger call platform build-platform \
  --build-manifest ./deployments/mit-ol/build_manifest.yaml \
  --release-name master --deployment-name mitxonline \
  --custom-settings ./deployments/mit-ol/settings \
  publish-platform \
  --registry ghcr.io \
  --repository mitodl/openedx-mitxonline \
  --tag master-latest \
  --username "$GITHUB_USER" \
  --password env:GITHUB_TOKEN
```

## Required Inputs

Everything the pipelines need is operator-owned and lives under
`deployments/<group>/`. Nothing is picked up implicitly from the repo root, and
the generic pipelines never fall back to MIT OL's directories — `slot_config`,
`codejail_config` and `notes_config` are all required, and omitting one fails
with an error naming the flag.

```
deployments/mit-ol/
├── build_manifest.yaml          # one cell per (release, deployment)
├── settings/                    # → --custom-settings
├── mfe_slot_config/
│   ├── legacy/                  # → --slot-config for webpack MFEs
│   └── frontend/                # → --site-project for OEP-65 Site Projects
├── codejail_config/             # → --codejail-config (01-sandbox, codejail_settings.py)
└── notes_config/                # → --notes-config (env_config.py)
```

### `build_manifest.yaml`

The declarative source of truth for a deployment group: one cell per
`(release, deployment)` pair naming the platform/theme/translations repos and
branches, the Python and Node versions, and the pinned requirement lines. It
replaces the older `pip_package_lists/` + `pip_package_overrides/` directories,
which remain supported as a lower-level alternative
(`{release_name}/{deployment_name}.txt` under each). See
`src/lehrer/core/build_manifest.py` and `plans/06-build-manifest.md`.

### `custom_settings/` (`settings/`)

```
settings/
├── lms.env.yml
├── cms.env.yml
├── lms/
│   ├── assets.py
│   ├── i18n.py
│   ├── aqueduct.py
│   └── models/
│       └── aqueduct.py
├── cms/
│   ├── assets.py
│   ├── i18n.py
│   ├── aqueduct.py
│   └── models/
│       └── aqueduct.py
├── set_waffle_flags.py
├── process_scheduled_emails.py
└── saml_pull.py
```

Every file is required. There is deliberately no top-level `models/base.py`:
`inject-aqueduct-settings` supplies that from lehrer's own
`src/lehrer/settings/base.py`, keeping the `ProductionSettingsMixin` a single
implementation rather than a per-operator copy. The full contract is in
[docs/creating-a-deployment.md](docs/creating-a-deployment.md).

## Examples

The examples below show the `lehrer build` form; the equivalent raw
`dagger call platform build-platform ...` accepts the same flags.

### Build for Multiple Deployments

```bash
# Build mitxonline
uv run lehrer build platform --cell mit-ol/master/mitxonline \
  --custom-settings ./deployments/mit-ol/settings

# Build mitx
uv run lehrer build platform --cell mit-ol/master/mitx \
  --custom-settings ./deployments/mit-ol/settings
```

### Use Local Source for Development

Any extra flags after the `--cell` are forwarded to `build-platform`:

```bash
uv run lehrer build platform --cell mit-ol/master/mitxonline \
  --custom-settings ./deployments/mit-ol/settings \
  --source ../edx-platform \
  --theme-source ../mitxonline-theme
```

### Build Without Locales

```bash
uv run lehrer build platform --cell mit-ol/master/mitxonline \
  --custom-settings ./deployments/mit-ol/settings \
  --include-locales false
```

### Python Version Selection

By default:
- **master branch**: Uses Python 3.12
- **Other releases (sumac, redwood, etc.)**: Use Python 3.11

The manifest cell can pin `python_version`; override it per-invocation with
`--python-version`:

```bash
uv run lehrer build platform --cell mit-ol/master/mitxonline \
  --custom-settings ./deployments/mit-ol/settings \
  --python-version 3.11
```

### Building the Codejail Service

The codejail service provides sandboxed Python execution for running student code:

```bash
uv run lehrer build codejail --release-name verawood \
  --codejail-config ./deployments/generic/codejail_config \
  --build-manifest ./deployments/mit-ol/build_manifest.yaml   # Python from release_python
uv run lehrer build codejail --release-name master \
  --codejail-config ./deployments/generic/codejail_config \
  --python-version 3.11

# Raw form:
dagger call codejail build --release-name master \
  --codejail-config ./deployments/generic/codejail_config
```

The Python version is `--python-version` if given, then the manifest's `release_python` entry for the release when `--build-manifest` is passed, then 3.12 for master and 3.11 for named releases. The sandbox requirements for master come from [openedx/codejail-service `requirements/sandbox`](https://github.com/openedx/codejail-service/tree/main/requirements/sandbox). Named releases (quince through verawood) use the frozen export at the last openedx-platform commit that carried `requirements/edx-sandbox`.

The build patches upstream files in three places, so the image deliberately differs from upstream (see `source_patch_script` in `src/lehrer/core/codejail.py`):

- edx-codejail's `jail_code.py` starts jailed code with `{"CODEJAIL": "1"}` instead of an empty environment, because Debian trixie's sudo segfaults on an empty one. Upstream fix: [openedx/codejail#347](https://github.com/openedx/codejail/pull/347).
- edx-codejail's `jail_code.py` first kills sandbox processes older than twice the longest `REALTIME`. codejail's time limit kills a run's process group, so processes moved into a new session outlive it and would hold the `NPROC` quota until the container restarts.
- codejailservice's `code_exec_service.py` treats the `unsafely` request key as optional, because openedx-platform master no longer sends it.

Each patch skips a file that already has the fix and fails the build if the text it replaces has changed. The patches can be removed once the image moves off codejailservice and edx-codejail 4.0.0.

codejailservice's own settings turn off every resource limit, so a deployment sets them in `codejail_config/codejail_settings.py` (see `deployments/generic/codejail_config/codejail_settings.py`). The image loads its `DeploymentConfig` class through `FLASK_APP_SETTINGS`. Two build choices keep those limits workable in Kubernetes:

- The sandbox and service users have fixed UIDs (51873 and 51874). `NPROC` counts every process and thread a UID owns in its user namespace, and codejail applies it before running sudo, so with a common UID such as 1000 the host's processes would count against it. Run the container in its own user namespace (`hostUsers: false` in Kubernetes) so containers on one host don't share the count; the UIDs stay below 65536 to fit in the range Kubernetes maps.
- The sandbox venv's `sitecustomize.py` sets `OPENBLAS_NUM_THREADS`, `OMP_NUM_THREADS` and `MKL_NUM_THREADS` to 1, since sudo clears the environment. Otherwise numpy starts a thread per node CPU, and `NPROC` and `CPU` count every thread.

codejail's documented setup confines jailed code with an AppArmor profile, which needs AppArmor on the host. The image instead installs `/sandbox/venv/bin/codejail-confine` (`src/lehrer/core/codejail_confine.py`), and a deployment points `python_bin` at it and lets its sudoers run nothing else as the sandbox user. It confines its own process with Landlock and seccomp, then runs `jailed_code` in it, so jailed code:

- reads only the sandbox venv, the interpreter's `sys.path`, the shared library directories and its run's directory, and writes only to the run's `tmp`;
- can't exec anything (`sys.executable` included), create a non-Unix socket, connect or bind TCP, ptrace, create namespaces, or use System V IPC (whose objects other runs could reach and which outlive the run), and on Landlock ABI 6+ (Linux 6.12) can't signal processes outside its run;
- can still fork and start threads, within `NPROC`, and use Unix sockets (Landlock doesn't check `connect()` to a pathname socket, so the container shouldn't expose one).

It gives the errors codejail-service's startup checks and `api_tests` expect (`PermissionError: [Errno 13]` for `os.listdir('/')`, `subprocess` and `socket()`). The node's kernel needs Landlock ABI 4 (Linux 6.7) or newer; on an older kernel, or one without Landlock, every jailed run fails rather than running unconfined. The `01-sandbox` sudoers file keeps the service user from bypassing the wrapper: it allows no `SETENV` (only `TMPDIR` passes, so `LD_PRELOAD` can't run before the wrapper confines itself) and only the exact `find` command codejail uses to clean a run's `tmp`.

### Building the edx-notes Service

The edx-notes-api service provides student annotation functionality:

```bash
uv run lehrer build notes --release-name master
uv run lehrer build notes --release-name open-release/sumac.master
uv run lehrer build notes --release-name master --python-version 3.9

# Raw form:
dagger call notes build --release-name master
```

**Note**: edx-notes-api `master` is Python 3.12-only (its `tox.ini` pins
`envlist = py{312}`). `--python-version` defaults to `3.12` for `master` and named releases; pass it explicitly to override.

### Publishing Service Images

The codejail and notes builds return a `Container`; chain `publish` to push it.
There is no dedicated CLI wrapper for the chain, so use `lehrer build call` (or
a raw `dagger call`):

```bash
# Build and publish codejail
uv run lehrer build call codejail build --release-name sumac \
  publish --address ghcr.io/mitodl/openedx-codejail:sumac

# Build and publish notes
uv run lehrer build call notes build --release-name master \
  publish --address ghcr.io/mitodl/openedx-notes:latest
```

## Building Micro-Frontends (MFEs)

The module provides functions for building Open edX Micro-Frontends with deployment-specific configurations.

### MFE Build Features

- Build any Open edX MFE from source, or from a local checkout (`--mfe-source`)
- Slot configuration files (`Footer.jsx`, `env.config.jsx`, and any file named
  by `--extra-slot-files`)
- Deployment-specific styling (`--styles-file`)
- Extra npm packages packed as static bundles (`--extra-npm-bundles`), which is
  how the learning MFE gets smoot-design and its AI-drawer components
- Build-time configuration via repeatable `--env-vars`
- Translation pulls via `--pre-build-commands` (openedx-atlas)
- Per-deployment customizations declared once in `build_config.yaml`
- Local development with hot reload

### Basic MFE Build

`lehrer build mfe-legacy` wraps `mfe build-legacy`. `--slot-config` (the
operator's slot-configuration directory) is **required**, and `export --path
./dist` writes the built bundle out:

```bash
# Build the learning MFE
uv run lehrer build mfe-legacy \
  --mfe-name learning \
  --mfe-repo https://github.com/openedx/frontend-app-learning \
  --mfe-branch open-release/sumac.latest \
  --deployment-name mitxonline \
  --slot-config ./deployments/mit-ol/mfe_slot_config/legacy \
  export --path ./dist

# Build with custom styles + an extra npm bundle. Bundle specs are
# "npm_package_spec|target_directory":
uv run lehrer build mfe-legacy \
  --mfe-name learning \
  --mfe-repo https://github.com/openedx/frontend-app-learning \
  --mfe-branch master \
  --deployment-name mitxonline \
  --slot-config ./deployments/mit-ol/mfe_slot_config/legacy \
  --styles-file mitxonline-styles.scss \
  --extra-npm-bundles "@mitodl/smoot-design|public/static/smoot-design" \
  export --path ./dist

# Raw form:
dagger call mfe build-legacy --mfe-name account \
  --mfe-repo https://github.com/openedx/frontend-app-account \
  --deployment-name mitxonline \
  --slot-config ./deployments/mit-ol/mfe_slot_config/legacy \
  export --path ./dist
```

Learning-MFE customizations (AI drawer slots, smoot-design, extra bundles) are
best captured once in a `build_config.yaml` and applied with
`build-legacy-configured` — see [Config-driven legacy
builds](#config-driven-legacy-builds-build-legacy-configured) below.

### MFE Environment Variables

MFEs bake configuration in at build time. Pass each variable with a repeatable
`--env-vars KEY=VALUE` flag:

```bash
uv run lehrer build mfe-legacy \
  --mfe-name learning \
  --mfe-repo https://github.com/openedx/frontend-app-learning \
  --deployment-name mitxonline \
  --slot-config ./deployments/mit-ol/mfe_slot_config/legacy \
  --env-vars LMS_BASE_URL=https://courses.learn.mit.edu \
  --env-vars SITE_NAME="MIT Learn" \
  --env-vars APP_ID=learning \
  export --path ./dist
```

Common variables include `LMS_BASE_URL`, `SITE_NAME`, `BASE_URL`, `APP_ID`, and
`DEPLOYMENT_NAME`. See the Concourse pipeline `values.py` for the full set a
production build supplies.

### Local MFE development (hot reload)

For iterating on slot configs without rebuilding, run the local dev environment
with MFE hot-reload:

```bash
uv run lehrer dev start --deployment-config ./deployments/mit-ol \
  --deployment-name mitxonline --mfe-hot-reload
```

For an OEP-65 Site Project specifically, `mfe watch-site` serves a built Site
Project with hot reload:

```bash
uv run lehrer build call mfe watch-site \
  --site-project ./site-project up --ports 8080:8080
# Access at http://localhost:8080
```

### Slot Configuration Files

`mfe_slot_config/legacy/` holds what `--slot-config` points at for a webpack
MFE build. Two files are looked up by name on every build:

- `Footer.jsx` — custom footer component (all MFEs)
- `{deployment}/common-mfe-config.env.jsx` — per-deployment config, installed as
  `env.config.jsx`. The learning MFE additionally picks up
  `learning-mfe-config.env.jsx`

Everything else in the directory is opt-in, named by `--extra-slot-files`,
`--styles-file` and `--extra-npm-bundles` (or resolved from `build_config.yaml`
by `build-legacy-configured`). MIT OL's directory currently supplies AI-drawer
and feedback slot components, `ResponsiveCourseTabs.jsx`, and the
`mitx-styles.scss` / `mitxonline-styles.scss` deployment stylesheets.

`mfe_slot_config/frontend/` is the OEP-65 side: one Site Project per deployment
plus a `shared/` component directory and `dev-ports.yaml`.

### Config-driven legacy builds (`build-legacy-configured`)

Rather than passing `--extra-slot-files`, `--styles-file`, and
`--extra-npm-bundles` on every invocation, an operator can describe their
customizations once in a `build_config.yaml` that lives alongside the slot
configuration. `build-legacy-configured` reads it and resolves the explicit
`build-legacy` arguments per deployment and Open edX release:

```bash
dagger call mfe build-legacy-configured \
  --mfe-name learning \
  --slot-config ./mfe_slot_config/legacy \
  --mfe-source ./frontend-app-learning \
  --deployment-name mitxonline \
  --release-name master \
  export --path ./dist
```

The config structure is defined by the Pydantic models in
`src/lehrer/core/mfe_config.py`, which are both the runtime validation layer
(a malformed file fails fast with field-level errors) and the source of a
publishable JSON Schema.

### Validating `build_config.yaml`

Generate the JSON Schema for editor or agentic validation:

```bash
dagger call mfe build-config-schema > build_config.schema.json
```

A copy generated from the models is committed at the repo root as
`build_config.schema.json` (kept in sync by a prek hook). Reference it
from the top of a `build_config.yaml` so editors validate as you type:

```yaml
# yaml-language-server: $schema=https://raw.githubusercontent.com/mitodl/lehrer/main/build_config.schema.json
```

## Composing individual build steps

All build parameters are explicit — no implicit file copying from a build context.
Use directory/file mounting for local sources:

- Pass `--source` for a local edx-platform checkout
- Pass `--theme-source` for a local theme directory
- Pass `--plugin-source` for a local plugin monorepo, installed editable in
  place of the cell's pinned plugins of the same name
- Pass `--pip-package-lists`, `--pip-package-overrides`, `--custom-settings` as directories

Use `lehrer build platform` (or `dagger call platform build-platform`) for a
complete end-to-end build. The individual `platform` functions are the
pipeline's stages: `apt-base` takes a `--python-version` and *creates* the
initial container, while the later stages (`get-code`, `install-deps`,
`locales`, `themes`, `collected`, ...) each take a container and return the next
one. `build-platform` is where they are wired together in
`src/lehrer/core/platform.py`.

### GitHub Actions Example

This repo's own CI drives the CLI (`uv run lehrer build ...`) — see
`.github/workflows/`. To publish an image from a workflow you can also call the
Dagger module directly:

```yaml
name: Build OpenEdx Image
on:
  push:
    branches: [main]

jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4

      - name: Build and publish
        uses: dagger/dagger-for-github@v5
        with:
          version: "latest"
          verb: call
          args: |
            platform build-platform
            --build-manifest ./deployments/mit-ol/build_manifest.yaml
            --release-name master
            --deployment-name mitxonline
            --custom-settings ./deployments/mit-ol/settings
            publish-platform
            --registry ghcr.io
            --repository mitodl/openedx-mitxonline
            --tag ${{ github.sha }}
            --username ${{ github.actor }}
            --password env:GITHUB_TOKEN
        env:
          GITHUB_TOKEN: ${{ secrets.GITHUB_TOKEN }}
```

## Development

### Running Locally

```bash
# Install the CLI + dependencies
uv sync

# List available functions
uv run lehrer build functions          # or: dagger functions

# Get help on a command or the underlying function
uv run lehrer build platform --help
dagger call platform build-platform --help

# Evaluate a single build stage
dagger call platform apt-base stdout
```

### Tests and checks

`tests/` covers the parts of `src/lehrer/` that run without a Dagger engine —
argument and manifest resolution, config parsing, JUnit report generation, the
CLI wrappers:

```bash
uv run ruff check .
uv run ruff format --check .
uv run mypy --config-file=pyproject.toml src/lehrer tests
uv run pytest tests/ -v
```

`ci.yml` runs exactly those four on every push and pull request, then three
named prek hooks while the existing `fast-checks` gate remains in place:

```bash
uv run prek run build-config-schema --all-files
uv run prek run build-manifest-schema --all-files
uv run prek run lehrer-core-boundary --all-files
```

The `prek` check in `autofix.yml` runs every hook from `.pre-commit-config.yaml`
on pull requests and pushes to `main`. On pull requests, autofix.ci commits
fixable changes after the hooks converge. Run the same checks locally:

```bash
uv sync
uv run prek install -f      # replace an existing pre-commit git hook
uv run prek run --all-files
```

The three named hooks in `fast-checks` will be removed after `prek` becomes
a required check. The other workflows cover what needs a Dagger engine or a
schedule: `settings-verify.yml` boots each cell's committed aqueduct settings, `plugin-compat.yml` installs and
imports each cell's pinned requirements, `canary.yml` runs full platform builds
on a schedule, and `actions-static-analysis.yml` lints the workflows themselves
with zizmor.

### Adding New Functions

`src/lehrer/main.py` is only the Dagger entry point — a thin `Lehrer` root type
whose methods return the per-service objects. The pipelines themselves live in
`src/lehrer/core/`, one module per service.

1. Add the `@function` method to the service object it belongs to —
   `core/platform.py`, `core/mfe.py`, `core/codejail.py` or `core/notes.py`.
   Only a *new service* needs a new accessor on `Lehrer` in `main.py`
2. Follow the naming convention (snake_case becomes kebab-case in the CLI)
3. Add docstrings with Args and Returns sections
4. If it is a routine operation, add a wrapper to `src/lehrer/cli/build.py` so
   it gets a `lehrer build` shortcut
5. Add tests under `tests/core/` (or `tests/cli/`) for any logic that can be
   exercised without a Dagger engine — argument resolution, config parsing,
   report generation
6. Update this README and `docs/creating-a-deployment.md` with the parameters

## License

BSD-3-Clause
