"""
Read desktop notifications from Notification Centre via Accessibility.

Notification Centre (``com.apple.notificationcenterui``) exposes banners and
the open panel in its AX tree: a banner is an ``AXGroup`` with subrole
``AXNotificationCenterBanner`` (grouped/older ones use
``AXNotificationCenterBannerStack``), which the tree scanner already treats
as interactive. This module turns that subtree into structured data and
buffers what it sees, so transient banners are not missed between calls.

Everything macOS-specific is imported lazily inside functions. The parser
and buffer below operate on plain node dicts, so they can be unit-tested on
any platform with fake trees.

The AX layout of Notification Centre is undocumented and varies between
macOS versions, so parsing is defensive: unknown shapes degrade to whatever
text could be extracted rather than raising.
"""

import hashlib
import logging
import re
import threading
import time
from collections import deque
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)

NOTIFICATION_CENTRE_BUNDLE_ID = "com.apple.notificationcenterui"

# Subroles that mark a notification. BannerStack is a grouped/older
# notification collapsed with others from the same app.
NOTIFICATION_SUBROLES = {
    "AXNotificationCenterBanner",
    "AXNotificationCenterBannerStack",
    "AXNotificationCenterAlert",
}

# Relative/absolute time labels Notification Centre shows on a banner,
# e.g. "now", "5m ago", "2h ago", "Yesterday", "09:41", "Mon".
_TIME_RE = re.compile(
    r"^(now|just now|\d+\s*[smhdw]\s*ago|\d+\s*(sec|min|hour|day)s?\s*ago|"
    r"yesterday|today|mon|tue|wed|thu|fri|sat|sun|"
    r"\d{1,2}:\d{2}(\s*[ap]m)?)$",
    re.IGNORECASE,
)

# Bounds for converting a live AX subtree to plain dicts. Notification
# Centre's tree is small; these only guard against pathological shapes.
_MAX_DEPTH = 14
_MAX_NODES = 3000


# =============================================================================
# Parsing (pure, platform-independent)
# =============================================================================


def _clean(value: Any) -> str:
    """Coerce an AX attribute value to a stripped string, '' if unusable."""
    if value is None or isinstance(value, bool):
        return ""
    if isinstance(value, (list, tuple)):
        return ""
    text = str(value).strip()
    return text


def _collect_texts(node: dict, texts: list[str], actions: list[str]) -> None:
    """Depth-first collect static texts and button labels under a banner."""
    for child in node.get("children") or []:
        role = child.get("role") or ""
        if role == "AXStaticText":
            text = _clean(child.get("value")) or _clean(child.get("title"))
            if text and text not in texts:
                texts.append(text)
            continue
        if role in ("AXButton", "AXMenuButton"):
            label = (
                _clean(child.get("title"))
                or _clean(child.get("description"))
                or _clean(child.get("value"))
            )
            if label and label not in actions:
                actions.append(label)
            continue
        _collect_texts(child, texts, actions)


def parse_notification(node: dict) -> Optional[dict]:
    """Extract one notification from a banner node dict, or None if empty.

    Field assignment is a heuristic over the banner's static texts, whose
    order is roughly app, title, body..., with a time label mixed in:
    three or more texts map to app/title/body, two to title/body, one to
    title. The raw ``texts`` list is always included so callers can recover
    anything the heuristic misfiled on a macOS version with a new layout.
    """
    texts: list[str] = []
    actions: list[str] = []
    _collect_texts(node, texts, actions)

    banner_title = _clean(node.get("title"))
    banner_description = _clean(node.get("description"))
    if banner_title and banner_title not in texts:
        texts.insert(0, banner_title)

    time_label = None
    content = []
    for text in texts:
        if time_label is None and _TIME_RE.match(text):
            time_label = text
        else:
            content.append(text)

    if not content and not banner_description:
        return None

    app = title = body = None
    if len(content) >= 3:
        app, title = content[0], content[1]
        body = "\n".join(content[2:])
    elif len(content) == 2:
        title, body = content
    elif len(content) == 1:
        title = content[0]
    if title is None:
        title = banner_description

    for action in node.get("actions") or []:
        action = _clean(action)
        if action and action not in actions:
            actions.append(action)

    return {
        "app": app,
        "title": title,
        "body": body,
        "time": time_label,
        "actions": actions,
        "texts": texts,
        "subrole": node.get("subrole"),
    }


def _descendants(node: dict):
    stack = list(node.get("children") or [])
    while stack:
        child = stack.pop()
        yield child
        if isinstance(child, dict):
            stack.extend(child.get("children") or [])


