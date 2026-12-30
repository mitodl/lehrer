import { useEffect, useRef, useState, type FC } from "react";
import { useLocation } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import { getSiteConfig, useAuthenticatedUser, useSiteConfig } from "@openedx/frontend-base";

import { safeDecodeURIComponent } from "@shared/utils/courseContext";
import { smootBundleUrl } from "@shared/utils/smootBundles";

/**
 * Where the launcher's chat posts (learn-ai's support agent). Set by
 * ol-infrastructure in FRONTEND_SITE_CONFIG's commonAppConfig; the legacy build
 * read the same value from CONTACT_US_SUPPORT_API_URL.
 */
export interface MITOLSupportConfig {
	apiUrl: string;
}

const FLAG_STALE_MS = 60_000;

// Anchored so ccx-block-v1:, which contains block-v1:, is not read as its parent course.
const COURSE_TRIPLE_REGEX = /(?:^|\/)(?:course-v1|block-v1):([^/+]+\+[^/+]+\+[^/+?#]+)/;

const courseKeyFromPath = (pathname: string): string => {
	const match = safeDecodeURIComponent(pathname).match(COURSE_TRIPLE_REGEX);
	return match ? `course-v1:${match[1]}` : "";
};

/** The ol_openedx_chat.contact_us_enabled waffle flag, which can be overridden per course. */
const fetchEnabled = async (courseKey: string): Promise<boolean> => {
	const response = await fetch(
		`${getSiteConfig().lmsBaseUrl}/ol-openedx-chat/api/contact-us-enabled/${courseKey}`,
		// The LMS sends requests without a session to SSO login, which fails CORS.
		{ credentials: "include" },
	);
	if (!response.ok) {
		throw new Error(`contact-us-enabled answered ${response.status}`);
	}
	return (await response.json()).enabled === true;
};

type LauncherInit = (options: {
	settings: { chat: { apiUrl: string; requestBody: Record<string, string> } };
}) => { unmount: () => void };

/**
 * The AskTIM Support launcher from smoot-design. Port of ContactUsLauncherScript
 * in legacy/Footer.jsx. The shell mounts the footer once, outside the routed
 * content, so an open chat survives moving between pages and apps on this site.
 */
const SupportLauncher: FC = () => {
	const { commonAppConfig } = useSiteConfig();
	const apiUrl = (
		(commonAppConfig as Record<string, unknown> | undefined)?.mitolSupport as
			| MITOLSupportConfig
			| undefined
	)?.apiUrl;
	const user = useAuthenticatedUser();
	// Read when the launcher mounts: remounting it for a changed user detail would
	// lose an open chat.
	const userRef = useRef(user);
	userRef.current = user;

	const courseKey = courseKeyFromPath(useLocation().pathname);
	const { data: flag } = useQuery({
		queryKey: ["mitol.supportLauncher", "enabled", courseKey],
		queryFn: () => fetchEnabled(courseKey),
		enabled: Boolean(apiUrl && courseKey),
		retry: false,
		staleTime: FLAG_STALE_MS,
		refetchOnWindowFocus: true,
	});

	// The last answer the LMS gave. Only an explicit one changes it, so an open chat
	// survives the next course's answer loading or failing, and pages with no course.
	const [enabled, setEnabled] = useState(false);
	useEffect(() => {
		if (flag !== undefined) setEnabled(flag);
	}, [flag]);

	useEffect(() => {
		if (!apiUrl || !enabled) return undefined;
		let isMounted = true;
		let instance: { unmount: () => void } | null = null;
		import(
			// The bundle carries its own React: load it as is, never bundle it.
			/* webpackIgnore: true */
			smootBundleUrl("contactUsLauncher.es.js")
		)
			.then(({ init }: { init: LauncherInit }) => {
				if (!isMounted) return;
				// learn-ai has no session on this cross-origin POST, so these are the
				// ticket's only requester fields.
				const { email, name, username } = (userRef.current ?? {}) as {
					email?: string;
					name?: string;
					username?: string;
				};
				const requestBody = {
					...(email ? { user_email: email } : {}),
					...(name ? { user_name: name } : {}),
					...(username ? { user_username: username } : {}),
				};
				instance = init({ settings: { chat: { apiUrl, requestBody } } });
			})
			.catch((error: unknown) => {
				// eslint-disable-next-line no-console
				console.warn("SupportLauncher: failed to load the launcher bundle", error);
			});
		return () => {
			isMounted = false;
			instance?.unmount();
		};
	}, [apiUrl, enabled]);

	return null;
};

export default SupportLauncher;
