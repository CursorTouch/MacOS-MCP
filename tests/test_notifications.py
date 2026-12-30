"""Notification Centre parsing, buffering and watcher behaviour.

The parser and buffer are platform-independent (plain node dicts in,
structured dicts out), so these run anywhere; the live AX scan is faked.
"""

import threading
import time

import pytest

from macos_mcp.notifications.service import (
    NotificationBuffer,
    NotificationWatcher,
    notification_key,
    parse_notification,
    parse_notifications,
)


def text(value):
    return {"role": "AXStaticText", "value": value, "children": []}


def button(title):
    return {"role": "AXButton", "title": title, "children": []}


def banner(texts, subrole="AXNotificationCenterBanner", buttons=(), **extra):
    node = {
        "role": "AXGroup",
        "subrole": subrole,
        "children": [text(t) for t in texts] + [button(b) for b in buttons],
    }
    node.update(extra)
    return node


def window(*children):
    return {
        "role": "AXWindow",
        "subrole": "AXSystemDialog",
        "children": list(children),
    }


# -- parsing ---------------------------------------------------------------


def test_banner_with_app_title_body_and_time():
    node = banner(["Messages", "Alice", "Lunch at 1?", "now"])
    parsed = parse_notification(node)
    assert parsed["app"] == "Messages"
    assert parsed["title"] == "Alice"
    assert parsed["body"] == "Lunch at 1?"
    assert parsed["time"] == "now"
    assert parsed["texts"] == ["Messages", "Alice", "Lunch at 1?", "now"]


def test_banner_time_label_anywhere_is_extracted():
    parsed = parse_notification(banner(["Mail", "5m ago", "Subject", "Preview"]))
    assert parsed["time"] == "5m ago"
    assert parsed["app"] == "Mail"
    assert parsed["title"] == "Subject"
    assert parsed["body"] == "Preview"


def test_two_texts_map_to_title_and_body():
    parsed = parse_notification(banner(["Build finished", "All tests passed"]))
    assert parsed["app"] is None
    assert parsed["title"] == "Build finished"
    assert parsed["body"] == "All tests passed"


def test_single_text_maps_to_title():
    parsed = parse_notification(banner(["Reminder"]))
    assert parsed["title"] == "Reminder"
    assert parsed["body"] is None


def test_multiline_body_joined():
    parsed = parse_notification(banner(["App", "Title", "line one", "line two"]))
    assert parsed["body"] == "line one\nline two"


def test_buttons_and_ax_actions_collected():
    node = banner(
        ["Calendar", "Standup", "in 10 minutes"],
        buttons=["Snooze", "Dismiss"],
        actions=["AXPress", "AXShowMenu"],
    )
    parsed = parse_notification(node)
    assert parsed["actions"] == ["Snooze", "Dismiss", "AXPress", "AXShowMenu"]


def test_banner_title_used_when_no_static_texts():
    parsed = parse_notification(banner([], title="TensorBot (#model-updates)"))
    assert parsed["title"] == "TensorBot (#model-updates)"


def test_empty_banner_is_none():
    assert parse_notification(banner([])) is None
    assert parse_notification(banner(["", "  "])) is None


def test_nested_texts_and_duplicate_texts():
    node = banner([])
    node["children"] = [
        {"role": "AXGroup", "children": [text("App"), text("Title")]},
        text("Title"),
        text("Body"),
    ]
    parsed = parse_notification(node)
    assert parsed["texts"] == ["App", "Title", "Body"]


def test_parse_notifications_finds_banners_and_stacks_in_panel():
    tree = window(
        banner(["Messages", "Alice", "hi", "now"]),
        banner(
            [],
            subrole="AXNotificationCenterBannerStack",
            children=[
                banner(["Mail", "One", "first"]),
                banner(["Mail", "Two", "second"]),
            ],
        ),
        {"role": "AXGroup", "children": [text("not a notification")]},
    )
    parsed = parse_notifications(tree)
    titles = [p["title"] for p in parsed]
    assert titles == ["Alice", "One", "Two"]