def parse_notifications(root: Optional[dict]) -> list[dict]:
    """Find every notification banner in a node tree (panel or banners)."""
    found: list[dict] = []
    if not root:
        return found
    stack = [root]
    while stack:
        node = stack.pop()
        if not isinstance(node, dict):
            continue
        if (node.get("subrole") or "") in NOTIFICATION_SUBROLES:
            # A stack may contain the individual banners; parsing the stack
            # itself would then duplicate its first child. Only parse a
            # stack when it has no banner descendants of its own.
            if node.get("subrole") == "AXNotificationCenterBannerStack" and any(
                isinstance(child, dict)
                and (child.get("subrole") or "") in NOTIFICATION_SUBROLES
                for child in _descendants(node)
            ):
                stack.extend(reversed(node.get("children") or []))
                continue
            parsed = parse_notification(node)
            if parsed:
                found.append(parsed)
            continue
        stack.extend(reversed(node.get("children") or []))
    return found


def notification_key(notification: dict) -> str:
    """Stable identity for dedupe. Time is excluded: 'now' becomes '1m ago'
    on the same notification, and that must not look like a new one."""
    raw = "\x1f".join(
        _clean(notification.get(field)) for field in ("app", "title", "body")
    )
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


# =============================================================================
# Buffer with cursor
# =============================================================================


class NotificationBuffer:
    """Bounded, thread-safe store of seen notifications.

    Each entry gets a monotonically increasing ``seq``; clients pass the
    last seq they saw as a cursor and get everything after it. Identical
    notifications re-seen within ``dedupe_window`` seconds (the same banner
    scanned repeatedly, or sitting in the panel) are recorded once; each
    re-sighting refreshes the window, so a notification that stays visible
    in the panel is never re-recorded. A genuinely repeated notification
    arriving after the window since it was last seen is recorded again.
    """

    def __init__(self, maxlen: int = 200, dedupe_window: float = 600.0):
        self._entries: deque[dict] = deque(maxlen=maxlen)
        self._seen: dict[str, float] = {}
        self._seq = 0
        self._dedupe_window = dedupe_window
        self._condition = threading.Condition()

    def _prune_seen(self, now: float) -> None:
        """Drop dedupe memory older than the window (caller holds the lock)."""
        cutoff = now - self._dedupe_window
        self._seen = {k: t for k, t in self._seen.items() if t >= cutoff}

    def seed(
        self, notifications: list[dict], now: Optional[float] = None
    ) -> int:
        """Mark notifications already-seen without recording them.

        Used for the Notification Centre backlog present at startup: those
        are history, not news, so they must not become buffer entries or
        advance the cursor. Seeding only populates the dedupe registry;
        later scans of the same backlog are then ignored (and refresh the
        dedupe window, so it cannot re-flood once the window passes).
        Returns how many were newly seeded.
        """
        now = time.time() if now is None else now
        seeded = 0
        with self._condition:
            self._prune_seen(now)
            for notification in notifications:
                key = notification_key(notification)
                if key not in self._seen:
                    seeded += 1
                self._seen[key] = now
        return seeded

    def add(
        self, notifications: list[dict], now: Optional[float] = None
    ) -> list[dict]:
        """Ingest parsed notifications; return the newly recorded entries."""
        now = time.time() if now is None else now
        added = []
        with self._condition:
            self._prune_seen(now)
            for notification in notifications:
                key = notification_key(notification)
                if key in self._seen:
                    # Still visible: refresh so it is not re-recorded when
                    # the original sighting ages out of the dedupe window.
                    self._seen[key] = now
                    continue
                self._seen[key] = now
                self._seq += 1
                entry = {
                    **notification,
                    "seq": self._seq,
                    "seen_at": now,
                }
                self._entries.append(entry)
                added.append(entry)
            if added:
                self._condition.notify_all()
        return added

    @property
    def cursor(self) -> int:
        with self._condition:
            return self._seq

    def since(self, cursor: int = 0) -> tuple[list[dict], int]:
        """Entries after ``cursor``, plus the cursor to pass next time."""
        with self._condition:
            entries = [e for e in self._entries if e["seq"] > cursor]
            return entries, self._seq

    def wait_since(
        self, cursor: int = 0, timeout: float = 30.0
    ) -> tuple[list[dict], int]:
        """Block until an entry after ``cursor`` exists or ``timeout`` passes."""
        deadline = time.monotonic() + max(0.0, timeout)
        with self._condition:
            while True:
                entries = [e for e in self._entries if e["seq"] > cursor]
                if entries:
                    return entries, self._seq
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return [], self._seq
                self._condition.wait(remaining)


