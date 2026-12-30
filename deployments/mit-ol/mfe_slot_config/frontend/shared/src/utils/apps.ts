import type { App } from "@openedx/frontend-base";

/**
 * Nest an app's routes under `/apps` so React Router matches `/apps/*` without
 * double-prefixing the site basename. Apps with no routes are returned unchanged.
 */
export const wrapWithAppsPath = (app: App): App =>
	app.routes
		? { ...app, routes: [{ path: "apps", children: app.routes }] }
		: app;

/**
 * Mount an app that registers a single top-level route at `path` instead of the
 * path it ships with, e.g. Learning's `learning` at `learn`, the URL the LMS and
 * every bookmark already use. Only for apps that link to their own pages by
 * route role rather than by a hard-coded path.
 */
export const withRootPath = (app: App, path: string): App => {
	if (app.routes?.length !== 1) {
		throw new Error(
			`${app.appId} registers ${app.routes?.length ?? 0} top-level routes; withRootPath needs exactly one`,
		);
	}
	return { ...app, routes: [{ ...app.routes[0], path }] };
};
