const { getBaseConfig } = require("@openedx/frontend-base/tools");

const SmootBundlesPlugin = require("./smoot-bundles-plugin");

// getBaseConfig returns the compiled module, whose default export is the config.
// (createConfig merges into that module object instead, so webpack-cli, which
// reads its default, never sees the plugin.)
const base = getBaseConfig("webpack-build").default;

module.exports = { ...base, plugins: [...base.plugins, new SmootBundlesPlugin()] };
