import {
	useCallback,
	useEffect,
	useLayoutEffect,
	useMemo,
	useRef,
	useState,
	type FC,
} from "react";
import { Link, matchPath, useLocation, useParams } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import {
	camelCaseObject,
	defineMessages,
	getAuthenticatedHttpClient,
	getProvidesAsStrings,
	getSiteConfig,
	getUrlByRouteRole,
	providesCourseBarRolesId,
	Slot,
	useIntl,
} from "@openedx/frontend-base";
import { Dropdown } from "@openedx/paragon";

// The shell's course bar (frontend-base shell/header/course-bar) fetches the tabs
// under this key, and its masquerade bar reads the same entry, so the key, the
// request and the normalised shape below repeat its private data/service.ts:
// one cache entry, one request. Check that file on a frontend-base bump.
const courseMetaQueryKey = (courseId: string) => [
	"org.openedx.frontend.app.header.courseMeta",
	courseId,
];

interface CourseTab {
	tabId: string;
	title: string;
	url: string;
}

const getCourseMeta = async (courseId: string): Promise<{ tabs: CourseTab[] }> => {
	const { data } = await getAuthenticatedHttpClient().get(
		`${getSiteConfig().lmsBaseUrl}/api/course_home/course_metadata/${courseId}`,
	);
	const { tabs = [] } = camelCaseObject(data) as { tabs?: CourseTab[] };
	return {
		tabs: tabs.map(({ tabId, title, url }) => ({
			tabId: tabId === "courseware" ? "outline" : tabId,
			title,
			url,
		})),
	};
};

const messages = defineMessages({
	courseMaterial: {
		id: "mitol.course.tabs.label",
		defaultMessage: "Course Material",
		description: "The accessible label for course tabs navigation",
	},
	more: {
		id: "mitol.course.tabs.overflow.menu",
		defaultMessage: "More...",
		description: "The title of the overflow menu for course tabs",
	},
});

// Tab URLs come from the LMS, so a relative one is relative to it.
const resolveTabUrl = (url: string) => new URL(url, getSiteConfig().lmsBaseUrl);

// The tab whose URL path is the longest prefix of the current path.
const findActiveTabId = (tabs: CourseTab[], pathname: string) => {
	let best: { tabId: string; length: number } | null = null;
	for (const tab of tabs) {
		const tabPath = resolveTabUrl(tab.url).pathname;
		const matched = matchPath({ path: `${tabPath}/*`, end: false }, pathname);
		if (matched && (!best || tabPath.length > best.length)) {
			best = { tabId: tab.tabId, length: tabPath.length };
		}
	}
	return best?.tabId ?? null;
};

const isClientRoute = (pathname: string) =>
	getProvidesAsStrings(providesCourseBarRolesId).some((role) => {
		const routePath = getUrlByRouteRole(role);
		return (
			!!routePath &&
			routePath.startsWith("/") &&
			matchPath({ path: routePath, end: false }, pathname) !== null
		);
	});

// A tab on this origin whose page an app on this site serves navigates in
// place; the rest load.
const tabTarget = (tab: CourseTab): { to: string } | { href: string } => {
	const url = resolveTabUrl(tab.url);
	return url.origin === window.location.origin && isClientRoute(url.pathname)
		? { to: `${url.pathname}${url.search}${url.hash}` }
		: { href: url.href };
};

const TabLink: FC<{ tab: CourseTab; className: string }> = ({ tab, className }) => {
	const target = tabTarget(tab);
	return "to" in target ? (
		<Link to={target.to} className={className}>
			{tab.title}
		</Link>
	) : (
		<a href={target.href} className={className}>
			{tab.title}
		</a>
	);
};

/**
 * The course tab bar, with the tabs that do not fit in a "More..." dropdown
 * instead of the shell's collapse-to-hamburger. Port of
 * legacy/ResponsiveCourseTabs.jsx, in the legacy markup (#courseTabsNavigation,
 * .nav-underline-tabs) that the ResponsiveCourseTabs block in mitxonline.scss
 * styles.
 */
