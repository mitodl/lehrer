# MIT OL OEP-65 Site Project

> **Status:** Scaffold — `npm install` not yet run; module libraries not yet migrated.
> See `AUDIT.md` for API findings and `plans/03-frontend-base-oep65.md` for the full
> implementation guide.

This directory is MIT OL's **OEP-65 Site Project** built on
[@openedx/frontend-base](https://github.com/openedx/frontend-base).

In the OEP-65 model, a single Site Project replaces the per-MFE builds that
`dagger call mfe build-legacy` currently produces. The Shell (provided by
`@openedx/frontend-base`) bundles the header, footer, and all imported module
libraries into one deployable `dist/` artifact.

## Building with lehrer

```sh
# Production build
dagger call mfe build-site \
  --site-project ./deployments/mit-ol/mfe_slot_config/frontend/mitxonline \
  --shared-src   ./deployments/mit-ol/mfe_slot_config/frontend/shared \
  export --path ./dist/mitxonline

# Dev server
dagger call mfe watch-site \
  --site-project ./deployments/mit-ol/mfe_slot_config/frontend/mitxonline \
  --shared-src   ./deployments/mit-ol/mfe_slot_config/frontend/shared \
  --public-path  /apps/mitxonline-site/ \
  up --ports 8102:8080
```

8102 is this site's entry in `../dev-ports.yaml`. `lehrer dev start
--deployment-name mitxonline --mfe-hot-reload` runs it for you and routes
`/apps/` on the LMS (http://localhost:8000/apps/...) to it; run the
command above only to drive the site outside Tilt, where it is reachable at
http://localhost:8102/apps/....

## Local development (outside Dagger)

```sh
npm install
npm run dev      # openedx dev — reads site.config.dev.tsx
npm run build    # openedx build — reads site.config.build.tsx
```

## Directory layout

```
frontend/
├── AUDIT.md                  ← @openedx/frontend-base API audit (2026-06-05)
├── package.json
├── tsconfig.json
├── site.config.build.tsx     ← production site config (PRODUCTION environment)
├── site.config.dev.tsx       ← development site config (DEVELOPMENT environment)
├── src/
│   └── Footer.tsx            ← MIT OL custom footer (scaffold — needs porting)
└── .gitignore
```

## Legacy slot config migration mapping

| Legacy file | OEP-65 equivalent | Status |
|---|---|---|
| `../legacy/Footer.jsx` | `src/Footer.tsx` | Moved to shared: `shared/src/footer/index.tsx` |
| `../legacy/Footer.jsx` (`ContactUsLauncherScript`) | `src/support-launcher/` | Complete — chat endpoint from `commonAppConfig.mitolSupport.apiUrl` at runtime; nothing renders without it |
| `../legacy/learning-mfe-config.env.jsx` | `src/learning/index.tsx` (`createMITxOnlineLearningApp`) | Complete — breadcrumbs and unit tab strip, outline sidebar and triggers removed, certificate status hidden, unit title arrows hidden in `mitxonline.scss` |
| `../legacy/mitxonline/common-mfe-config.env.jsx` | environment-specific config in `site.config.build.tsx` | Complete — Header apps, custom user menu overrides (Dashboard item narrow-viewport only, as in legacy), UAI title-only course info, and dashboard routing verified |
| `../legacy/mitx/common-mfe-config.env.jsx` | separate Site Project or runtime config | Complete — custom Header application injected |
| `../legacy/mitx-staging/common-mfe-config.env.jsx` | separate Site Project or runtime config | Complete — maps to mitx Site Project config |
| `../legacy/AIDrawerManagerSidebar.jsx` | `src/AIDrawerManagerSidebar.tsx` | Complete — `shared/src/ai-drawer/AIDrawerManagerSidebar.tsx` fully typed and migrated |
| `../legacy/SidebarAIDrawerCoordinator.jsx` | `src/learning/AuxiliarySidebarLayout.tsx` | Complete — layout of Learning's auxiliary sidebar slot |
| `../legacy/FeedbackDrawerSlot.jsx`, `feedbackBundle.js`, `useFeedbackEnrichment.js` | `src/learning/FeedbackDrawer.tsx` | Complete — settings from `commonAppConfig.mitolFeedback` at runtime |
| `../legacy/ResponsiveCourseTabs.jsx` | `src/course-tabs/` | Complete — replaces the shell's course bar tab strip |
| `../legacy/mitxonline-styles.scss` | CSS override via frontend-base theme API (verify) | Complete — loaded dynamically using `createStyleOverrideApp` from `shared/src/styles/` |
| `../legacy/mitx-styles.scss` | CSS override via frontend-base theme API (verify) | Complete — loaded dynamically using `createStyleOverrideApp` from `shared/src/styles/` |

> The files in `../legacy/` remain in use by `dagger call mfe build-legacy` and
> must not be deleted until `build_legacy` is decommissioned.

## Open questions (from plans/03-frontend-base-oep65.md)

- **One Site Project per deployment vs one with env branches** — mitxonline, mitx, and
  mitx-staging currently have distinct slot configs. Decide before completing Task 6.
- **Module build strategy** — `openedx build:module` does not exist yet (see `AUDIT.md`).
  All module libraries are imported at build time for now.
- **`build_legacy` decommission timeline** — set once frontend-base reaches stable and
  OL's MFEs are migrated.

## References

- `AUDIT.md` — verified CLI commands, config schema, and blocking findings
- `plans/03-frontend-base-oep65.md` — implementation guide
- [OEP-65](https://docs.openedx.org/projects/openedx-proposals/en/latest/architectural-decisions/oep-0065-arch-frontend-composability.html)
- [frontend-base repository](https://github.com/openedx/frontend-base)
