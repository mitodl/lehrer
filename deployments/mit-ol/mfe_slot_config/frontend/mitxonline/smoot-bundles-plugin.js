const fs = require("node:fs");
const path = require("node:path");

const PLUGIN_NAME = "SmootBundlesPlugin";
const OUTPUT_DIR = "static/smoot-design";

// smoot-design's exports map does not expose dist/bundles, so find the package
// root from its main entry instead of resolving the files themselves.
// TODO: once smoot-design exports "./bundles/*", take the directory of
// require.resolve("@mitodl/smoot-design/bundles/aiDrawerManager.es.js").
// (A pattern export maps files only, so the directory itself won't resolve.)
const smootBundlesDir = () => {
	let dir = path.dirname(require.resolve("@mitodl/smoot-design"));
	while (!fs.existsSync(path.join(dir, "package.json"))) {
		dir = path.dirname(dir);
	}
	return path.join(dir, "dist", "bundles");
};

/**
 * Copies @mitodl/smoot-design's prebuilt bundles (AskTIM's aiDrawerManager, the
 * feedback drawer, the contact-us launcher) into the output's static/smoot-design/,
 * where @shared/utils/smootBundles finds them. Each bundle carries its own React
 * and is loaded at runtime rather than bundled. The legacy learning build copied
 * the same files (extra_npm_bundles in legacy/build_config.yaml).
 */
class SmootBundlesPlugin {
	apply(compiler) {
		const { Compilation, sources } = compiler.webpack;
		compiler.hooks.thisCompilation.tap(PLUGIN_NAME, (compilation) => {
			compilation.hooks.processAssets.tap(
				{ name: PLUGIN_NAME, stage: Compilation.PROCESS_ASSETS_STAGE_ADDITIONAL },
				() => {
					const dir = smootBundlesDir();
					for (const file of fs.readdirSync(dir).filter((name) => name.endsWith(".js"))) {
						compilation.emitAsset(
							`${OUTPUT_DIR}/${file}`,
							new sources.RawSource(fs.readFileSync(path.join(dir, file))),
							// Already minified, and Terser would otherwise rework 9 MB of it.
							{ minimized: true },
						);
					}
				},
			);
		});
	}
}

module.exports = SmootBundlesPlugin;
