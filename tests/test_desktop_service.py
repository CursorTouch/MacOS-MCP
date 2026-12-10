"""Tests for desktop/service.py module."""

import asyncio
import time

import pytest
from unittest.mock import AsyncMock, Mock, MagicMock, patch, call
from macos_mcp.desktop.service import Desktop
from macos_mcp.desktop.views import Dialog, Window, Status, DesktopState, Size
from macos_mcp.tree.views import BoundingBox, TreeState, Center
from macos_mcp.tree.service import Tree


@pytest.mark.unit
class TestDesktopScreenSize:
    """Tests for Desktop.get_screen_size method."""

    def test_get_screen_size(self, mocker):
        """Test getting screen size."""
        mocker.patch("macos_mcp.desktop.service.ax.GetScreenSize", return_value=(1920, 1080))
        desktop = Desktop()
        size = desktop.get_screen_size()
        assert isinstance(size, Size)
        assert size.width == 1920
        assert size.height == 1080

    def test_get_screen_size_retina(self, mocker):
        """Test getting screen size for Retina display."""
        mocker.patch("macos_mcp.desktop.service.ax.GetScreenSize", return_value=(2560, 1600))
        desktop = Desktop()
        size = desktop.get_screen_size()
        assert size.width == 2560
        assert size.height == 1600

    def test_get_display_for_active_window(self, mocker):
        """Select the display that contains the active window centre."""
        mocker.patch(
            "macos_mcp.desktop.service.ax.GetPerDisplayInfo",
            return_value=[
                {
                    "logical_left": -1680,
                    "logical_top": 0,
                    "logical_width": 1680,
                    "logical_height": 1050,
                    "scale": 1.0,
                },
                {
                    "logical_left": 0,
                    "logical_top": 0,
                    "logical_width": 1440,
                    "logical_height": 900,
                    "scale": 2.0,
                },
            ],
        )
        window = Window(
            name="Chrome",
            is_browser=True,
            status=Status.ACTIVE,
            bounding_box=BoundingBox(
                left=100, top=100, width=800, height=600, right=900, bottom=700
            ),
            pid=1,
            bundle_id="com.google.Chrome",
        )

        display = Desktop().get_display_for_window(window)

        assert display is not None
        assert display["scale"] == 2.0


@pytest.mark.unit
class TestDesktopAppManagement:
    """Tests for Desktop.app method."""

    def test_app_launch_success(self, mocker):
        """Test launching an application."""
        mock_launch = mocker.patch("macos_mcp.desktop.service.ax.LaunchApplication", return_value=True)
        desktop = Desktop()
        result = desktop.app(mode="launch", name="Safari")
        assert "Launched Safari" in result
        mock_launch.assert_called_once_with("Safari")

    def test_app_launch_failure(self, mocker):
        """Test failing to launch an application."""
        mocker.patch("macos_mcp.desktop.service.ax.LaunchApplication", return_value=False)
        desktop = Desktop()
        result = desktop.app(mode="launch", name="NonExistentApp")
        assert "Failed to launch" in result

    def test_app_launch_no_name(self):
        """Test launching without app name."""
        desktop = Desktop()
        result = desktop.app(mode="launch", name=None)
        assert "App name or bundle ID required" in result

    def test_app_switch_success(self, mocker):
        """Test switching to an application."""
        mock_app = MagicMock()
        mock_app.PID = 1234
        mocker.patch("macos_mcp.desktop.service.ax.GetRunningApplicationByName", return_value=mock_app)
        mock_activate = mocker.patch("macos_mcp.desktop.service.ax.ActivateApplication")
        desktop = Desktop()
        result = desktop.app(mode="switch", name="Safari")
        assert "Switched to Safari" in result
        mock_activate.assert_called_once_with(1234)

    def test_app_switch_by_bundle_id(self, mocker):
        """Test switching to application by bundle ID."""
        mocker.patch("macos_mcp.desktop.service.ax.GetRunningApplicationByName", return_value=None)
        mock_app = MagicMock()
        mock_app.PID = 5678
        mocker.patch("macos_mcp.desktop.service.ax.GetRunningApplicationByBundleId", return_value=mock_app)
        mock_activate = mocker.patch("macos_mcp.desktop.service.ax.ActivateApplication")
        desktop = Desktop()
        result = desktop.app(mode="switch", name="com.apple.Safari")
        assert "Switched to com.apple.Safari" in result
        mock_activate.assert_called_once_with(5678)

    def test_app_switch_not_found(self, mocker):
        """Test switching to non-existent application."""
        mocker.patch("macos_mcp.desktop.service.ax.GetRunningApplicationByName", return_value=None)
        mocker.patch("macos_mcp.desktop.service.ax.GetRunningApplicationByBundleId", return_value=None)
        desktop = Desktop()
        result = desktop.app(mode="switch", name="NonExistentApp")
        assert "not found" in result

    def test_app_unknown_mode(self):
        """Test unknown app mode."""
        desktop = Desktop()
        result = desktop.app(mode="unknown_mode")
        assert "Unknown mode" in result


