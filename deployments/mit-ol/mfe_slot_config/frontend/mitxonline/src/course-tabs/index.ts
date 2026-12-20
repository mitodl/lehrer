import { WidgetOperationTypes } from "@openedx/frontend-base";
import type { App } from "@openedx/frontend-base";

import ResponsiveCourseTabs from "./ResponsiveCourseTabs";

const COURSE_NAVIGATION_BAR_SLOT = "org.openedx.frontend.slot.header.courseNavigationBar.v1";
const COURSE_NAVIGATION_BAR_EXTRA_SLOT =
	"org.openedx.frontend.slot.header.courseNavigationBar.extraContent.v1";

/**
 * The course bar over every course page (Learning, Discussions, Communications):
 * the shell's tab strip replaced with one that overflows into a "More..." menu,
 * and without Learning's courseware search, which legacy hid in mitxonline-styles.
 */
export const mitxonlineCourseTabsApp: App = {
	appId: "mitol.courseTabs.mitxonline",
	slots: [
		{
			slotId: COURSE_NAVIGATION_BAR_SLOT,
			id: "mitol.courseTabs.mitxonline.responsiveTabs",
			relatedId: "org.openedx.frontend.widget.header.courseNavigationBar.v1",
			op: WidgetOperationTypes.REPLACE,
			component: ResponsiveCourseTabs,
		},
		{
			slotId: COURSE_NAVIGATION_BAR_EXTRA_SLOT,
			relatedId: "org.openedx.frontend.widget.learning.coursewareSearch.v1",
			op: WidgetOperationTypes.REMOVE,
		},
	],
};