# =============================================================================
# Live AX access (macOS only; imports are lazy)
# =============================================================================


def _element_to_node(element: Any, depth: int = 0, budget: Optional[list] = None) -> dict:
    """Convert a live AX element subtree to plain dicts for the parser."""
    from macos_mcp import ax

    if budget is None:
        budget = [_MAX_NODES]
    budget[0] -= 1
    attrs = ax.GetMultipleAttributeValues(
        element,
        [
            ax.Attribute.Role,
            ax.Attribute.Subrole,
            ax.Attribute.Title,
            ax.Attribute.Description,
            ax.Attribute.Value,
        ],
    )
    node = {
        "role": _clean(attrs.get(ax.Attribute.Role)) or None,
        "subrole": _clean(attrs.get(ax.Attribute.Subrole)) or None,
        "title": _clean(attrs.get(ax.Attribute.Title)) or None,
        "description": _clean(attrs.get(ax.Attribute.Description)) or None,
        "value": _clean(attrs.get(ax.Attribute.Value)) or None,
        "actions": [],
        "children": [],
    }
    if node["subrole"] in NOTIFICATION_SUBROLES:
        try:
            node["actions"] = [str(a) for a in ax.GetActionNames(element)]
        except Exception:
            pass
    if depth < _MAX_DEPTH and budget[0] > 0:
        try:
            children = ax.GetChildren(element) or []
        except Exception:
            children = []
        for child in children:
            if budget[0] <= 0:
                break
            try:
                node["children"].append(_element_to_node(child, depth + 1, budget))
            except Exception:
                continue
    return node


def _notification_centre_pid() -> Optional[int]:
    from Cocoa import NSWorkspace

    for app in NSWorkspace.sharedWorkspace().runningApplications():
        if app.bundleIdentifier() == NOTIFICATION_CENTRE_BUNDLE_ID:
            return app.processIdentifier()
    return None


def scan_notifications(pid: Optional[int] = None) -> list[dict]:
    """Parse whatever Notification Centre currently shows (banners + panel)."""
    from ApplicationServices import AXUIElementCreateApplication

    pid = pid or _notification_centre_pid()
    if not pid:
        return []
    element = AXUIElementCreateApplication(pid)
    if not element:
        return []
    return parse_notifications(_element_to_node(element))


class _ObserverShim:
    """Routes ax.events' global AXObserver callback to the watcher.

    ``EventObserver`` only observes regular (Dock-visible) apps, which
    Notification Centre is not, so the watcher registers an ``AppObserver``
    for its pid directly and plugs this shim into the same registry the
    global callback dispatches through.
    """

    def __init__(self, watcher: "NotificationWatcher"):
        self._watcher = watcher

    def _has_observer(self, observer: Any) -> bool:
        app_observer = self._watcher._app_observer
        return app_observer is not None and app_observer.matches_observer(observer)

    def _dispatch(self, element: Any, notification: str, pid: int) -> None:
        self._watcher.request_scan()


