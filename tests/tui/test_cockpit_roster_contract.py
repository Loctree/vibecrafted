"""PR 3 contract tests for CockpitRosterStore (x9bus rooms, bindings, leases, vc-frame sessions)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SHELL = ROOT / "vibecrafted-app/shell-agent"
APP = SHELL / "app/Vibecrafted"
COMMAND_DECK = APP / "CommandDeck"


def test_cockpit_roster_source_invariants() -> None:
    """CockpitRosterStore must stay off-MainActor for IO/subprocesses and reuse NativeInstallerProcess."""
    contract = COMMAND_DECK / "CockpitRosterContract.swift"
    store = COMMAND_DECK / "CockpitRosterStore.swift"
    assert contract.is_file(), "Missing CockpitRosterContract.swift"
    assert store.is_file(), "Missing CockpitRosterStore.swift"

    contract_src = contract.read_text(encoding="utf-8")
    assert "protocol CockpitRosterProviding: AnyObject" in contract_src
    assert "func selectFrameSession(_ name: String)" in contract_src

    store_src = store.read_text(encoding="utf-8")
    assert "final class CockpitRosterStore: CockpitRosterProviding" in store_src
    assert "NativeInstallerProcess.run" in store_src
    assert "waitUntilExit" not in store_src
    assert "WKWebView(" not in store_src
    assert "WKScriptMessageHandler" not in store_src


def _compile_roster_harness(tmp_path: Path) -> Path:
    if sys.platform != "darwin":
        pytest.skip("macOS 14+ native Swift roster contract harness")
    compiler = shutil.which("swiftc")
    if not compiler:
        pytest.skip("swiftc is unavailable")
    binary = tmp_path / "cockpit-roster-contract"
    target = "arm64" if os.uname().machine == "arm64" else "x86_64"
    sources = sorted(COMMAND_DECK.glob("*.swift")) + [
        APP / "ServerMenuPolicy.swift",
        APP / "NativeInstallerProcess.swift",
        APP / "LifecycleLog.swift",
        APP / "Views/MainWindowController.swift",
        SHELL / "tests/CockpitRosterStoreTests.swift",
    ]
    subprocess.run(
        [
            compiler,
            "-swift-version",
            "6",
            "-target",
            f"{target}-apple-macosx14.0",
            *map(str, sources),
            "-o",
            str(binary),
        ],
        check=True,
        timeout=180,
    )
    return binary


def test_cockpit_roster_store_reads_live_x9bus_and_frame_fixtures(
    tmp_path: Path,
) -> None:
    """Compile and run CockpitRosterStoreTests against realistic x9bus/vc-frame fixtures."""
    binary = _compile_roster_harness(tmp_path)

    bridge = tmp_path / "agent-bridge"
    (bridge / "leases").mkdir(parents=True)
    (bridge / "buses").mkdir(parents=True)
    (bridge / "rooms/others/leases").mkdir(parents=True)
    (bridge / "rooms/others/buses").mkdir(parents=True)

    # Local bindings (channels 2, 4, 6)
    (bridge / "vc.agent-audience-binding.v1.json").write_text(
        json.dumps(
            {
                "schema": "vc.agent-audience-binding.v1",
                "bindings": {
                    "6": {
                        "audience": "staś",
                        "bus": str(bridge / "buses/channel-6.jsonl"),
                        "display_name": "Staś",
                        "provider": "agy",
                        "provider_session_id": "sess-stas",
                    },
                    "4": {
                        "audience": "patryk",
                        "bus": str(bridge / "buses/channel-4.jsonl"),
                        "display_name": "Patryk",
                        "provider": "agy",
                        "provider_session_id": "sess-patryk",
                    },
                    "2": {
                        "audience": "lena",
                        "bus": str(bridge / "buses/channel-2.jsonl"),
                        "display_name": "Lena",
                        "provider": "agy",
                        "provider_session_id": "sess-lena",
                    },
                },
            }
        ),
        encoding="utf-8",
    )

    # Local leases: active Staś (with unread pending), active Patryk (no unread), inactive Lena
    (bridge / "leases/lease-stas-active.json").write_text(
        json.dumps(
            {
                "schema": "codescribe.agent-bridge.lease.v1",
                "lease_id": "lease-stas-active",
                "active": True,
                "name": "staś",
                "display_name": "Staś",
                "provider": "agy",
                "provider_session_id": "sess-stas",
                "bus": str(bridge / "buses/channel-6.jsonl"),
                "frame": {"session": "x9bus", "pane_id": 6},
                "pending": [{"delivery_id": "d-1"}],
                "heartbeat_unix": 1798636603.0,
            }
        ),
        encoding="utf-8",
    )
    (bridge / "leases/lease-patryk-active.json").write_text(
        json.dumps(
            {
                "schema": "codescribe.agent-bridge.lease.v1",
                "lease_id": "lease-patryk-active",
                "active": True,
                "name": "patryk",
                "display_name": "Patryk",
                "provider": "agy",
                "provider_session_id": "sess-patryk",
                "bus": str(bridge / "buses/channel-4.jsonl"),
                "frame": {"session": "x9bus", "pane_id": 4},
                "pending": [],
                "heartbeat_unix": 1798636601.0,
            }
        ),
        encoding="utf-8",
    )
    (bridge / "leases/lease-lena-old.json").write_text(
        json.dumps(
            {
                "schema": "codescribe.agent-bridge.lease.v1",
                "lease_id": "lease-lena-old",
                "active": False,
                "name": "lena",
                "display_name": "Lena",
                "provider": "agy",
                "provider_session_id": "sess-lena",
                "bus": str(bridge / "buses/channel-2.jsonl"),
                "frame": {"session": "x9bus", "pane_id": 2},
                "pending": [],
                "heartbeat_unix": 1798600000.0,
            }
        ),
        encoding="utf-8",
    )

    # Room "others" bindings + active lease
    (bridge / "rooms/others/vc.agent-audience-binding.v1.json").write_text(
        json.dumps(
            {
                "schema": "vc.agent-audience-binding.v1",
                "bindings": {
                    "4": {
                        "audience": "claude",
                        "bus": str(bridge / "rooms/others/buses/channel-4.jsonl"),
                        "display_name": "Claude",
                        "provider": "remote-claude",
                        "provider_session_id": "sess-claude-others",
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    (bridge / "rooms/others/leases/lease-others-claude.json").write_text(
        json.dumps(
            {
                "schema": "codescribe.agent-bridge.lease.v1",
                "lease_id": "lease-others-claude",
                "active": True,
                "name": "claude",
                "display_name": "Claude",
                "provider": "remote-claude",
                "provider_session_id": "sess-claude-others",
                "bus": str(bridge / "rooms/others/buses/channel-4.jsonl"),
                "frame": {"session": "others", "pane_id": 1},
                "pending": [],
                "heartbeat_unix": 1798636605.0,
            }
        ),
        encoding="utf-8",
    )

    # Mock x9bus --rooms returning 1 archived + 5 non-archived rooms (to test filtering + cap at 5 total!)
    rooms_payload = {
        "schema": "x9bus.local-rooms.v1",
        "kind": "rooms",
        "broadcast_groups": [],
        "rooms": [
            {
                "slug": "archived-room",
                "title": "Archived",
                "archived_at": "2026-12-28T00:00:00Z",
                "root": str(bridge / "rooms/archived-room"),
                "active_agents": [],
            },
            {
                "slug": "others",
                "title": "Others",
                "archived_at": None,
                "root": str(bridge / "rooms/others"),
                "active_agents": [{"channel": "4", "name": "Claude"}],
            },
            {
                "slug": "alpha",
                "title": "Alpha",
                "archived_at": None,
                "root": str(bridge / "rooms/alpha"),
                "active_agents": [],
            },
            {
                "slug": "beta",
                "title": "Beta",
                "archived_at": None,
                "root": str(bridge / "rooms/beta"),
                "active_agents": [],
            },
            {
                "slug": "gamma",
                "title": "Gamma",
                "archived_at": None,
                "root": str(bridge / "rooms/gamma"),
                "active_agents": [],
            },
            {
                "slug": "delta-overflow",
                "title": "Delta Overflow",
                "archived_at": None,
                "root": str(bridge / "rooms/delta-overflow"),
                "active_agents": [],
            },
        ],
    }

    mock_x9bus = tmp_path / "mock-x9bus"
    mock_x9bus.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        "if '--rooms' in sys.argv[1:]:\n"
        f"    print(json.dumps({rooms_payload!r}))\n"
        "    sys.exit(0)\n"
        "sys.exit(2)\n",
        encoding="utf-8",
    )
    mock_x9bus.chmod(0o755)

    mock_frame = tmp_path / "mock-vc-frame"
    mock_frame.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "list-sessions" ] && [ "$2" = "--no-formatting" ]; then\n'
        '  printf "x9bus [Created 1h ago] (current)\\n"\n'
        '  printf "others [Created 2h ago]\\n"\n'
        '  printf "vc-host [Created 3h ago]\\n"\n'
        '  printf "dead-sess [Created 4h ago] (EXITED - attach to resurrect)\\n"\n'
        "  exit 0\n"
        "fi\n"
        "exit 2\n",
        encoding="utf-8",
    )
    mock_frame.chmod(0o755)

    result = subprocess.run(
        [str(binary), str(bridge), str(mock_frame), str(mock_x9bus)],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, (
        f"CockpitRosterStoreTests exited {result.returncode}\n"
        f"--- stdout ---\n{result.stdout}\n--- stderr ---\n{result.stderr}"
    )
    assert "CockpitRosterStoreTests passed" in result.stdout
