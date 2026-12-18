from macos_mcp.tree.config import (
    INTERACTIVE_ROLES,
    INTERACTIVE_SUBROLES,
    STATE_VALUED_ROLES,
    SCROLLABLE_ROLES,
    WINDOW_CONTROL_SUBROLES,
    PRUNABLE_ROLES,
    TEXT_INPUT_ROLES,
)
from macos_mcp.tree.views import (
    TreeState,
    TreeElementNode,
    ScrollElementNode,
    TextElementNode,
    BoundingBox,
)
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
import threading
import time
from collections import deque
from dataclasses import dataclass
from macos_mcp.desktop.config import BROWSER_BUNDLE_IDS, SYSTEM_UI_BUNDLE_IDS
from macos_mcp.desktop.views import Window
import macos_mcp.ax as ax
import logging
import objc

logger = logging.getLogger(__name__)

THREAD_MAX_RETRIES = 3

# Wall-clock budget for one snapshot's accessibility traversal. The per-app AX
# messaging timeout bounds a single call, not a whole walk, so an app that
# keeps answering (or whose tree never ends) would otherwise hold the entire
# snapshot. Apps still running at the deadline are dropped and the rest are
# returned.
TRAVERSAL_DEADLINE_SECONDS = 8.0

# Upper bound on word nodes emitted per text area. Each word costs an
# AXBoundsForRange round-trip, so an uncapped document can cost more than the
# entire rest of the snapshot. Raise it for deeper coverage of a single field;
# set it to 0 to turn word nodes off entirely.
MAX_WORD_NODES_PER_ELEMENT = 200


@dataclass
class _Scan:
    """How much of one application to walk.

    With no flag set the whole application is scanned: menus, main window
    or dialog. Each flag narrows that to one part; an app can carry several,
    as Docker Desktop does when its status icon and an alert are both up.
    """

    bundle_id: str
    is_browser: bool
    desktop_only: bool = False
    extras_only: bool = False
    dialog_only: bool = False


