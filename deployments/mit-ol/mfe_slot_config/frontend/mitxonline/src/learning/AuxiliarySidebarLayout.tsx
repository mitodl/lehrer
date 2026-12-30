import { useEffect, useMemo, useRef, useState, type FC, type RefObject } from "react";
import { useSiteConfig, useSlotContext, useWidgets } from "@openedx/frontend-base";
import { useSidebar } from "@openedx/frontend-app-learning";

import AIDrawerManagerSidebar from "@shared/ai-drawer/AIDrawerManagerSidebar";

import FeedbackDrawer, { useFeedbackConfig } from "./FeedbackDrawer";

const AI_DRAWER_OPEN_MESSAGES = [
	"smoot-design::ai-drawer-open",
	"smoot-design::tutor-drawer-open",
];
const AI_DRAWER_CLOSE_MESSAGE = "smoot-design::ai-drawer-close";
const FEEDBACK_OPEN_MESSAGE = "ol-feedback::drawer-open";

const STICKY_INSET_PX = 16;

// Keeps `--ai-drawer-height` at the visible height of the drawer's column while
// `active` (shown and not full screen), on desktop widths only.
const useStickyDrawerHeight = (
	wrapperRef: RefObject<HTMLDivElement | null>,
	active: boolean,
) => {
	useEffect(() => {
		const wrapper = wrapperRef.current;
		if (!wrapper) return undefined;
		if (!active) {
			wrapper.style.removeProperty("--ai-drawer-height");
			return undefined;
		}
		const desktop = window.matchMedia("(min-width: 1025px)");
		let frame: number | null = null;
		let observer: ResizeObserver | null = null;

		const recalc = () => {
			frame = null;
			const parent = wrapper.parentElement;
			if (!desktop.matches || !parent) {
				wrapper.style.removeProperty("--ai-drawer-height");
				return;
			}
			const rect = parent.getBoundingClientRect();
			const top = Math.max(rect.top, STICKY_INSET_PX);
			const bottom = Math.min(window.innerHeight - STICKY_INSET_PX, rect.bottom);
			wrapper.style.setProperty("--ai-drawer-height", `${Math.max(0, bottom - top)}px`);
		};
		const schedule = () => {
			if (frame == null) frame = window.requestAnimationFrame(recalc);
		};
		const stop = () => {
			window.removeEventListener("scroll", schedule);
			window.removeEventListener("resize", schedule);
			observer?.disconnect();
			observer = null;
			if (frame != null) window.cancelAnimationFrame(frame);
			frame = null;
			wrapper.style.removeProperty("--ai-drawer-height");
		};
		const start = () => {
			if (!desktop.matches) {
				stop();
				return;
			}
			window.addEventListener("scroll", schedule, { passive: true });
			window.addEventListener("resize", schedule);
			if (!observer && wrapper.parentElement) {
				observer = new ResizeObserver(schedule);
				observer.observe(wrapper.parentElement);
			}
			schedule();
		};

		desktop.addEventListener("change", start);
		start();
		return () => {
			desktop.removeEventListener("change", start);
			stop();
		};
	}, [wrapperRef, active]);
};

/**
 * Layout for Learning's auxiliary sidebar slot. Learning's own layout renders
 * the panel of the open sidebar widget (e.g. Discussions); this renders that
 * panel, or AskTIM, or the feedback drawer, which share the column and close
 * each other. AskTIM and the feedback drawer open on a postMessage from the
 * unit's LMS iframe. Port of legacy/SidebarAIDrawerCoordinator.jsx, which
 * wrapped Learning's right sidebar the same way.
 */
const AuxiliarySidebarLayout: FC = () => {
	const widgets = useWidgets();
	// AuxiliarySidebarSlot passes the sequence through to its layout.
	const sequenceId = useSlotContext().sequenceId as string;
	const { currentSidebar, toggleSidebar, shouldDisplayFullScreen, courseId, unitId } =
		useSidebar();
	const { lmsBaseUrl } = useSiteConfig();
	const messageOrigin = useMemo(() => new URL(lmsBaseUrl).origin, [lmsBaseUrl]);
	const feedbackConfig = useFeedbackConfig();

	const [showAIDrawer, setShowAIDrawer] = useState(false);
	const [showFeedback, setShowFeedback] = useState(false);
	const aiWrapperRef = useRef<HTMLDivElement | null>(null);
	const feedbackWrapperRef = useRef<HTMLDivElement | null>(null);

	useEffect(() => {
		const onMessage = (event: MessageEvent) => {
			if (event.origin !== messageOrigin) return;
			const type = (event.data as { type?: string } | null)?.type;
			if (type && AI_DRAWER_OPEN_MESSAGES.includes(type)) {
				setShowAIDrawer(true);
				setShowFeedback(false);
			} else if (type === FEEDBACK_OPEN_MESSAGE && feedbackConfig) {
				setShowFeedback(true);
				setShowAIDrawer(false);
			} else {
				return;
			}
			if (currentSidebar !== null) toggleSidebar(null);
		};
		window.addEventListener("message", onMessage);
		return () => window.removeEventListener("message", onMessage);
	}, [messageOrigin, feedbackConfig, currentSidebar, toggleSidebar]);

	// Opening a sidebar panel closes both drawers.
	useEffect(() => {
		if (currentSidebar !== null) {
			setShowAIDrawer(false);
			setShowFeedback(false);
		}
	}, [currentSidebar]);

	// Moving to another unit closes both drawers. AskTIM's bundle also listens
	// for the close message, which the LMS iframe would otherwise send.
	const showAIDrawerRef = useRef(showAIDrawer);
	showAIDrawerRef.current = showAIDrawer;
	const previousUnitIdRef = useRef(unitId);
	useEffect(() => {
		// Passing through no unit (a sequence URL redirecting to its first unit)
		// is not a unit change, so compare against the last real unit.
		if (!unitId) return;
		if (previousUnitIdRef.current && previousUnitIdRef.current !== unitId) {
			if (showAIDrawerRef.current) {
				window.postMessage({ type: AI_DRAWER_CLOSE_MESSAGE }, messageOrigin);
			}
			setShowAIDrawer(false);
			setShowFeedback(false);
		}
		previousUnitIdRef.current = unitId;
	}, [unitId, messageOrigin]);

	useStickyDrawerHeight(aiWrapperRef, showAIDrawer && !shouldDisplayFullScreen);
	useStickyDrawerHeight(feedbackWrapperRef, showFeedback && !shouldDisplayFullScreen);

	const wrapperClass = (shown: boolean) =>
		[
			"ai-drawer-wrapper ml-0 ml-xl-4 align-top",
			shouldDisplayFullScreen ? "ai-drawer-wrapper-fullscreen" : "",
			shown ? "" : "d-none",
		].join(" ");

	return (
		<>
			{currentSidebar && widgets.byId(currentSidebar)}
			<div ref={aiWrapperRef} className={wrapperClass(showAIDrawer)} aria-hidden={!showAIDrawer}>
				<AIDrawerManagerSidebar />
			</div>
			{feedbackConfig && (
				<div
					ref={feedbackWrapperRef}
					className={wrapperClass(showFeedback)}
					aria-hidden={!showFeedback}
				>
					<FeedbackDrawer
						config={feedbackConfig}
						courseId={courseId}
						sequenceId={sequenceId}
						unitId={unitId}
						messageOrigin={messageOrigin}
						onClose={() => setShowFeedback(false)}
					/>
				</div>
			)}
		</>
	);
};

export default AuxiliarySidebarLayout;
