"""Tool allowlist (MACOS_MCP_ENABLED_TOOLS / tools.enabled) behaviour.

The parsing and removal logic is platform-independent, so these run
anywhere; the registry check reads __main__.py as text rather than
importing it (which needs macOS frameworks).
"""

import importlib.util
import re
import sys
from pathlib import Path

import pytest

# Load config.py directly: importing the infrastructure package pulls in
# analytics/fastmcp, which these pure-logic tests do not need.
_spec = importlib.util.spec_from_file_location(
    "macos_mcp_config",
    Path(__file__).parent.parent
    / "src"
    / "macos_mcp"
    / "infrastructure"
    / "config.py",
)
_config = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = _config
_spec.loader.exec_module(_config)

load_config = _config.load_config
parse_enabled_tools = _config.parse_enabled_tools
resolve_tool_removals = _config.resolve_tool_removals
write_config = _config.write_config
MacOSMCPConfig = _config.MacOSMCPConfig

REGISTERED = ["App", "Shell", "Snapshot", "list_notifications", "wait_for_notification"]


# -- parsing ---------------------------------------------------------------


def test_unset_means_all_tools():
    assert parse_enabled_tools(None) is None


def test_parses_comma_separated_names():
    assert parse_enabled_tools("list_notifications,wait_for_notification") == [
        "list_notifications",
        "wait_for_notification",
    ]


def test_strips_whitespace_and_dedupes():
    assert parse_enabled_tools(" Shell , App ,Shell,") == ["Shell", "App"]


@pytest.mark.parametrize("raw", ["", " ", ",", " , "])
def test_empty_allowlist_is_an_error(raw):
    with pytest.raises(ValueError, match="empty"):
        parse_enabled_tools(raw)


# -- removal resolution ------------------------------------------------------


def test_no_allowlist_no_exclusions_removes_nothing():
    removals, unknown = resolve_tool_removals(REGISTERED, None, [])
    assert removals == []
    assert unknown == []


def test_allowlist_removes_everything_else():
    removals, unknown = resolve_tool_removals(
        REGISTERED, ["list_notifications", "wait_for_notification"], []
    )
    assert removals == ["App", "Shell", "Snapshot"]
    assert unknown == []


def test_exclude_still_works_without_allowlist():
    removals, unknown = resolve_tool_removals(REGISTERED, None, ["Shell"])
    assert removals == ["Shell"]
    assert unknown == []


def test_unknown_allowlisted_tool_is_an_error():
    with pytest.raises(ValueError, match="Unknown tool.*list_notification[^s]"):
        resolve_tool_removals(REGISTERED, ["list_notification"], [])


def test_unknown_excluded_tool_only_warns():
    removals, unknown = resolve_tool_removals(REGISTERED, None, ["Nope"])
    assert removals == []
    assert unknown == ["Nope"]


def test_enabled_and_excluded_overlap_is_an_error():
    with pytest.raises(ValueError, match="both enabled and excluded"):
        resolve_tool_removals(REGISTERED, ["Shell"], ["Shell"])


# -- config file -------------------------------------------------------------


def test_config_file_enabled_tools(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text('[tools]\nenabled = ["list_notifications", "wait_for_notification"]\n')
    cfg = load_config(path)
    assert cfg.tools.enabled == ["list_notifications", "wait_for_notification"]


def test_config_file_empty_enabled_is_an_error(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text("[tools]\nenabled = []\n")
    with pytest.raises(ValueError, match="empty"):
        load_config(path)


def test_write_config_round_trips_enabled_and_exclude(tmp_path):
    cfg = MacOSMCPConfig()
    cfg.tools.enabled = ["list_notifications", "wait_for_notification"]
    path = tmp_path / "config.toml"
    write_config(cfg, path)
    assert load_config(path).tools.enabled == cfg.tools.enabled


# -- registry stays in sync with the decorators ------------------------------


def test_all_tool_names_matches_registered_tools():
    source = (
        Path(__file__).parent.parent / "src" / "macos_mcp" / "__main__.py"
    ).read_text(encoding="utf-8")
    decorated = re.findall(r'@mcp\.tool\(\s*\n\s*name="([^"]+)"', source)
    block = re.search(r"ALL_TOOL_NAMES = \((.*?)\)", source, re.DOTALL).group(1)
    listed = re.findall(r'"([^"]+)"', block)
    assert listed == decorated
