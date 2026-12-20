import type { FC } from "react";
import { useParams } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import {
	auxiliarySidebarSlotId,
	courseBreadcrumbsSlotOperation,
	courseOutlineMobileSidebarTriggerSlotId,
	courseOutlineSidebarSlotId,
	courseOutlineSidebarTriggerSlotId,
	learningApp,
	progressTabCertificateStatusMainBodySlotId,
	progressTabCertificateStatusSidePanelSlotId,
	sequenceNavigationSlotOperation,
} from "@openedx/frontend-app-learning";
import { LayoutOperationTypes, WidgetOperationTypes } from "@openedx/frontend-base";
import type { App, SlotOperation } from "@openedx/frontend-base";

import { CourseInfoLockup } from "@shared/header";
import { withRootPath } from "@shared/utils/apps";

import AuxiliarySidebarLayout from "./AuxiliarySidebarLayout";

// A slot's own children are its widget under this id (frontend-base's
// useSlotOperations), so removing it hides what the slot renders by default.
const DEFAULT_CONTENT = "defaultContent";

const HEADER_PRIMARY_LINKS_SLOT = "org.openedx.frontend.slot.header.primaryLinks.v1";
const HEADER_AUTHENTICATED_MENU_SLOT = "org.openedx.frontend.slot.header.authenticatedMenu.v1";

// Header widgets Learning registers (widgets/LearningHeader/app.ts) that its
// package index does not export.
const LEARNING_COURSE_INFO_WIDGET = "org.openedx.frontend.widget.learning.courseInfo.v1";
const LEARNING_DASHBOARD_LINK_WIDGET =
	"org.openedx.frontend.widget.learning.headerLinkDashboard.v1";

const hideDefault = (slotId: string): SlotOperation => ({
	slotId,
	relatedId: DEFAULT_CONTENT,
	op: WidgetOperationTypes.REMOVE,
});

/**
 * Learning's course lockup with the number hidden on UAI courses. Reads the
 * course-home metadata Learning's tab pages fetch, under Learning's own key
 * (course-home/data/apiHooks.ts), as its CourseInfo widget does.
 */
const LearningCourseInfo: FC = () => {
	const { courseId = "" } = useParams();
	const { data } = useQuery<{ org: string; number: string; title: string }>({
		queryKey: ["org.openedx.frontend.app.learning", "courseHome", "metadata", courseId],
		enabled: false,
	});
	if (!data) return null;
	return <CourseInfoLockup org={data.org} courseNumber={data.number} title={data.title} />;
};

/**
 * Learning at /learn, the URL the LMS sends learners to, with the
 * customizations legacy/learning-mfe-config.env.jsx made to the legacy MFE.
 */
export function createMITxOnlineLearningApp(): App {
	const app = withRootPath(learningApp, "learn");
	return {
		...app,
		slots: [
			...(app.slots ?? []),
			// Breadcrumbs and the unit tab strip over the unit, which Learning ships
			// as widgets but leaves out, in place of the course outline sidebar.
			courseBreadcrumbsSlotOperation,
			sequenceNavigationSlotOperation,
			hideDefault(courseOutlineSidebarSlotId),
			hideDefault(courseOutlineSidebarTriggerSlotId),
			hideDefault(courseOutlineMobileSidebarTriggerSlotId),
			// MITx Online issues its own certificates, so the progress page shows
			// no edX certificate status (mitxonline-issues#1474). Which slot renders
			// it depends on the viewport width, so both are emptied.
			hideDefault(progressTabCertificateStatusMainBodySlotId),
			hideDefault(progressTabCertificateStatusSidePanelSlotId),
			// AskTIM and the feedback drawer share the auxiliary sidebar's column.
			{
				slotId: auxiliarySidebarSlotId,
				op: LayoutOperationTypes.REPLACE,
				component: AuxiliarySidebarLayout,
			},
			{
				slotId: HEADER_PRIMARY_LINKS_SLOT,
				id: "mitol.learning.mitxonline.courseInfo",
				relatedId: LEARNING_COURSE_INFO_WIDGET,
				op: WidgetOperationTypes.REPLACE,
				component: LearningCourseInfo,
			},
			// The MITx Online header has its own Dashboard menu item.
			{
				slotId: HEADER_AUTHENTICATED_MENU_SLOT,
				relatedId: LEARNING_DASHBOARD_LINK_WIDGET,
				op: WidgetOperationTypes.REMOVE,
			},
		],
	};
}