def test_parse_notifications_tolerates_garbage():
    assert parse_notifications(None) == []
    assert parse_notifications({}) == []
    assert parse_notifications({"children": [None, {"role": "AXGroup"}]}) == []


def test_key_ignores_time_label():
    a = {"app": "Mail", "title": "Hi", "body": "there", "time": "now"}
    b = {**a, "time": "5m ago"}
    assert notification_key(a) == notification_key(b)


# -- buffer ------------------------------------------------------------------


def note(title, **extra):
    return {"app": "App", "title": title, "body": "body", "time": "now", **extra}


def test_buffer_assigns_seq_and_cursor():
    buf = NotificationBuffer()
    added = buf.add([note("one"), note("two")], now=1000.0)
    assert [e["seq"] for e in added] == [1, 2]
    assert buf.cursor == 2
    entries, cursor = buf.since(1)
    assert [e["title"] for e in entries] == ["two"]
    assert cursor == 2
    assert buf.since(2)[0] == []


def test_buffer_dedupes_within_window_then_allows_repeat():
    buf = NotificationBuffer(dedupe_window=600)
    assert len(buf.add([note("same")], now=1000.0)) == 1
    # Same banner re-scanned, time label changed: still one entry. The
    # re-sighting refreshes the window, so a notification that stays
    # visible in the panel is never re-recorded.
    assert buf.add([note("same", time="5m ago")], now=1100.0) == []
    assert buf.add([note("same", time="9m ago")], now=1601.0) == []
    # A genuine repeat after the window since it was last seen records again.
    assert len(buf.add([note("same")], now=1601.0 + 601)) == 1


def test_buffer_seed_marks_seen_without_recording():
    buf = NotificationBuffer(dedupe_window=600)
    assert buf.seed([note("old one"), note("old two")], now=1000.0) == 2
    # No entries, cursor untouched: wait/since see nothing.
    assert buf.cursor == 0
    assert buf.since(0) == ([], 0)
    assert buf.wait_since(0, timeout=0) == ([], 0)
    # The seeded backlog re-scanned later is not recorded, even once the
    # original seeding would have aged out of the dedupe window (each
    # re-sighting refreshes it).
    assert buf.add([note("old one")], now=1100.0) == []
    assert buf.add([note("old one")], now=1699.0) == []
    assert buf.cursor == 0
    # A genuinely new notification records normally, and an identical
    # repeat of a seeded one records after the window since last seen.
    added = buf.add([note("fresh")], now=1699.0)
    assert [e["seq"] for e in added] == [1]
    assert len(buf.add([note("old two")], now=1000.0 + 601)) == 1


def test_buffer_is_bounded():
    buf = NotificationBuffer(maxlen=3)
    for i in range(5):
        buf.add([note(f"n{i}")], now=1000.0 + i)
    entries, cursor = buf.since(0)
    assert [e["title"] for e in entries] == ["n2", "n3", "n4"]
    assert cursor == 5


def test_wait_since_returns_immediately_when_present():
    buf = NotificationBuffer()
    buf.add([note("here")], now=1000.0)
    entries, _ = buf.wait_since(0, timeout=0)
    assert [e["title"] for e in entries] == ["here"]


def test_wait_since_times_out_empty():
    buf = NotificationBuffer()
    start = time.monotonic()
    entries, cursor = buf.wait_since(0, timeout=0.2)
    assert entries == []
    assert cursor == 0
    assert time.monotonic() - start >= 0.2


def test_wait_since_wakes_on_add():
    buf = NotificationBuffer()
    threading.Timer(0.1, lambda: buf.add([note("late")])).start()
    entries, cursor = buf.wait_since(0, timeout=5)
    assert [e["title"] for e in entries] == ["late"]
    assert cursor == 1


# -- watcher (fake scan, no macOS) -------------------------------------------