@pytest.mark.unit
class TestDesktopInput:
    """Tests for Desktop input methods."""

    def test_click_left(self, mocker):
        """Test left click."""
        mock_click = mocker.patch("macos_mcp.desktop.service.ax.Click")
        desktop = Desktop()
        desktop.click((100, 200), button="left", clicks=1)
        mock_click.assert_called_once_with(100, 200)

    def test_click_double(self, mocker):
        """Test double click."""
        mock_double_click = mocker.patch("macos_mcp.desktop.service.ax.DoubleClick")
        desktop = Desktop()
        desktop.click((100, 200), button="left", clicks=2)
        mock_double_click.assert_called_once_with(100, 200)

    def test_click_right(self, mocker):
        """Test right click."""
        mock_right_click = mocker.patch("macos_mcp.desktop.service.ax.RightClick")
        desktop = Desktop()
        desktop.click((100, 200), button="right")
        mock_right_click.assert_called_once_with(100, 200)

    def test_click_middle(self, mocker):
        """Test middle click."""
        mock_middle_click = mocker.patch("macos_mcp.desktop.service.ax.MiddleClick")
        desktop = Desktop()
        desktop.click((100, 200), button="middle")
        mock_middle_click.assert_called_once_with(100, 200)

    def test_click_move_only(self, mocker):
        """Test move without click."""
        mock_move = mocker.patch("macos_mcp.desktop.service.ax.MoveTo")
        desktop = Desktop()
        desktop.click((100, 200), clicks=0)
        mock_move.assert_called_once_with(100, 200)

    def test_move(self, mocker):
        """Test moving mouse."""
        mock_move = mocker.patch("macos_mcp.desktop.service.ax.MoveTo")
        desktop = Desktop()
        desktop.move((300, 400))
        mock_move.assert_called_once_with(300, 400)

    def test_drag(self, mocker):
        """Test dragging mouse."""
        mocker.patch("macos_mcp.desktop.service.ax.GetCursorPos", return_value=(100, 200))
        mock_drag = mocker.patch("macos_mcp.desktop.service.ax.DragTo")
        desktop = Desktop()
        desktop.drag((300, 400))
        mock_drag.assert_called_once_with(100, 200, 300, 400)

    def test_shortcut(self, mocker):
        """Test keyboard shortcut."""
        mock_hotkey = mocker.patch("macos_mcp.desktop.service.ax.HotKey")
        desktop = Desktop()
        desktop.shortcut("command+c")
        mock_hotkey.assert_called_once_with("command", "c")

    def test_shortcut_multiple_keys(self, mocker):
        """Test keyboard shortcut with multiple keys."""
        mock_hotkey = mocker.patch("macos_mcp.desktop.service.ax.HotKey")
        desktop = Desktop()
        desktop.shortcut("command+shift+s")
        mock_hotkey.assert_called_once_with("command", "shift", "s")

    @pytest.mark.parametrize(
        "shortcut", ["", " ", "+c", "command+", "command++c", "command+ +c"]
    )
    def test_shortcut_rejects_empty_key_segments(self, mocker, shortcut):
        """Malformed separators must not reach HotKey as empty key names."""
        mock_hotkey = mocker.patch("macos_mcp.desktop.service.ax.HotKey")
        desktop = Desktop()

        with pytest.raises(ValueError, match="non-empty key names"):
            desktop.shortcut(shortcut)

        mock_hotkey.assert_not_called()