class NotificationWatcher:
    """Background capture of notifications into a ``NotificationBuffer``.

    Primary signal is an AXObserver on Notification Centre for
    window-created/created events, which fires as banners appear. A slow
    poll scan runs alongside as a fallback (observer registration can fail,
    and the open panel changes without new windows); buffer dedupe makes
    the overlap harmless. ``scan`` is injectable for tests.

    The first successful scan after each start only seeds the buffer's
    dedupe registry: Notification Centre's existing backlog is history,
    and recording it would make the first ``wait_for_notification`` return
    days of old notifications as if they were new. Only notifications
    arriving after that seed scan are recorded. ``list_notifications``
    (via ``scan_now``) still returns everything currently visible.
    """

    def __init__(
        self,
        buffer: Optional[NotificationBuffer] = None,
        scan: Optional[Callable[[], list[dict]]] = None,
        poll_interval: float = 2.0,
    ):
        self.buffer = buffer or NotificationBuffer()
        self._scan = scan or scan_notifications
        self._poll_interval = poll_interval
        self._running = threading.Event()
        self._scan_requested = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._app_observer = None
        self._observer_pid: Optional[int] = None
        self.observer_active = False
        # Until the first successful scan seeds the backlog (see class
        # docstring). Reset on stop so a restart re-seeds rather than
        # flooding the buffer with everything that arrived meanwhile.
        self._needs_seed = True

    @property
    def is_running(self) -> bool:
        return self._running.is_set()

    def start(self) -> None:
        if self._running.is_set():
            return
        # Seed synchronously, before the observer/polling thread starts, so
        # there is no window where a poll records the backlog as new. A
        # banner arriving during the seed scan is either in that scan
        # (seeded, i.e. treated as pre-existing) or picked up by the
        # thread's first poll, which runs immediately; only a banner that
        # appears and vanishes entirely within the seed scan is missed.
        # If the seed scan fails (e.g. no Accessibility permission yet),
        # _needs_seed stays set and the first successful scan seeds instead.
        self.scan_now()
        self._running.set()
        self._thread = threading.Thread(
            target=self._run, name="NotificationWatcher", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._running.clear()
        self._scan_requested.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=3.0)
        self._thread = None
        self._needs_seed = True

    def request_scan(self) -> None:
        self._scan_requested.set()

    def scan_now(self) -> list[dict]:
        """Scan immediately, ingest into the buffer, return what's visible.

        The first successful scan after construction/start/stop seeds the
        dedupe registry instead of recording (see class docstring); the
        visible list is returned either way, so listing is unaffected.
        """
        try:
            visible = self._scan()
        except Exception as exc:
            logger.debug(f"Notification scan failed: {exc}")
            return []
        if self._needs_seed:
            self._needs_seed = False
            seeded = self.buffer.seed(visible)
            logger.debug(f"Seeded {seeded} pre-existing notifications")
        else:
            self.buffer.add(visible)
        return visible

    # -- watcher thread ----------------------------------------------------

    def _ensure_observer(self) -> None:
        """(Re)attach the AXObserver if Notification Centre (re)started."""
        try:
            pid = _notification_centre_pid()
        except Exception:
            pid = None
        if pid == self._observer_pid and self._app_observer is not None:
            return
        self._teardown_observer()
        if not pid:
            return
        try:
            from macos_mcp.ax import events as ax_events
            from macos_mcp.ax.enums import Notification

            observer = ax_events.AppObserver(pid, parent=None)
            # AppObserver adds its run-loop source to the current thread's
            # run loop, so this must run on the watcher thread.
            if observer.start(
                [Notification.WindowCreated, Notification.Created]
            ):
                self._app_observer = observer
                self._observer_pid = pid
                self.observer_active = True
                ax_events._observer_registry[id(self)] = _ObserverShim(self)
            else:
                observer.stop()
                # Remember the pid so a failed attach (e.g. no Accessibility
                # permission) is not retried every poll; polling still works
                # as far as permission allows, and a NC restart re-triggers.
                self._observer_pid = pid
        except Exception as exc:
            logger.debug(f"Could not observe Notification Centre: {exc}")

    def _teardown_observer(self) -> None:
        if self._app_observer is not None:
            try:
                from macos_mcp.ax import events as ax_events

                ax_events._observer_registry.pop(id(self), None)
            except Exception:
                pass
            try:
                self._app_observer.stop()
            except Exception:
                pass
        self._app_observer = None
        self._observer_pid = None
        self.observer_active = False

    def _run(self) -> None:
        try:
            import objc
            from CoreFoundation import (
                CFRunLoopRunInMode,
                kCFRunLoopDefaultMode,
                kCFRunLoopRunFinished,
            )
        except Exception:
            # Not macOS (or no PyObjC): polling-only with plain sleeps.
            objc = None
            CFRunLoopRunInMode = None

        last_poll = 0.0
        try:
            while self._running.is_set():
                if objc is not None:
                    with objc.autorelease_pool():
                        # Enumerating running apps every loop iteration is
                        # wasteful; the poll cadence is soon enough to notice
                        # Notification Centre restarting.
                        if time.monotonic() - last_poll >= self._poll_interval:
                            self._ensure_observer()
                        result = CFRunLoopRunInMode(kCFRunLoopDefaultMode, 0.25, False)
                        if result == kCFRunLoopRunFinished:
                            # No run-loop sources (observer failed): avoid
                            # the busy-spin events.py warns about.
                            time.sleep(0.25)
                        self._maybe_scan(last_poll)
                        if time.monotonic() - last_poll >= self._poll_interval:
                            last_poll = time.monotonic()
                else:
                    self._maybe_scan(last_poll)
                    if time.monotonic() - last_poll >= self._poll_interval:
                        last_poll = time.monotonic()
                    time.sleep(0.25)
        finally:
            self._teardown_observer()

    def _maybe_scan(self, last_poll: float) -> None:
        if self._scan_requested.is_set() or (
            time.monotonic() - last_poll >= self._poll_interval
        ):
            self._scan_requested.clear()
            self.scan_now()