def test_watcher_first_scan_seeds_backlog_but_still_lists_it():
    visible = [note("backlog one"), note("backlog two")]
    watcher = NotificationWatcher(scan=lambda: list(visible))
    # Listing still shows everything currently visible...
    assert [n["title"] for n in watcher.scan_now()] == [
        "backlog one",
        "backlog two",
    ]
    # ...but the backlog is history, not news: nothing is recorded.
    assert watcher.buffer.cursor == 0
    assert watcher.buffer.wait_since(0, timeout=0) == ([], 0)
    # Re-scanning the same backlog records nothing either.
    watcher.scan_now()
    assert watcher.buffer.since(0) == ([], 0)
    # A notification arriving after seeding is recorded and returned.
    visible.append(note("fresh"))
    watcher.scan_now()
    entries, cursor = watcher.buffer.since(0)
    assert [e["title"] for e in entries] == ["fresh"]
    assert cursor == 1


def test_watcher_scan_failure_is_swallowed():
    def boom():
        raise RuntimeError("no AX permission")

    watcher = NotificationWatcher(scan=boom)
    assert watcher.scan_now() == []


def test_watcher_start_seeds_backlog_then_wait_returns_only_new():
    visible = [note(f"old {i}") for i in range(5)]
    watcher = NotificationWatcher(scan=lambda: list(visible), poll_interval=0.05)
    watcher.start()
    try:
        # Startup backlog must not flood the first wait.
        assert watcher.buffer.wait_since(0, timeout=0.2) == ([], 0)
        visible.append(note("just arrived"))
        entries, cursor = watcher.buffer.wait_since(0, timeout=5)
        assert [e["title"] for e in entries] == ["just arrived"]
        assert cursor == 1
        # Listing still shows the whole visible set, backlog included.
        assert len(watcher.scan_now()) == 6
    finally:
        watcher.stop()


def test_watcher_failed_seed_scan_retries_on_next_scan():
    # No Accessibility permission at startup: the seed scan fails, so the
    # first successful scan must seed rather than record the backlog.
    state = {"fail": True}
    visible = [note("backlog")]

    def scan():
        if state["fail"]:
            raise RuntimeError("no AX permission")
        return list(visible)

    watcher = NotificationWatcher(scan=scan, poll_interval=0.05)
    watcher.start()
    try:
        state["fail"] = False
        # Polling now succeeds and seeds; backlog is not recorded.
        deadline = time.monotonic() + 5
        while watcher._needs_seed and time.monotonic() < deadline:
            time.sleep(0.02)
        assert not watcher._needs_seed
        assert watcher.buffer.since(0) == ([], 0)
        visible.append(note("fresh"))
        entries, _ = watcher.buffer.wait_since(0, timeout=5)
        assert [e["title"] for e in entries] == ["fresh"]
    finally:
        watcher.stop()


def test_watcher_restart_reseeds():
    visible = [note("before")]
    watcher = NotificationWatcher(scan=lambda: list(visible), poll_interval=0.05)
    watcher.start()
    watcher.stop()
    # Arrived while stopped: history by restart time, not news.
    visible.append(note("while stopped"))
    watcher.start()
    try:
        assert watcher.buffer.wait_since(0, timeout=0.2) == ([], 0)
        visible.append(note("after restart"))
        entries, _ = watcher.buffer.wait_since(0, timeout=5)
        assert [e["title"] for e in entries] == ["after restart"]
    finally:
        watcher.stop()


def test_watcher_polling_captures_without_observer():
    # On non-macOS the watcher thread polls; a banner that appears and
    # disappears between tool calls still lands in the buffer.
    visible = []
    watcher = NotificationWatcher(scan=lambda: list(visible), poll_interval=0.05)
    watcher.start()
    try:
        visible.append(note("transient"))
        entries, _ = watcher.buffer.wait_since(0, timeout=5)
        assert [e["title"] for e in entries] == ["transient"]
        visible.clear()
    finally:
        watcher.stop()
    assert not watcher.is_running


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