@pytest.mark.unit
class TestDesktopType:
    """Tests for Desktop.type method."""

    def test_type_text(self, mocker):
        """Test typing text."""
        mocker.patch("macos_mcp.desktop.service.ax.MoveTo")
        mocker.patch("macos_mcp.desktop.service.ax.Click")
        mock_type = mocker.patch("macos_mcp.desktop.service.ax.TypeText")
        mocker.patch("macos_mcp.desktop.service.time.sleep")
        desktop = Desktop()
        desktop.type((100, 200), "Hello World")
        mock_type.assert_called_once_with("Hello World")

    def test_type_with_clear(self, mocker):
        """Test typing with text cleared first."""
        mocker.patch("macos_mcp.desktop.service.ax.MoveTo")
        mocker.patch("macos_mcp.desktop.service.ax.Click")
        mock_hotkey = mocker.patch("macos_mcp.desktop.service.ax.HotKey")
        mock_type = mocker.patch("macos_mcp.desktop.service.ax.TypeText")
        mocker.patch("macos_mcp.desktop.service.time.sleep")
        desktop = Desktop()
        desktop.type((100, 200), "New Text", clear=True)
        # Should call HotKey for select all and delete
        assert mock_hotkey.call_count >= 2
        mock_type.assert_called_once_with("New Text")

    def test_type_with_caret_start(self, mocker):
        """Test typing with caret at start."""
        mocker.patch("macos_mcp.desktop.service.ax.MoveTo")
        mocker.patch("macos_mcp.desktop.service.ax.Click")
        mock_hotkey = mocker.patch("macos_mcp.desktop.service.ax.HotKey")
        mock_type = mocker.patch("macos_mcp.desktop.service.ax.TypeText")
        mocker.patch("macos_mcp.desktop.service.time.sleep")
        desktop = Desktop()
        desktop.type((100, 200), "Text", caret_position="start")
        mock_type.assert_called_once_with("Text")

    def test_type_with_enter(self, mocker):
        """Test typing with Enter key pressed."""
        mocker.patch("macos_mcp.desktop.service.ax.MoveTo")
        mocker.patch("macos_mcp.desktop.service.ax.Click")
        mock_type = mocker.patch("macos_mcp.desktop.service.ax.TypeText")
        mock_keypress = mocker.patch("macos_mcp.desktop.service.ax.KeyPress")
        mocker.patch("macos_mcp.desktop.service.time.sleep")
        desktop = Desktop()
        desktop.type((100, 200), "Text", press_enter=True)
        mock_type.assert_called_once_with("Text")
        mock_keypress.assert_called_once()


