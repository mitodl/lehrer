import { useEffect, useRef, type FC } from "react";
import { useSiteConfig } from "@openedx/frontend-base";
import { useQueryClient, type QueryClient } from "@tanstack/react-query";

import { smootBundleUrl } from "@shared/utils/smootBundles";

/**
 * Where the drawer posts feedback (mit-learn's content_feedback endpoint), the
 * mit-learn CSRF cookie it echoes, and the @ensure_csrf_cookie endpoint it
 * primes that cookie from. Set by ol-infrastructure in FRONTEND_SITE_CONFIG's
 * commonAppConfig; the legacy build read the same values from FEEDBACK_* env.
 */
export interface MITOLFeedbackConfig {
	submitUrl: string;
	csrfCookieName: string;
	csrfPrimeUrl: string;
}

/** The feedback drawer's settings, or undefined when the site does not set them. */
export const useFeedbackConfig = (): MITOLFeedbackConfig | undefined => {
	const { commonAppConfig } = useSiteConfig();
	return (commonAppConfig as Record<string, unknown> | undefined)?.mitolFeedback as
		| MITOLFeedbackConfig
		| undefined;
};

type FeedbackInit = (
	config: Record<string, unknown>,
	options: { container: HTMLElement },
) => { unmount: () => void };

let loadPromise: Promise<{ init: FeedbackInit }> | null = null;

const loadBundle = () => {
	if (loadPromise) return loadPromise;
	loadPromise = import(
		// The bundle carries its own React: load it as is, never bundle it.
		/* webpackIgnore: true */
		smootBundleUrl("feedbackDrawerManager.es.js")
	)
		.then((module: { init?: FeedbackInit }) => {
			if (!module?.init) {
				throw new Error("feedbackDrawerManager bundle has no init()");
			}
			return module as { init: FeedbackInit };
		})
		.catch((error: unknown) => {
			loadPromise = null;
			throw error;
		});
	return loadPromise;
};

// Learning's own query keys (its course-home/data and courseware/data apiHooks),
// read from the cache the courseware page has already filled: Learning does not
// export its hooks. Check those files on a frontend-app-learning bump.
const LEARNING_APP_ID = "org.openedx.frontend.app.learning";

const readEnrichment = (
	queryClient: QueryClient,
	{ courseId, sequenceId, unitId }: { courseId: string; sequenceId: string; unitId: string },
) => {
	const course = queryClient.getQueryData<{ title?: string }>([
		LEARNING_APP_ID,
		"courseHome",
		"metadata",
		courseId,
	]);
	const unit = queryClient
		.getQueriesData<{ units?: Array<{ id: string; title: string }> }>({
			queryKey: [LEARNING_APP_ID, "courseware", "sequence", sequenceId],
		})
		.flatMap(([, data]) => data?.units ?? [])
		.find(({ id }) => id === unitId);
	return {
		courseName: course?.title ?? "",
		unitTitle: unit?.title ?? "",
		url: window.location.href,
	};
};

/**
 * The per-block feedback drawer from smoot-design, mounted in the auxiliary
 * sidebar beside AskTIM. Port of legacy/FeedbackDrawerSlot.jsx.
 */
const FeedbackDrawer: FC<{
	config: MITOLFeedbackConfig;
	courseId: string;
	sequenceId: string;
	unitId: string;
	messageOrigin: string;
	onClose: () => void;
}> = ({ config: feedbackConfig, courseId, sequenceId, unitId, messageOrigin, onClose }) => {
	const queryClient = useQueryClient();
	const containerRef = useRef<HTMLDivElement | null>(null);

	// The bundle initialises once per mount, so it reads these through refs to
	// see the current unit and close handler.
	const idsRef = useRef({ courseId, sequenceId, unitId });
	idsRef.current = { courseId, sequenceId, unitId };
	const onCloseRef = useRef(onClose);
	onCloseRef.current = onClose;

	useEffect(() => {
		if (!containerRef.current) return undefined;
		let isMounted = true;
		let instance: { unmount: () => void } | null = null;
		loadBundle()
			.then(({ init }) => {
				if (!isMounted || !containerRef.current) return;
				instance = init(
					{
						messageOrigin,
						submitUrl: feedbackConfig.submitUrl,
						csrfCookieName: feedbackConfig.csrfCookieName,
						csrfHeaderName: "X-CSRFToken",
						csrfPrimeUrl: feedbackConfig.csrfPrimeUrl,
						getEnrichment: () => readEnrichment(queryClient, idsRef.current),
						variant: "slot",
						onClose: () => onCloseRef.current(),
					},
					{ container: containerRef.current },
				);
			})
			.catch((error: unknown) => {
				// eslint-disable-next-line no-console
				console.warn("FeedbackDrawer: failed to load the feedback bundle", error);
			});
		return () => {
			isMounted = false;
			instance?.unmount();
		};
	}, [feedbackConfig, messageOrigin, queryClient]);

	return <div ref={containerRef} className="feedback-drawer-slot-wrapper" />;
};

export default FeedbackDrawer;
