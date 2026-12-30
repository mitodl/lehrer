import { WidgetOperationTypes } from "@openedx/frontend-base";
import type { App } from "@openedx/frontend-base";

import SupportLauncher from "./SupportLauncher";

/** The AskTIM Support launcher on every page of the site that shows the footer. */
export const mitxonlineSupportLauncherApp: App = {
	appId: "mitol.supportLauncher.mitxonline",
	slots: [
		{
			slotId: "org.openedx.frontend.slot.footer.desktop.v1",
			id: "mitol.supportLauncher.mitxonline.launcher",
			op: WidgetOperationTypes.APPEND,
			component: SupportLauncher,
		},
	],
};