@pytest.mark.unit
class TestDesktopScroll:
    """Tests for Desktop.scroll method."""

    def test_scroll_vertical_down(self, mocker):
        """Test scrolling down."""
        mocker.patch("macos_mcp.desktop.service.ax.MoveTo")
        mock_wheel = mocker.patch("macos_mcp.desktop.service.ax.WheelDown")
        mocker.patch("macos_mcp.desktop.service.time.sleep")
        desktop = Desktop()
        result = desktop.scroll((100, 200), "vertical", "down", wheel_times=1)
        assert result is None
        mock_wheel.assert_called_once_with(1)

    def test_scroll_vertical_up(self, mocker):
        """Test scrolling up."""
        mocker.patch("macos_mcp.desktop.service.ax.MoveTo")
        mock_wheel = mocker.patch("macos_mcp.desktop.service.ax.WheelUp")
        mocker.patch("macos_mcp.desktop.service.time.sleep")
        desktop = Desktop()
        result = desktop.scroll((100, 200), "vertical", "up", wheel_times=1)
        assert result is None
        mock_wheel.assert_called_once_with(1)

    def test_scroll_horizontal_right(self, mocker):
        """Test scrolling right."""
        mocker.patch("macos_mcp.desktop.service.ax.MoveTo")
        mock_wheel = mocker.patch("macos_mcp.desktop.service.ax.WheelRight")
        mocker.patch("macos_mcp.desktop.service.time.sleep")
        desktop = Desktop()
        result = desktop.scroll((100, 200), "horizontal", "right")
        assert result is None
        mock_wheel.assert_called_once_with(1)

    def test_scroll_vertical_wrong_direction(self, mocker):
        """Test vertical scroll with wrong direction."""
        desktop = Desktop()
        result = desktop.scroll((100, 200), "vertical", "left")
        assert "Use direction 'up' or 'down'" in result

    def test_scroll_horizontal_wrong_direction(self, mocker):
        """Test horizontal scroll with wrong direction."""
        desktop = Desktop()
        result = desktop.scroll((100, 200), "horizontal", "up")
        assert "Use direction 'left' or 'right'" in result

    def test_scroll_multiple_times(self, mocker):
        """Test scrolling multiple times."""
        mocker.patch("macos_mcp.desktop.service.ax.MoveTo")
        mock_wheel = mocker.patch("macos_mcp.desktop.service.ax.WheelDown")
        mocker.patch("macos_mcp.desktop.service.time.sleep")
        desktop = Desktop()
        result = desktop.scroll((100, 200), "vertical", "down", wheel_times=3)
        assert result is None
        assert mock_wheel.call_count == 3

    def test_scroll_without_location(self, mocker):
        """Test scrolling at current position."""
        mock_wheel = mocker.patch("macos_mcp.desktop.service.ax.WheelDown")
        mocker.patch("macos_mcp.desktop.service.time.sleep")
        desktop = Desktop()
        result = desktop.scroll(None, "vertical", "down")
        assert result is None
        mock_wheel.assert_called_once_with(1)


@pytest.mark.unit
class TestDesktopUtility:
    """Tests for Desktop utility methods."""

    def test_wait(self, mocker):
        """Test wait method."""
        mock_sleep = mocker.patch("macos_mcp.desktop.service.time.sleep")
        desktop = Desktop()
        desktop.wait(5)
        mock_sleep.assert_called_once_with(5)

    def test_create_desktop_space_success(self, mocker):
        """Test create_desktop_space succeeds via AX path."""
        mock_create = mocker.patch(
            "macos_mcp.desktop.service.ax.CreateDesktopSpace",
            return_value=(True, "Created new desktop space."),
        )
        desktop = Desktop()
        result = desktop.create_desktop_space(open_delay=0.5, close_after=True)
        assert result == "Created new desktop space."
        mock_create.assert_called_once_with(
            open_delay=0.5,
            close_after=True,
        )

    def test_create_desktop_space_failure(self, mocker):
        """Test create_desktop_space surfaces failure messages."""
        mocker.patch(
            "macos_mcp.desktop.service.ax.CreateDesktopSpace",
            return_value=(False, "Could not find add desktop button"),
        )
        desktop = Desktop()
        result = desktop.create_desktop_space()
        assert result.startswith("Failed:")
        assert "Could not find add desktop button" in result

    def test_execute_command_shell(self, mocker):
        """Test executing shell command."""
        mock_exec = mocker.patch("macos_mcp.desktop.service.ax.ExecuteCommand", return_value=("output", 0))
        desktop = Desktop()
        result = desktop.execute_command("ls -la", mode="shell")
        assert result == ("output", 0)

    def test_execute_command_osascript(self, mocker):
        """Test executing osascript command."""
        mock_exec = mocker.patch("macos_mcp.desktop.service.ax.ExecuteCommand", return_value=("result", 0))
        desktop = Desktop()
        result = desktop.execute_command("get version", mode="osascript", timeout=5)
        assert result == ("result", 0)