const ResponsiveCourseTabs: FC = () => {
	const intl = useIntl();
	const { courseId = "" } = useParams();
	const { pathname } = useLocation();
	const { data } = useQuery({
		queryKey: courseMetaQueryKey(courseId),
		queryFn: () => getCourseMeta(courseId),
		retry: 2,
		enabled: !!courseId,
	});
	const tabs = data?.tabs;
	const activeTabId = useMemo(
		() => (tabs?.length ? findActiveTabId(tabs, pathname) : null),
		[tabs, pathname],
	);

	const navRef = useRef<HTMLElement | null>(null);
	const measureRef = useRef<HTMLDivElement | null>(null);
	const tabWidthsRef = useRef<number[]>([]);
	const moreWidthRef = useRef(0);
	// -1: not measured yet, so every tab renders and can be measured.
	const [splitIndex, setSplitIndex] = useState(-1);

	useLayoutEffect(() => {
		if (!measureRef.current || !tabs?.length) return;
		tabWidthsRef.current = Array.from(
			measureRef.current.querySelectorAll("[data-measure-tab]"),
		).map((el) => Math.ceil(el.getBoundingClientRect().width));
		const moreEl = measureRef.current.querySelector("[data-measure-more]");
		if (moreEl) {
			moreWidthRef.current = Math.ceil(moreEl.getBoundingClientRect().width);
		}
	}, [tabs]);

	const calculate = useCallback(() => {
		if (!navRef.current || !tabs?.length || !tabWidthsRef.current.length) return;
		const available = Math.floor(navRef.current.getBoundingClientRect().width);
		const widths = tabWidthsRef.current;
		if (widths.reduce((sum, w) => sum + w, 0) <= available) {
			setSplitIndex(tabs.length);
			return;
		}
		let used = moreWidthRef.current;
		let count = 0;
		for (const width of widths) {
			if (used + width > available) break;
			used += width;
			count += 1;
		}
		setSplitIndex(Math.max(count, 1));
	}, [tabs]);

	useEffect(() => {
		calculate();
		const nav = navRef.current;
		if (!nav) return undefined;
		const observer = new ResizeObserver(() => window.requestAnimationFrame(calculate));
		observer.observe(nav);
		return () => observer.disconnect();
	}, [calculate]);

	if (!tabs?.length) return null;

	const split = splitIndex === -1 ? tabs.length : splitIndex;
	const overflowTabs = tabs.slice(split);
	const isActive = (tab: CourseTab) => tab.tabId === activeTabId;

	return (
		<div id="courseTabsNavigation" className="mb-3 course-tabs-navigation">
			<div className="container-xl">
				<div className="nav-bar">
					<div className="nav-menu">
						<nav
							ref={navRef}
							aria-label={intl.formatMessage(messages.courseMaterial)}
							className="nav flex-nowrap nav-underline-tabs"
						>
							{tabs.slice(0, split).map((tab) => (
								<TabLink
									key={tab.tabId}
									tab={tab}
									className={`nav-item flex-shrink-0 nav-link${isActive(tab) ? " active" : ""}`}
								/>
							))}
							{overflowTabs.length > 0 && (
								<div className="pgn__tab_more nav-item flex-shrink-0 nav-link responsive-tabs-overflow">
									<Dropdown className="h-100">
										<Dropdown.Toggle
											variant="link"
											className="nav-link h-100"
											id="responsive-tabs-more-menu"
										>
											{intl.formatMessage(messages.more)}
										</Dropdown.Toggle>
										<Dropdown.Menu className="responsive-tabs-dropdown-menu">
											{overflowTabs.map((tab) => {
												const target = tabTarget(tab);
												return (
													<Dropdown.Item
														key={tab.tabId}
														{...("to" in target
															? { as: Link, to: target.to }
															: { href: target.href })}
														className={isActive(tab) ? "active" : ""}
													>
														{tab.title}
													</Dropdown.Item>
												);
											})}
										</Dropdown.Menu>
									</Dropdown>
								</div>
							)}
						</nav>
					</div>
					<Slot id="org.openedx.frontend.slot.header.courseNavigationBar.extraContent.v1" />
				</div>
			</div>
			{/* Off-screen copies at natural width, measured to decide the split. */}
			<div
				ref={measureRef}
				aria-hidden="true"
				style={{
					position: "fixed",
					visibility: "hidden",
					pointerEvents: "none",
					display: "flex",
					flexWrap: "nowrap",
					top: -10000,
					left: -10000,
					zIndex: -1,
				}}
			>
				{tabs.map((tab) => (
					<span
						key={tab.tabId}
						data-measure-tab
						className="nav-item flex-shrink-0 nav-link"
						style={{ whiteSpace: "nowrap" }}
					>
						{tab.title}
					</span>
				))}
				<span
					data-measure-more
					className="nav-item flex-shrink-0 nav-link"
					style={{ whiteSpace: "nowrap" }}
				>
					{intl.formatMessage(messages.more)}
				</span>
			</div>
		</div>
	);
};

export default ResponsiveCourseTabs;