class Tree:
    _executor = ThreadPoolExecutor()
    # Latest traversal worker per bundle id, with the cancel event it runs
    # under. A snapshot joins a worker another snapshot already started instead
    # of scanning the same app twice, and skips one that has been given up on.
    _in_flight: dict[str, tuple[Future, threading.Event]] = {}
    # Makes "look for a worker, else start one, and record it" a single step.
    _lock = threading.Lock()
    # Carries the snapshot's cancel event to tree_traversal on the worker thread.
    _local = threading.local()

    def on_focus_changed(self, element, notification: str, pid: int) -> None:
        """
        Callback invoked by WatchDog when focus changes (FocusedUIElementChanged,
        FocusedWindowChanged, MainWindowChanged). Can be used to invalidate caches
        or trigger fresh tree reads to overcome macOS accessibility tree laziness.
        """

        logger.debug("Focus changed: notification=%s pid=%d", notification, pid)

    # (running pids) -> bundle ids that own a menu bar extra. Asking every
    # application for its extras menu bar costs ~7ms, but the answer only
    # changes when an application starts or quits, so it is cached against the
    # set of running processes. Enumerating those costs ~0.3ms.
    _extras_cache: tuple[frozenset, list[str]] | None = None

    @classmethod
    def bundles_with_menu_bar_extras(cls) -> list[str]:
        """Bundle ids of running apps that contribute a menu bar extra.

        Status icons belong to the application that owns them, not to the
        system UI, so an app like Docker or Ollama is never scanned by the
        normal rules -- it is neither frontmost nor system UI -- and its icon
        never reaches a snapshot even though it is plainly visible.

        Only the extras menu bar of these apps is scanned afterwards; walking
        their full window tree would cost far more than the single node they
        contribute.
        """
        try:
            running = [
                app
                for app in ax.GetRunningApplicationsRaw()
                # Includes accessory apps (policy 1), which is what most
                # menu-bar-only tools are.
                if app.activationPolicy() in (0, 1) and app.bundleIdentifier()
            ]
        except Exception as exc:
            logger.debug(f"could not enumerate running applications: {exc}")
            return []

        key = frozenset(app.processIdentifier() for app in running)
        cached = cls._extras_cache
        if cached is not None and cached[0] == key:
            return cached[1]

        candidates = [
            app
            for app in running
            if app.bundleIdentifier() not in SYSTEM_UI_BUNDLE_IDS
        ]

        def _has_extras(app):
            try:
                extras = ax.Control(pid=app.processIdentifier()).ExtrasMenuBar
                if extras is not None and extras.GetChildren():
                    return app.bundleIdentifier()
            except Exception:
                pass
            return None

        def _has_extras_pooled(app):
            # Worker threads are long-lived; drain PyObjC autoreleases per task.
            with objc.autorelease_pool():
                return _has_extras(app)

        # Probed in parallel. The first accessibility call to a process is far
        # more expensive than later ones -- roughly 8ms against microseconds --
        # because the connection has to be established, and there are ~50
        # running processes to ask. Serially that is over a second on a cold
        # start; concurrently it is about 200ms.
        #
        # Unlike parallelising work inside a single application, which does not
        # help because one accessibility server answers serially, these are
        # separate processes and genuinely respond at the same time.
        bundle_ids: list[str] = []
        if candidates:
            with ThreadPoolExecutor(
                max_workers=min(12, len(candidates)),
                thread_name_prefix="ax-extras-probe",
            ) as pool:
                bundle_ids = [b for b in pool.map(_has_extras_pooled, candidates) if b]

        cls._extras_cache = (key, bundle_ids)
        return bundle_ids

    def get_state(self, active_window: Window | None) -> TreeState:
        FINDER_BUNDLE_ID = "com.apple.finder"
        bundle_ids: list[str] = []
        system_bundle_ids: list[str] = []
        desktop_only_bundle_ids: list[str] = []
        extras_only_bundle_ids: list[str] = self.bundles_with_menu_bar_extras()
        active_bundle_id = active_window.bundle_id if active_window else None
        running = ax.GetRunningApplicationsByBundleIds(
            [*SYSTEM_UI_BUNDLE_IDS, *([active_bundle_id] if active_bundle_id else [])]
        )
        for bundle_id in SYSTEM_UI_BUNDLE_IDS:
            if app := running.get(bundle_id):
                system_bundle_ids.append(app.BundleIdentifier)
                bundle_ids.append(app.BundleIdentifier)
        if active_window:
            if app := running.get(active_window.bundle_id):
                ax.SetAttribute(app.Element, "AXEnhancedUserInterface", True)
            bundle_ids.append(active_window.bundle_id)
            # When a non-Finder app is active but has no visible window (e.g. minimized),
            # also scan Finder's desktop icons — but skip Finder's menu bar so we don't
            # show Finder menus while another app owns the menu bar.
            is_windowless = (
                active_window.bundle_id != FINDER_BUNDLE_ID
                and active_window.bounding_box.width == 0
                and active_window.bounding_box.height == 0
            )
            if is_windowless:
                desktop_only_bundle_ids.append(FINDER_BUNDLE_ID)

        # A background app's dialog is scanned only while the user can reach
        # it: Docker Desktop's alert floats over every app, whereas Finder's
        # "Empty Bin" drops behind the active app's windows the moment Finder
        # is deactivated. The latter is reported in the window list instead,
        # since its coordinates land on whatever covers it.
        dialog_only_bundle_ids = [
            bundle_id
            for dialog in ax.GetDialogs()
            if dialog.reachable
            and not dialog.frontmost
            and (bundle_id := dialog.app.BundleIdentifier)
            and bundle_id not in bundle_ids
        ]

        skipped_apps: list[str] = []
        interactive_nodes, scrollable_nodes, dom_informative_nodes = (
            self.get_window_wise_nodes(
                bundle_ids=bundle_ids,
                system_bundle_ids=system_bundle_ids,
                desktop_only_bundle_ids=desktop_only_bundle_ids,
                extras_only_bundle_ids=extras_only_bundle_ids,
                dialog_only_bundle_ids=dialog_only_bundle_ids,
                skipped=skipped_apps,
            )
        )

        return TreeState(
            status=True,
            interactive_nodes=interactive_nodes,
            scrollable_nodes=scrollable_nodes,
            dom_informative_nodes=dom_informative_nodes,
            skipped_apps=skipped_apps,
        )

    def get_window_wise_nodes(
        self,
        bundle_ids: list[str],
        system_bundle_ids: list[str] | None = None,
        desktop_only_bundle_ids: list[str] | None = None,
        extras_only_bundle_ids: list[str] | None = None,
        dialog_only_bundle_ids: list[str] | None = None,
        skipped: list[str] | None = None,
    ) -> tuple[list[TreeElementNode], list[ScrollElementNode], list[TextElementNode]]:
        """Scan the given apps in parallel.

        Bundle ids of apps left out of the result (traversal past the deadline,
        or an earlier worker still stuck on that app) are appended to
        ``skipped`` when it is given.
        """
        skipped = skipped if skipped is not None else []
        interactive_nodes: list[TreeElementNode] = []
        scrollable_nodes: list[ScrollElementNode] = []
        dom_informative_nodes: list[TextElementNode] = []

        # An app scanned in full needs no narrowing; otherwise each list adds
        # one part of the app to walk, and an app named in several lists gets
        # one task carrying every flag.
        scans: dict[str, _Scan] = {
            bundle_id: _Scan(bundle_id, bundle_id in BROWSER_BUNDLE_IDS) for bundle_id in bundle_ids
        }

        def _narrow(bundle_id: str, **flag: bool) -> None:
            if bundle_id in bundle_ids:
                return
            scan = scans.setdefault(bundle_id, _Scan(bundle_id, bundle_id in BROWSER_BUNDLE_IDS))
            for name, value in flag.items():
                setattr(scan, name, value)

        for bundle_id in desktop_only_bundle_ids or []:
            _narrow(bundle_id, desktop_only=True)
        for bundle_id in extras_only_bundle_ids or []:
            _narrow(bundle_id, extras_only=True)
        for bundle_id in dialog_only_bundle_ids or []:
            _narrow(bundle_id, dialog_only=True)

        executor = self._executor
        retry_counts: dict[str, int] = {bundle_id: 0 for bundle_id in scans}
        cancel = threading.Event()
        deadline = time.monotonic() + TRAVERSAL_DEADLINE_SECONDS

        future_cancel: dict[Future, threading.Event] = {}

        def _acquire(scan: _Scan) -> tuple[Future, threading.Event] | None:
            """The worker for this app, or None when it should be skipped.

            A worker that is still running is joined, so overlapping snapshots
            share one scan. One that a snapshot has already given up on (past
            its deadline) is stuck; it cannot be killed, so the app is skipped
            rather than queueing more work behind it, which would eventually
            exhaust the shared pool.
            """
            with self._lock:
                entry = self._in_flight.get(scan.bundle_id)
                if entry is not None and not entry[0].done():
                    return None if getattr(entry[0], "abandoned", False) else entry
                future = executor.submit(self._get_nodes_pooled, scan, cancel)
                self._in_flight[scan.bundle_id] = (future, cancel)
                return future, cancel

        future_to_bundle_id: dict = {}
        for scan in scans.values():
            acquired = _acquire(scan)
            if acquired is None:
                logger.warning(
                    "Skipping %s: its previous accessibility traversal is still running",
                    scan.bundle_id,
                )
                skipped.append(scan.bundle_id)
                continue
            future, future_cancel[future] = acquired
            future_to_bundle_id[future] = scan.bundle_id

        while future_to_bundle_id:
            done, _ = wait(
                list(future_to_bundle_id),
                timeout=max(deadline - time.monotonic(), 0),
                return_when=FIRST_COMPLETED,
            )
            if not done:
                # Workers stop at their next loop iteration once cancel is
                # set; one blocked inside a single AX call finishes on its own.
                for pending in future_to_bundle_id:
                    # Mark it so later snapshots skip this app, and so a snapshot
                    # sharing the worker discards its now-partial result.
                    pending.abandoned = True
                    future_cancel[pending].set()
                logger.warning(
                    "Accessibility traversal exceeded %.1fs; returning partial results "
                    "without: %s",
                    TRAVERSAL_DEADLINE_SECONDS,
                    ", ".join(future_to_bundle_id.values()),
                )
                skipped.extend(future_to_bundle_id.values())
                break
            for future in done:
                bundle_id = future_to_bundle_id.pop(future)
                if getattr(future, "abandoned", False):
                    # Another snapshot's deadline cancelled this worker, so what
                    # it returned is incomplete.
                    skipped.append(bundle_id)
                    continue
                try:
                    result = future.result()
                    if result:
                        element_nodes, scroll_nodes, info_nodes = result
                        interactive_nodes.extend(element_nodes)
                        scrollable_nodes.extend(scroll_nodes)
                        dom_informative_nodes.extend(info_nodes)
                except Exception as e:
                    retry_counts[bundle_id] = retry_counts.get(bundle_id, 0) + 1
                    logger.debug(
                        "Error processing bundle %s, retry %d: %s",
                        bundle_id,
                        retry_counts[bundle_id],
                        e,
                    )
                    if retry_counts[bundle_id] < THREAD_MAX_RETRIES:
                        acquired = _acquire(scans[bundle_id])
                        if acquired is None:
                            skipped.append(bundle_id)
                        else:
                            retry, future_cancel[retry] = acquired
                            future_to_bundle_id[retry] = bundle_id
                    else:
                        logger.error(
                            "Task failed for bundle %s after %d retries. Exact error: %s",
                            bundle_id,
                            THREAD_MAX_RETRIES,
                            e,
                            exc_info=True,
                        )
        return interactive_nodes, scrollable_nodes, dom_informative_nodes

    def _get_nodes_pooled(
        self, scan: _Scan, cancel: threading.Event
    ) -> tuple[list[TreeElementNode], list[ScrollElementNode], list[TextElementNode]]:
        """Run get_nodes inside an autorelease pool on the worker thread.

        get_nodes executes on the shared ThreadPoolExecutor's worker threads.
        PyObjC only installs an NSAutoreleasePool automatically on the main
        thread, so without draining a pool per task the autoreleased
        Objective-C objects created during AX traversal accumulate for the
        lifetime of these long-lived worker threads (a steady memory leak).

        cancel reaches tree_traversal through a thread-local, so the walk can
        stop once the snapshot's deadline has passed.
        """
        self._local.cancel = cancel
        try:
            with objc.autorelease_pool():
                return self.get_nodes(
                    scan.bundle_id,
                    scan.is_browser,
                    scan.desktop_only,
                    scan.extras_only,
                    scan.dialog_only,
                )
        finally:
            self._local.cancel = None

    def _traverse_windows(
        self,
        windows: list[ax.Control],
        app_name: str,
        interactive_nodes: list[TreeElementNode],
        scrollable_nodes: list[ScrollElementNode],
        dom_informative_nodes: list[TextElementNode],
        is_browser: bool,
    ) -> None:
        for window in windows:
            window_rect = window.BoundingRectangle
            self.tree_traversal(
                window,
                app_name,
                interactive_nodes,
                scrollable_nodes,
                dom_informative_nodes,
                main_window_bounding_box=(
                    BoundingBox.from_bounding_rectangle(window_rect)
                    if window_rect
                    else None
                ),
                is_browser=is_browser,
            )

    def get_nodes(
        self,
        bundle_id: str,
        is_browser: bool,
        desktop_only: bool = False,
        extras_only: bool = False,
        dialog_only: bool = False,
    ) -> tuple[list[TreeElementNode], list[ScrollElementNode], list[TextElementNode]]:
        """
        Get interactive and scrollable nodes for an app by bundle_id.
        Tree traversal begins here: starts from each window and recurses via tree_traversal.

        Args:
            bundle_id: Application bundle identifier.
            is_browser: Whether the app is a browser.
            desktop_only: When True, skip menu bar scanning (used for Finder desktop
                          items when another app owns the menu bar).
            extras_only: When True, scan the app's menu bar extras and skip its
                         menus and windows. Used for background apps that
                         contribute a status icon but whose own UI is not on
                         screen -- scanning their full tree would cost far more
                         than the one node they provide.
            dialog_only: When True, scan the sheet or modal dialog the app has
                         on screen and nothing else. Used for a background app
                         whose alert floats over the active app -- Docker
                         Desktop's restart prompt -- so it is neither the
                         active window nor system UI. Its menu bar is still
                         skipped: the frontmost app owns that.
        """
        app = ax.GetRunningApplicationByBundleId(bundle_id)
        if not app:
            return [], [], []

        # Optimization: Set a short timeout for AX messaging to prevent hanging on slow/unresponsive apps
        # Default is usually around 6 seconds; 0.5s is plenty for most well-behaved apps.
        ax.SetMessagingTimeout(app.Element, 0.5)

        app_name = app.Name or bundle_id
        interactive_nodes: list[TreeElementNode] = []
        scrollable_nodes: list[ScrollElementNode] = []
        dom_informative_nodes: list[TextElementNode] = []

        if extras_only or dialog_only:
            if extras_only and (extras := app.ExtrasMenuBar):
                self.tree_traversal(
                    extras,
                    app_name,
                    interactive_nodes,
                    scrollable_nodes,
                    [],
                    is_browser=is_browser,
                )
            if dialog_only and (dialog := app.Dialog):
                self._traverse_windows(
                    [dialog.window],
                    app_name,
                    interactive_nodes,
                    scrollable_nodes,
                    dom_informative_nodes,
                    is_browser,
                )
            return interactive_nodes, scrollable_nodes, dom_informative_nodes

        main_window = app.MainWindow
        dialog = app.Dialog

        menubar = None
        extras_menubar = None
        # The menu bar is scanned even while a dialog is up: AppKit keeps
        # menu items that work when modal live, and the agent needs the menus
        # to see what the app offers.
        if not desktop_only:
            if menubar := app.MenuBar:
                self.tree_traversal(
                    menubar,
                    app_name,
                    interactive_nodes,
                    scrollable_nodes,
                    [],
                    is_browser=is_browser,
                )
            if extras_menubar := app.ExtrasMenuBar:
                self.tree_traversal(
                    extras_menubar,
                    app_name,
                    interactive_nodes,
                    scrollable_nodes,
                    [],
                    is_browser=is_browser,
                )
        # A sheet or modal dialog blocks the window behind it until it is
        # dismissed. That window stays in the accessibility tree reporting
        # itself as enabled, so scanning it yields nodes whose coordinates do
        # nothing when clicked -- a Chrome upload picker leaves 38 of 80 nodes
        # in that state. Only the dialog is walked.
        if dialog is not None:
            self._traverse_windows(
                [dialog.window],
                app_name,
                interactive_nodes,
                scrollable_nodes,
                dom_informative_nodes,
                is_browser,
            )
        elif main_window:
            if main_window_rect := main_window.BoundingRectangle:
                self.tree_traversal(
                    main_window,
                    app_name,
                    interactive_nodes,
                    scrollable_nodes,
                    dom_informative_nodes,
                    main_window_bounding_box=BoundingBox.from_bounding_rectangle(
                        main_window_rect
                    ),
                    is_browser=is_browser,
                )
        else:
            # MainWindow is None. Distinguish three cases:
            # 1. App has visible non-minimized windows (e.g. Finder desktop) — scan them.
            # 2. All windows are minimized — skip to avoid scanning invisible content.
            # 3. App has no windows at all (e.g. Dock) — scan children as fallback.
            all_windows = app.Windows
            visible_windows = [
                w for w in all_windows
                if not ax.GetAttribute(w.Element, "AXMinimized")
            ]
            if visible_windows:
                self._traverse_windows(
                    visible_windows,
                    app_name,
                    interactive_nodes,
                    scrollable_nodes,
                    dom_informative_nodes,
                    is_browser,
                )
            elif not all_windows:
                # Some windowless apps (e.g. Spotlight) report their menu bar
                # elements as top-level children too. Those were already fully
                # traversed above, so re-scanning them here would redundantly
                # re-walk the same (often large, mostly hidden) subtree.
                already_scanned = [c for c in (menubar, extras_menubar) if c]
                for child in app.GetChildren():
                    if any(child == scanned for scanned in already_scanned):
                        continue
                    self.tree_traversal(
                        child,
                        app_name,
                        interactive_nodes,
                        scrollable_nodes,
                        dom_informative_nodes,
                        is_browser=is_browser,
                    )
        return interactive_nodes, scrollable_nodes, dom_informative_nodes

    def iou_bounding_box(
        self, window_box: BoundingBox, element_box: BoundingBox
    ) -> BoundingBox:
        left = max(window_box.left, element_box.left)
        top = max(window_box.top, element_box.top)
        right = min(window_box.right, element_box.right)
        bottom = min(window_box.bottom, element_box.bottom)

        if right > left and bottom > top:
            return BoundingBox(
                left=left,
                top=top,
                right=right,
                bottom=bottom,
                width=right - left,
                height=bottom - top,
            )
        return BoundingBox(left=0, top=0, right=0, bottom=0, width=0, height=0)

    def _append_word_nodes(
        self,
        element,
        interactive_nodes: list[TreeElementNode],
        window_name: str,
        main_window_bounding_box: BoundingBox | None = None,
    ) -> None:
        """Emit one node per word in a text area, each individually addressable.

        Capped by MAX_WORD_NODES_PER_ELEMENT. Every word costs an
        AXBoundsForRange round-trip, so this is linear in word count and by
        far the most expensive thing the traversal can do: a 400-word text
        area measures ~250ms on its own, against ~220ms for a whole snapshot.
        The cap keeps one large document from dominating the capture.

        A word that soft-wraps yields one box per line, so each of those
        becomes its own node -- the box is what gets clicked, not the word.
        """
        try:
            words = ax.Control(element=element).WordBoundingBoxes()
        except Exception:
            return
        if not words:
            # None when the app exposes no range geometry (AXBoundsForRange
            # absent), which is common outside native Cocoa text views.
            return

        emitted = 0
        for word, boxes in words:
            if emitted >= MAX_WORD_NODES_PER_ELEMENT:
                logger.debug(
                    "word node cap (%d) reached for a text area in %s; "
                    "%d words not emitted",
                    MAX_WORD_NODES_PER_ELEMENT,
                    window_name,
                    len(words) - emitted,
                )
                break
            for rect in boxes:
                bounding_box = BoundingBox.from_bounding_rectangle(rect)
                if main_window_bounding_box:
                    bounding_box = self.iou_bounding_box(
                        main_window_bounding_box, bounding_box
                    )
                if bounding_box.width <= 0 or bounding_box.height <= 0:
                    continue
                interactive_nodes.append(
                    TreeElementNode(
                        bounding_box=bounding_box,
                        center=bounding_box.get_center(),
                        name=word,
                        control_type="Word",
                        window_name=window_name,
                        metadata={},
                    )
                )
            emitted += 1

    def _dom_correction(
        self,
        attrs: dict,
        node: TreeElementNode,
        window_name: str,
        main_window_bounding_box: BoundingBox | None = None,
    ) -> TreeElementNode | None:
        """Refine a node for browser content, or drop it.

        Returns the node unchanged when nothing applies, a replacement when
        it does, or None when the node should not be emitted at all.
        """
        if attrs["role"] != "AXLink":
            return node

        children = attrs.get("children", [])
        if not children:
            return node

        # Single batch call: check role and get display attrs in one IPC round-trip.
        child_attrs = ax.GetTraversalBatch(children[0])
        if child_attrs["role"] != "AXHeading":
            return node

        # A link wrapping a heading is represented by the heading itself. If
        # the heading has no rect there is nothing to point at, so the node is
        # dropped rather than emitted with the link's own geometry.
        if not child_attrs["rect"]:
            return None

        bounding_box = BoundingBox.from_bounding_rectangle(child_attrs["rect"])
        if main_window_bounding_box:
            bounding_box = self.iou_bounding_box(main_window_bounding_box, bounding_box)
        metadata = {}
        if child_attrs["identifier"]:
            metadata["axidentifier"] = child_attrs["identifier"]
        return TreeElementNode(
            bounding_box=bounding_box,
            center=bounding_box.get_center(),
            name=child_attrs["label"] or "",
            control_type=child_attrs["role"] or "",
            window_name=window_name,
            metadata=metadata,
        )

    def _desktop_correction(
        self,
        attrs: dict,
        node: TreeElementNode,
        window_name: str,
        main_window_bounding_box: BoundingBox | None = None,
    ) -> TreeElementNode | None:
        """Refine a node for native content, or drop it.

        Returns the node unchanged when nothing applies. Kept symmetrical with
        _dom_correction -- it has no drop case today, but the caller treats
        both the same way.
        """
        role = attrs["role"]
        rect = attrs["rect"]

        def relabelled(name: str) -> TreeElementNode:
            bounding_box = BoundingBox.from_bounding_rectangle(rect)
            if main_window_bounding_box:
                bounding_box = self.iou_bounding_box(
                    main_window_bounding_box, bounding_box
                )
            return TreeElementNode(
                bounding_box=bounding_box,
                center=bounding_box.get_center(),
                name=name,
                control_type=role,
                window_name=window_name,
                metadata=node.metadata,
            )

        if role in ["AXCell", "AXGroup"]:
            children = attrs.get("children", [])
            current_element = children[0] if children else None
            found_static_text_value = None

            visited: set = set()
            cancel = getattr(self._local, "cancel", None)
            while current_element:
                if cancel is not None and cancel.is_set():
                    break
                if current_element in visited:
                    break
                visited.add(current_element)
                # Optimization: Single IPC call for Role, Value, and Children to continue traversal
                batch = ax.GetMultipleAttributeValues(
                    current_element,
                    [ax.Attribute.Role, ax.Attribute.Value, ax.Attribute.Children],
                )

                if batch.get(ax.Attribute.Role) == "AXStaticText":
                    found_static_text_value = batch.get(ax.Attribute.Value) or ""
                    break

                next_children = batch.get(ax.Attribute.Children)
                current_element = next_children[0] if next_children else None

            # `is not None` on purpose: an empty label still replaces the node.
            if found_static_text_value is not None:
                return relabelled(found_static_text_value)

        elif role == "AXButton":
            subrole = attrs["subrole"]
            if subrole in WINDOW_CONTROL_SUBROLES:
                return relabelled(WINDOW_CONTROL_SUBROLES[subrole] or "")

        return node

    def tree_traversal(
        self,
        root_control: ax.Control,
        window_name: str,
        interactive_nodes: list[TreeElementNode],
        scrollable_nodes: list[ScrollElementNode],
        dom_informative_nodes: list[TextElementNode],
        main_window_bounding_box: BoundingBox | None = None,
        is_browser: bool = False,
    ) -> None:
        """
        Traverse the accessibility tree iteratively and collect interactive and scrollable nodes.

        Uses a two-phase attribute fetch strategy to minimise cross-process IPC cost:
          Phase 1 (every element): 8 cheap attributes — role, visibility, bounds, children.
          Phase 2 (interactive elements only, ~5-10%): 9 display/metadata attributes.
        This avoids marshalling string attributes for the ~90% of non-interactive nodes.
        """
        # Third element: whether this node's parent had a usable box. A
        # collapsed wrapper directly inside a real container is the overlay
        # pattern worth descending into; a collapsed wrapper inside another
        # collapsed wrapper is far more likely to be genuinely hidden.
        stack = deque([(root_control.Element, is_browser, True)])
        # AX elements hash and compare by CFHash/CFEqual, so two references to
        # the same element collapse to one entry. A locked session makes
        # Notification Center report an AXApplication whose children include
        # the application itself; without this the walk never ends.
        visited: set = set()
        cancel = getattr(self._local, "cancel", None)

        while stack:
            if cancel is not None and cancel.is_set():
                return
            element, current_is_browser, parent_box_ok = stack.pop()
            if element in visited:
                continue
            visited.add(element)

            # --- Phase 1: minimal batch for all elements ---
            early = ax.GetEarlyTraversalBatch(element)

            role = early["role"]
            rect = early["rect"]
            children = early["children"]

            if early["hidden"] or role in PRUNABLE_ROLES:
                continue

            if rect is None:
                for child_element in reversed(children):
                    stack.append((child_element, current_is_browser, parent_box_ok))
                continue

            is_visible = rect.width > 1 and rect.height > 1

            if role == "AXMenu" and not is_visible:
                # A closed submenu reports a degenerate (0-size) rect for its
                # entire subtree — every descendant AXMenuItem/AXMenu inherits
                # the same collapsed geometry, so none of them can ever pass
                # the is_visible check below. Skip walking the (often large)
                # hidden submenu instead of paying one AX round-trip per item.
                continue

            has_roles = (role in INTERACTIVE_ROLES) or (role == "AXImage")
            has_title_ui_element = bool(early["title_ui_element"])

            # Some elements are clickable without adopting an interactive role.
            # A Notification Centre banner is an AXGroup carrying the subrole
            # AXNotificationCenterBanner.
            #
            # Note this is matched on subrole rather than on "advertises an
            # AXPress action": Electron applications attach press actions to
            # wrapper elements liberally, and using actions as the signal added
            # 118 nodes to a 95-node capture -- mostly AXGroup and AXStaticText
            # containers, including icon-font glyphs as names.
            has_interactive_subrole = early["subrole"] in INTERACTIVE_SUBROLES
            
            has_list_title = role == "AXList" and bool(
                ax.GetAttribute(element, ax.Attribute.Title)
            )


            is_interactive = (
                (has_roles and early["enabled"])
                or bool(early["help"])
                or early["has_popup"]
                or bool(early["index"])
                or has_title_ui_element
                or has_interactive_subrole
                or has_list_title
            ) and is_visible



            bounding_box = BoundingBox.from_bounding_rectangle(rect)
            if main_window_bounding_box:
                bounding_box = self.iou_bounding_box(
                    main_window_bounding_box, bounding_box
                )
                if bounding_box.width == 0 or bounding_box.height == 0:
                    # The element itself has no clickable area, so it is not
                    # emitted -- but a collapsed container says nothing about
                    # its descendants. Instagram positions a floating button
                    # inside a zero-height wrapper at the page bottom, and
                    # pruning here removed the whole subtree even though the
                    # button had a perfectly good rect inside the window.
                    # Mirrors how a None rect is already handled above.
                    if parent_box_ok:
                        for child_element in reversed(children):
                            stack.append((child_element, current_is_browser, False))
                    continue

            if is_interactive:
                # --- Phase 2: display/metadata attributes, only for interactive elements ---
                late = ax.GetLateTraversalBatch(element, role)

                # Resolve TitleUIElement ref (fetched in phase 1) to its display text.
                title_ui_element_text = None
                if early["title_ui_element"] is not None:
                    ref_raw = ax.GetMultipleAttributeValues(
                        early["title_ui_element"],
                        [
                            ax.Attribute.Title,
                            ax.Attribute.Value,
                            ax.Attribute.Description,
                        ],
                    )
                    title_ui_element_text = (
                        ref_raw.get(ax.Attribute.Title)
                        or ref_raw.get(ax.Attribute.Value)
                        or ref_raw.get(ax.Attribute.Description)
                        or None
                    )

                linked_title = (
                    str(title_ui_element_text) if title_ui_element_text else ""
                )
                if role in STATE_VALUED_ROLES:
                    # AXValue here is the state, not a name, so it is skipped:
                    # a switch reporting 1 would otherwise be labelled "1".
                    label = (
                        late["title"]
                        or late["description"]
                        or linked_title
                        or late["identifier"]
                    )
                else:
                    label = late["label"] or linked_title

                attrs = {**early, **late, "title_ui_element": title_ui_element_text}

                center = bounding_box.get_center()
                metadata = {}

                if role == "AXTextField":
                    if placeholder := late["placeholder"]:
                        metadata["placeholder"] = placeholder
                    if value := late["value"]:
                        metadata["value"] = value

                elif role in set(["AXComboBox", "AXTextArea", "AXRow"]):
                    if placeholder := late["placeholder"]:
                        metadata["placeholder"] = placeholder
                    if value := late["value"]:
                        metadata["value"] = value
                    if late["expanded"] is not None:
                        metadata["expanded"] = late["expanded"]
                    if early["has_popup"]:
                        metadata["has_popup"] = early["has_popup"]

                elif role == "AXRadioButton":
                    if value := late["value"]:
                        metadata["selected"] = value

                elif role in ("AXMenuItem", "AXMenuBarItem"):
                    if shortcut := late["shortcut"]:
                        metadata["shortcut"] = shortcut

                elif role == "AXCheckBox":
                    # 0 off, 1 on, 2 mixed -- the third state is what a "select
                    # all" box shows when only some of its items are selected.
                    if (value := late["value"]) is not None:
                        try:
                            state = int(value)
                        except (TypeError, ValueError):
                            state = None
                        if state is not None:
                            metadata["checked"] = (
                                "mixed" if state == 2 else bool(state)
                            )

                elif role == "AXPopUpButton":
                    if title_ui_element_text:
                        metadata["title"] = title_ui_element_text
                    if value := late["value"]:
                        metadata["selected"] = value

                elif role == "AXLink":
                    if url := late["url"]:
                        if url.startswith(("file://", "http://", "https://")):
                            metadata["url"] = url

                elif role == "AXImage":
                    if filename := late["filename"]:
                        metadata["filename"] = filename
                    if url := late["url"]:
                        if url.startswith(("file://", "http://", "https://")):
                            metadata["url"] = url

                # Selection state for text-entry roles, kept out of the
                # role-specific chain above so it applies uniformly. A caret
                # (zero-length) is the resting state of every focused field and
                # would be noise on every node, so only real selections are
                # reported -- what matters to a caller is whether typing would
                # replace existing content.
                if role in TEXT_INPUT_ROLES or early["subrole"] == "AXSearchField":
                    selection = late.get("selected_range")
                    if selection is not None and selection[1] > 0:
                        metadata["selected_text"] = late.get("selected_text") or ""
                        total = len(str(late["value"] or ""))
                        if selection[0] == 0 and total and selection[1] == total:
                            metadata["all_selected"] = True

                if late.get("identifier"):
                    metadata["axidentifier"] = late["identifier"]

                # Close/minimise/zoom/full-screen buttons expose no title,
                # description, value or identifier, so they are nameless and
                # any name-based filtering drops them. They belong to the OS
                # window frame rather than app content, so name them here --
                # _desktop_correction already does this for native windows, but
                # browsers take the _dom_correction path and would otherwise
                # lose their window controls entirely.
                if not label and (window_subrole := WINDOW_CONTROL_SUBROLES.get(early["subrole"])):
                    label = window_subrole

                # Third-party menu bar extras are pure icons: Claude, Docker,
                # Ollama and LM Studio each expose one AXMenuBarItem with no
                # title, description, value or identifier, so name-based
                # filtering drops them despite their being visible with real
                # geometry. The owning application's name is the only
                # meaningful thing to call them.
                #
                # Only unnamed items are affected, so an app's real menus
                # (File, Edit, ...) keep their own titles, and Control Centre's
                # disabled extras stay out because they are already filtered on
                # geometry -- they sit at (0, 900) with zero size.
                if not label and role == "AXMenuBarItem":
                    label = window_name

                node = TreeElementNode(
                    bounding_box=bounding_box,
                    center=center,
                    name=label,
                    control_type=role,
                    window_name=window_name,
                    metadata=metadata,
                )

                correct = (
                    self._dom_correction
                    if current_is_browser
                    else self._desktop_correction
                )
                node = correct(attrs, node, window_name, main_window_bounding_box)
                if node is not None and len(node.name.strip())>0:
                    interactive_nodes.append(node)

                # Word-level boxes for text areas. Emitted as their own nodes
                # rather than metadata so each word is individually clickable,
                # matching how Windows-MCP surfaces them.
                if role == "AXTextArea":
                    self._append_word_nodes(
                        element,
                        interactive_nodes,
                        window_name,
                        main_window_bounding_box,
                    )

            if role in SCROLLABLE_ROLES and is_visible:
                first_child = children[0] if children else None
                scroll_label = ""
                if first_child is not None:
                    child_late = ax.GetLateTraversalBatch(first_child)
                    scroll_label = child_late["label"]
                scrollable_nodes.append(
                    ScrollElementNode(
                        name=scroll_label,
                        control_type=role,
                        window_name=window_name,
                        bounding_box=bounding_box,
                        center=bounding_box.get_center(),
                    )
                )

            for child_element in reversed(children):
                stack.append((child_element, current_is_browser, True))