@pytest.mark.unit
class TestDesktopNotify:
    """Tests for Desktop.notify method."""

    def test_notify_simple(self, mocker):
        """Test sending simple notification."""
        mocker.patch("subprocess.run", return_value=MagicMock(returncode=0))
        desktop = Desktop()
        result = desktop.notify("Test Message", title="Test Title")
        assert "Notification sent" in result

    def test_notify_with_subtitle(self, mocker):
        """Test sending notification with subtitle."""
        mock_run = mocker.patch("subprocess.run", return_value=MagicMock(returncode=0))
        desktop = Desktop()
        result = desktop.notify("Message", title="Title", subtitle="Subtitle")
        assert "Notification sent" in result
        # Verify osascript was called with subtitle
        call_args = mock_run.call_args[0][0]
        assert "subtitle" in call_args[2]

    def test_notify_failed(self, mocker):
        """Test when notification fails."""
        mocker.patch("subprocess.run", return_value=MagicMock(returncode=1, stderr="Error message"))
        desktop = Desktop()
        result = desktop.notify("Message")
        assert "Failed to send notification" in result

    def test_notify_non_ascii(self, mocker):
        """Non-ASCII text must be emitted as raw UTF-8, not \\uXXXX escapes,
        since AppleScript string literals don't support unicode escapes."""
        mock_run = mocker.patch("subprocess.run", return_value=MagicMock(returncode=0))
        desktop = Desktop()
        result = desktop.notify("通知测试", title="タイトル")
        assert "Notification sent" in result
        call_args = mock_run.call_args[0][0]
        script = call_args[2]
        assert "通知测试" in script
        assert "タイトル" in script
        assert "\\u" not in script


@pytest.mark.unit
class TestDesktopScrape:
    """Tests for Desktop.scrape method."""

    def test_scrape_success(self, mocker):
        """Test scraping URL successfully."""
        mock_response = MagicMock()
        mock_response.text = "<html>Test content</html>"
        mocker.patch("macos_mcp.desktop.service.requests.get", return_value=mock_response)
        desktop = Desktop()
        result = desktop.scrape("https://example.com")
        assert "Test content" in result

    def test_scrape_connection_error(self, mocker):
        """Test scraping with connection error."""
        mocker.patch(
            "macos_mcp.desktop.service.requests.get",
            side_effect=Exception("Connection refused"),
        )
        desktop = Desktop()
        result = desktop.scrape("https://example.com")
        assert "Connection refused" in result

    def test_scrape_timeout(self, mocker):
        """Test scraping with timeout."""
        mocker.patch(
            "macos_mcp.desktop.service.requests.get",
            side_effect=TimeoutError("Request timeout"),
        )
        desktop = Desktop()
        result = desktop.scrape("https://example.com")
        assert "timeout" in result.lower()


