declare const __webpack_public_path__: string;

/**
 * URL of one of @mitodl/smoot-design's prebuilt bundles (dist/bundles), which a
 * Site Project's webpack.config.*.js copies to `static/smoot-design/` in its
 * output. They are loaded at runtime with a webpackIgnore import rather than
 * bundled, because each carries its own React and MUI, and smoot-design's
 * exports map does not expose them as modules.
 */
export const smootBundleUrl = (fileName: string): string =>
	`${__webpack_public_path__}static/smoot-design/${fileName}`;
