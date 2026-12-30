import {
	footerApp,
	headerApp,
	shellApp,
	EnvironmentTypes,
	type SiteConfig,
} from "@openedx/frontend-base";

import { createMITOLFooterApp } from "@shared/footer";
import { createMITxOnlineHeaderApp } from "@shared/header";

import { adminConsoleApp } from "@openedx/frontend-app-admin-console";
import { communicationsApp } from "@openedx/frontend-app-communications";
import { discussionsApp } from "@openedx/frontend-app-discussions";
import { gradebookApp } from "@openedx/frontend-app-gradebook";

import { withRootPath } from "@shared/utils/apps";

import { mitxonlineCourseTabsApp } from "./src/course-tabs";
import { createMITxOnlineInstructorDashboardApp } from "./src/instructor-dashboard";
import { createMITxOnlineLearningApp } from "./src/learning";
import { mitxonlineSupportLauncherApp } from "./src/support-launcher";

import "@openedx/frontend-base/shell/style";
import "@shared/styles/mitxonline.scss";

// Production defaults — most fields are overridden at runtime by /api/frontend_site_config/v1/,
// which reads from the FRONTEND_SITE_CONFIG Django setting in the LMS configmap.
const siteConfig: SiteConfig = {
	siteId: "mitol",
	siteName: "MIT Learn",
	basename: "/",
	// The origin this Site Project is served from, which is the LMS host: Fastly
	// serves it under /apps there ('Handle Site Project routing' in
	// ol-infrastructure applications/edxapp/__main__.py) rather than giving it a
	// host of its own, and wrapWithAppsPath nests the routes to match, which is why
	// basename stays "/". A default like the origins below it, replaced per
	// environment by FRONTEND_SITE_CONFIG. It previously named apps.*.mit.edu, a
	// placeholder from the original OEP-65 scaffold (5d68e40) that has never
	// resolved.
	baseUrl: "https://courses.learn.mit.edu",
	lmsBaseUrl: "https://courses.learn.mit.edu",
	loginUrl: "https://courses.learn.mit.edu/login",
	logoutUrl: "https://courses.learn.mit.edu/logout",
	environment: EnvironmentTypes.PRODUCTION,
	runtimeConfigJsonUrl: "/api/frontend_site_config/v1/",
	// Override the proctoring info panel link to the MITx Online ZD article.
	// Note: the type says string[] but the runtime treats this as Record<string,string> — type bug in alpha.
	externalLinkUrlOverrides: {
		"https://support.edx.org/hc/en-us/sections/115004169247-Taking-Timed-and-Proctored-Exams":
			"https://mitxonline.zendesk.com/hc/en-us/articles/4418223178651-What-is-the-Proctortrack-Onboarding-Exam",
	} as unknown as string[],
	apps: [
		shellApp,
		headerApp,
		footerApp,
		createMITOLFooterApp(),
		createMITxOnlineHeaderApp(),
		createMITxOnlineInstructorDashboardApp(),
		// Not nested under /apps like the instructor dashboard: both register
		// absolute route paths (/admin-console/authz/*, /gradebook/:courseId) and
		// admin-console builds its links from that absolute base. Fastly serves this
		// Site Project at those paths, which are also the URLs the LMS already links
		// to (ADMIN_CONSOLE_MICROFRONTEND_URL, WRITABLE_GRADEBOOK_URL).
		adminConsoleApp,
		gradebookApp,
		// At the root as well, at the paths the LMS links to and the legacy MFEs
		// were served from: Learning at /learn and Discussions at /discuss rather
		// than the /learning and /discussions they ship with (both link to their
		// own pages by route role, so the mount path is free), and Communications
		// at /communications/courses/:courseId/bulk_email, which is unchanged.
		createMITxOnlineLearningApp(),
		withRootPath(discussionsApp, "discuss"),
		communicationsApp,
		mitxonlineCourseTabsApp,
		mitxonlineSupportLauncherApp,
	],
};

export default siteConfig;