@pytest.mark.unit
class TestDesktopAsyncAPI:
    """Tests for the async_* mirror of the sync Desktop API.

    Every async_* method must accept the same arguments and produce the same
    result as its sync counterpart, without blocking the event loop.
    """

    async def test_async_app_launch(self, mocker):
        """async_app delegates to the sync app implementation."""
        mock_launch = mocker.patch(
            "macos_mcp.desktop.service.ax.LaunchApplication", return_value=True
        )
        desktop = Desktop()
        result = await desktop.async_app(mode="launch", name="Safari")
        assert "Launched Safari" in result
        mock_launch.assert_called_once_with("Safari")

    async def test_async_app_unknown_mode(self):
        """Error strings are surfaced unchanged through the async wrapper."""
        desktop = Desktop()
        result = await desktop.async_app(mode="unknown_mode")
        assert "Unknown mode" in result

    async def test_async_click(self, mocker):
        """async_click forwards button and click count."""
        mock_click = mocker.patch("macos_mcp.desktop.service.ax.Click")
        desktop = Desktop()
        await desktop.async_click((100, 200), button="left", clicks=1)
        mock_click.assert_called_once_with(100, 200)

    async def test_async_move(self, mocker):
        mock_move = mocker.patch("macos_mcp.desktop.service.ax.MoveTo")
        desktop = Desktop()
        await desktop.async_move((300, 400))
        mock_move.assert_called_once_with(300, 400)

    async def test_async_drag(self, mocker):
        mocker.patch(
            "macos_mcp.desktop.service.ax.GetCursorPos", return_value=(100, 200)
        )
        mock_drag = mocker.patch("macos_mcp.desktop.service.ax.DragTo")
        desktop = Desktop()
        await desktop.async_drag((300, 400))
        mock_drag.assert_called_once_with(100, 200, 300, 400)

    async def test_async_shortcut(self, mocker):
        mock_hotkey = mocker.patch("macos_mcp.desktop.service.ax.HotKey")
        desktop = Desktop()
        await desktop.async_shortcut("command+shift+s")
        mock_hotkey.assert_called_once_with("command", "shift", "s")

    async def test_async_type(self, mocker):
        mocker.patch("macos_mcp.desktop.service.ax.MoveTo")
        mocker.patch("macos_mcp.desktop.service.ax.Click")
        mock_type = mocker.patch("macos_mcp.desktop.service.ax.TypeText")
        mocker.patch("macos_mcp.desktop.service.time.sleep")
        desktop = Desktop()
        await desktop.async_type((100, 200), "Hello World")
        mock_type.assert_called_once_with("Hello World")

    async def test_async_scroll(self, mocker):
        mocker.patch("macos_mcp.desktop.service.ax.MoveTo")
        mock_wheel = mocker.patch("macos_mcp.desktop.service.ax.WheelDown")
        mocker.patch("macos_mcp.desktop.service.time.sleep")
        desktop = Desktop()
        result = await desktop.async_scroll((100, 200), "vertical", "down", wheel_times=2)
        assert result is None
        assert mock_wheel.call_count == 2

    async def test_async_scroll_wrong_direction(self, mocker):
        """Validation messages are returned, not raised, through the wrapper."""
        desktop = Desktop()
        result = await desktop.async_scroll((100, 200), "vertical", "left")
        assert "Use direction 'up' or 'down'" in result

    async def test_async_wait_uses_asyncio_sleep(self, mocker):
        """async_wait must not block the loop with time.sleep."""
        mock_time_sleep = mocker.patch("macos_mcp.desktop.service.time.sleep")
        mock_async_sleep = mocker.patch(
            "macos_mcp.desktop.service.asyncio.sleep", new_callable=AsyncMock
        )
        desktop = Desktop()
        await desktop.async_wait(5)
        mock_async_sleep.assert_awaited_once_with(5)
        mock_time_sleep.assert_not_called()

    async def test_async_execute_command_uses_async_subprocess(self, mocker):
        """async_execute_command must use the native asyncio subprocess path."""
        mock_sync_exec = mocker.patch("macos_mcp.desktop.service.ax.ExecuteCommand")
        mock_async_exec = mocker.patch(
            "macos_mcp.desktop.service.ax.AsyncExecuteCommand",
            new_callable=AsyncMock,
            return_value=("output", 0),
        )
        desktop = Desktop()
        result = await desktop.async_execute_command("ls -la", mode="shell")
        assert result == ("output", 0)
        mock_async_exec.assert_awaited_once_with("ls -la", mode="shell", timeout=10)
        mock_sync_exec.assert_not_called()

    async def test_async_notify(self, mocker):
        mocker.patch("subprocess.run", return_value=MagicMock(returncode=0))
        desktop = Desktop()
        result = await desktop.async_notify("Test Message", title="Test Title")
        assert "Notification sent" in result

    async def test_async_scrape(self, mocker):
        mock_response = MagicMock()
        mock_response.text = "<html>Test content</html>"
        mocker.patch(
            "macos_mcp.desktop.service.requests.get", return_value=mock_response
        )
        desktop = Desktop()
        result = await desktop.async_scrape("https://example.com")
        assert "Test content" in result

    async def test_async_create_desktop_space(self, mocker):
        mock_create = mocker.patch(
            "macos_mcp.desktop.service.ax.CreateDesktopSpace",
            return_value=(True, "Created new desktop space."),
        )
        desktop = Desktop()
        result = await desktop.async_create_desktop_space(
            open_delay=0.5, close_after=True
        )
        assert result == "Created new desktop space."
        mock_create.assert_called_once_with(open_delay=0.5, close_after=True)

    async def test_async_get_state(self, mocker):
        """async_get_state returns the same DesktopState the sync method builds."""
        desktop = Desktop()
        sentinel = object()
        mock_get_state = mocker.patch.object(
            Desktop, "get_state", return_value=sentinel
        )
        result = await desktop.async_get_state(use_vision=False, scale=1.0)
        assert result is sentinel
        mock_get_state.assert_called_once_with(False, False, 1.0)

    async def test_async_get_state_drains_worker_autorelease_pool(self, mocker):
        """PyObjC work offloaded with to_thread must drain a worker-local pool."""
        pool = mocker.patch("macos_mcp.desktop.service.objc.autorelease_pool")
        pool_context = MagicMock()
        pool.return_value = pool_context
        mocker.patch.object(Desktop, "get_state", return_value=object())

        await Desktop().async_get_state(use_vision=False, scale=1.0)

        pool.assert_called_once_with()
        pool_context.__enter__.assert_called_once_with()
        pool_context.__exit__.assert_called_once()

    def test_get_windows_drains_threadpool_autorelease_pool(self, mocker):
        """Per-app window probes must drain a pool on executor worker threads."""
        app = MagicMock()
        app.BundleIdentifier = "com.example.app"
        app.Name = "Example"
        app.PID = 123
        app.Status = Status.WINDOWLESS.value
        mocker.patch(
            "macos_mcp.desktop.service.ax.GetRunningApplications",
            return_value=[app],
        )
        mocker.patch("macos_mcp.desktop.service.ax.GetDialogs", return_value=[])
        pool = mocker.patch("macos_mcp.desktop.service.objc.autorelease_pool")
        pool_context = MagicMock()
        pool.return_value = pool_context

        windows = Desktop().get_windows()

        assert len(windows) == 1
        pool.assert_called_once_with()
        pool_context.__enter__.assert_called_once_with()
        pool_context.__exit__.assert_called_once()

    def test_get_windows_lists_background_app_only_while_its_dialog_is_up(
        self, mocker
    ):
        """Docker Desktop is an accessory app, so it is normally absent from the
        list; its restart alert makes it appear, named after the alert."""
        regular = MagicMock()
        regular.BundleIdentifier = "com.example.app"
        regular.Name = "Example"
        regular.PID = 123
        regular.Status = Status.WINDOWLESS.value

        docker = MagicMock()
        docker.BundleIdentifier = "com.electron.dockerdesktop"
        docker.Name = "Docker Desktop"
        docker.PID = 456
        docker.Status = Status.VISIBLE.value
        docker.MainWindow = None

        dialog = MagicMock()
        dialog.app = docker
        dialog.title = "Restart Docker Desktop"
        dialog.reachable = True

        mocker.patch(
            "macos_mcp.desktop.service.ax.GetRunningApplications",
            return_value=[regular],
        )
        mocker.patch("macos_mcp.desktop.service.ax.GetDialogs", return_value=[dialog])

        windows = Desktop().get_windows()

        assert [(w.name, w.dialog) for w in windows] == [
            ("Example", None),
            ("Docker Desktop", Dialog(title="Restart Docker Desktop", reachable=True)),
        ]

    def test_get_windows_lists_finder_only_while_its_dialog_is_up(self, mocker):
        """Finder is excluded as noise, except when it is asking the user
        something -- and then the list says whether the dialog is reachable."""
        finder = MagicMock()
        finder.BundleIdentifier = "com.apple.finder"
        finder.Name = "Finder"
        finder.PID = 597
        finder.Status = Status.VISIBLE.value
        finder.MainWindow = None

        dialog = MagicMock()
        dialog.app = finder
        dialog.title = "Empty Bin"
        dialog.reachable = False

        mocker.patch(
            "macos_mcp.desktop.service.ax.GetRunningApplications", return_value=[finder]
        )
        get_dialogs = mocker.patch("macos_mcp.desktop.service.ax.GetDialogs")

        get_dialogs.return_value = []
        assert Desktop().get_windows() == []

        get_dialogs.return_value = [dialog]
        windows = Desktop().get_windows()
        assert [w.dialog for w in windows] == [Dialog(title="Empty Bin", reachable=False)]
        assert "behind other windows" in windows[0].to_string()
    async def test_async_methods_do_not_block_the_event_loop(self, mocker):
        """A slow sync call must leave the loop free to run other tasks.

        The ticker finishes after ~0.05s and the click after ~0.2s, so the
        ticker can only complete first if the click ran off the event loop.
        """
        order = []

        def slow_click(x, y):
            time.sleep(0.2)
            order.append("click")

        mocker.patch("macos_mcp.desktop.service.ax.Click", side_effect=slow_click)
        desktop = Desktop()

        async def ticker():
            for _ in range(5):
                await asyncio.sleep(0.01)
            order.append("ticker")

        await asyncio.gather(desktop.async_click((1, 2)), ticker())
        assert order == ["ticker", "click"], "event loop was blocked during async_click"


# A 2x built-in display at the origin and a 2x external display placed
# above it. Only the built-in display is present in the captured image.
_STACKED_DISPLAYS = (
    {
        "logical_left": 0.0,
        "logical_top": 0.0,
        "logical_width": 1512.0,
        "logical_height": 982.0,
        "pixel_width": 3024,
        "pixel_height": 1964,
        "scale": 2.0,
    },
    {
        "logical_left": 0.0,
        "logical_top": -1440.0,
        "logical_width": 2560.0,
        "logical_height": 1440.0,
        "pixel_width": 5120,
        "pixel_height": 2880,
        "scale": 2.0,
    },
)


@pytest.mark.unit
class TestDesktopAnnotatedScreenshot:
    """Tests for Desktop.get_annotated_screenshot with multi-display layouts."""

    @staticmethod
    def _node(left, top, right, bottom):
        from macos_mcp.tree.views import TreeElementNode

        box = BoundingBox(
            left=left,
            top=top,
            right=right,
            bottom=bottom,
            width=right - left,
            height=bottom - top,
        )
        return TreeElementNode(bounding_box=box, center=box.get_center(), name="item")

    @pytest.fixture
    def annotate(self, mocker):
        from PIL import Image

        mocker.patch(
            "macos_mcp.desktop.service.ax.GetPerDisplayInfo",
            return_value=[dict(d) for d in _STACKED_DISPLAYS],
        )
        desktop = Desktop()
        image = Image.new("RGB", (3024, 1964), color=(0, 0, 0))

        def _annotate(nodes):
            return desktop.get_annotated_screenshot(
                nodes=nodes, image=image.copy()
            ).tobytes()

        return _annotate

    def test_element_spanning_off_screen_area_is_skipped(self, annotate):
        """A menu-bar item hidden far off-screen (e.g. by Ice) must not raise."""
        # Previously the two corners were mapped through different coordinate
        # systems, producing y1 > y0 and a ValueError from ImageDraw.rectangle.
        assert annotate([self._node(-4144, 4, 858, 28)]) == annotate([])

    def test_element_on_display_missing_from_capture_is_skipped(self, annotate):
        """Elements on a display missing from the capture are not drawn."""
        assert annotate([self._node(100, -1000, 300, -950)]) == annotate([])

    def test_element_on_captured_display_is_annotated(self, annotate):
        """Visible elements are still annotated."""
        assert annotate([self._node(100, 100, 300, 150)]) != annotate([])

    def test_element_partially_outside_image_is_clipped(self, annotate):
        """An element running past the display edge is clipped, not dropped."""
        assert annotate([self._node(1400, 900, 1600, 960)]) != annotate([])
