"""PR 3 contract tests for Single-Focus Roster rail, x9bus ~30% dock, and unified cockpit layout."""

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


def test_cockpit_pr3_source_security_and_routing_invariants() -> None:
    """PR 3 must keep zero WKScriptMessageHandler, zero extra WKWebView, and bus-demux-only x9bus writes."""
    required_files = [
        COMMAND_DECK / "CockpitRosterContract.swift",
        COMMAND_DECK / "SingleFocusRosterRail.swift",
        COMMAND_DECK / "X9BusDockModel.swift",
        COMMAND_DECK / "X9BusDockView.swift",
        COMMAND_DECK / "CommandDeckShell.swift",
        COMMAND_DECK / "CommandDeckView.swift",
        APP / "Views/MainWindowController.swift",
    ]
    for path in required_files:
        assert path.is_file(), f"Missing PR 3 file: {path}"

    host = (COMMAND_DECK / "WebConsoleHost.swift").read_text(encoding="utf-8")
    assert host.count("WKWebView(frame:") == 1
    assert host.count("userContentController.addUserScript(") == 1

    for path in required_files:
        src = path.read_text(encoding="utf-8")
        assert "userContentController.add(" not in src, path.name
        assert "addScriptMessageHandler" not in src, path.name
        assert "WKScriptMessageHandler" not in src, path.name
        assert "WKWebView(" not in src, (
            f"{path.name} must not create another WKWebView (single owner in WebConsoleHost.swift)"
        )

    shell = (COMMAND_DECK / "CommandDeckShell.swift").read_text(encoding="utf-8")
    assert ".inspector(" not in shell
    assert "CommandDeckSidebar" not in shell
    assert "SingleFocusRosterRail" in shell
    assert "X9BusDockView" in shell

    dock_model = (COMMAND_DECK / "X9BusDockModel.swift").read_text(encoding="utf-8")
    assert "--send-text" in dock_model
    assert "--channel" in dock_model
    assert "--lease" in dock_model
    assert "--message-id" in dock_model
    assert "--hold-seconds" in dock_model
    assert "message_published" in dock_model
    assert "agent.isActive" in dock_model
    assert "func updateRuntime(environment:" in dock_model
    assert "process.environment = environment" in dock_model
    # Zero direct JSONL writing in Swift: bus-demux owns all bus writes.
    assert "FileHandle(forWriting" not in dock_model
    assert ".write(to:" not in dock_model
    assert "createFile(" not in dock_model

    contract = (COMMAND_DECK / "CockpitRosterContract.swift").read_text(
        encoding="utf-8"
    )
    assert "var selectedFrameSessionName: String? { get }" in contract

    rail = (COMMAND_DECK / "SingleFocusRosterRail.swift").read_text(encoding="utf-8")
    assert ".listStyle(.sidebar)" in rail
    assert "selectAgent(" in rail
    assert "selectRoom(" in rail
    assert "selectedFrameSessionName" in rail
    assert "onRevealFrame" in rail

    dock_view = (COMMAND_DECK / "X9BusDockView.swift").read_text(encoding="utf-8")
    assert "!$0.isActive || $0.leaseID == nil" in dock_view

    assert "frameSurfaceActive" in shell
    assert "frameSurface.currentOrigin != nil || frameSurface.phase != .idle" in shell
    assert "frameSurface?.focusRequestCount" in shell
    assert "onRevealFrame:" in shell
    cockpit_section = shell.split("private var cockpit: some View {", 1)[1].split(
        "private var cockpitDetail: some View {", 1
    )[0]
    assert ".commandDeckToggleTerminal" in cockpit_section
    cockpit_detail = shell.split("private var cockpitDetail: some View {", 1)[1].split(
        "private func handleShortcut(", 1
    )[0]
    assert "NativeFrameDeckView(" in cockpit_detail

    main_window = (APP / "Views/MainWindowController.swift").read_text(encoding="utf-8")
    assert "onShellShortcut:" in main_window

    roster_store = (COMMAND_DECK / "CockpitRosterStore.swift").read_text(
        encoding="utf-8"
    )
    assert "func updateRuntime(" in roster_store
    assert "leaseID: active ? lease?.leaseID : nil" in roster_store

    delegate = (APP / "AppDelegate.swift").read_text(encoding="utf-8")
    assert "CockpitRosterStore(" in delegate
    assert "X9BusDockModel(" in delegate
    assert "FrameWebSurfaceController(" in delegate
    assert "FrameWebAuthBootstrapper.persistentWebsiteDataStore()" in delegate
    assert "FrameWebAuthBootstrapper.defaultTokenLifecycle(" in delegate
    assert "expectedVersion:" in delegate
    assert "onFocusFrameSession" in delegate
    assert "updateRuntime(frameExecutable:" in delegate
    assert "x9busDock.updateRuntime(environment:" in delegate
    assert "onShellShortcut:" in delegate
    assert "frameWebSurface.connect(" in delegate
    assert "roster: cockpitRoster" in delegate
    assert "frameSurface: frameWebSurface" in delegate
    assert "x9busDock: x9busDock" in delegate
    assert "selectCockpitAgentFromMenu" in delegate
    assert "mainWindow?.window?.isKeyWindow == true" in delegate
    assert (
        "NativeFrameRuntimeCapability.hasGhosttyKit && buildNativeFrameLaunchSpec() != nil"
        in delegate
    )
    assert (
        'withTitle: "Console", action: #selector(openConsoleFromStatusItem), keyEquivalent: "1"'
        not in delegate
    )
    assert '("Console", #selector(openConsoleFromStatusItem), "1")' not in delegate


def _compile_cockpit_pr3_harness(tmp_path: Path) -> Path:
    if sys.platform != "darwin":
        pytest.skip("macOS 14+ native Swift/AppKit contract harness")
    compiler = shutil.which("swiftc")
    if not compiler:
        pytest.skip("swiftc is unavailable")
    binary = tmp_path / "cockpit-pr3-contract"
    target = "arm64" if os.uname().machine == "arm64" else "x86_64"
    sources = sorted(COMMAND_DECK.glob("*.swift")) + [
        APP / "ServerMenuPolicy.swift",
        APP / "NativeInstallerProcess.swift",
        APP / "LifecycleLog.swift",
        APP / "Views/MainWindowController.swift",
        SHELL / "tests/CockpitLayoutAndX9BusDockTests.swift",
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


def test_cockpit_pr3_roster_sync_x9bus_dock_and_split_layout(tmp_path: Path) -> None:
    """Prove 1-click roster sync, bus-demux CLI dispatch via mock x9bus, JSONL reading, and 70/30 layout."""
    binary = _compile_cockpit_pr3_harness(tmp_path)

    bridge_home = tmp_path / "x9bus-bridge"
    buses_dir = bridge_home / "buses"
    buses_dir.mkdir(parents=True)

    ch4_bus = buses_dir / "channel-4.jsonl"
    ch6_bus = buses_dir / "channel-6.jsonl"

    ch4_entries = [
        {
            "schema": "codescribe.transcript.v1",
            "channel": "4",
            "emitted_at": "2026-12-30T10:00:00Z",
            "text": "Alpha, sprawdz okno Liquid Glass",
        },
        {
            "schema": "codescribe.agent-ack.v1",
            "kind": "agent_ack",
            "channel": "4",
            "emitted_at": "2026-12-30T10:00:01Z",
        },
        {
            "schema": "codescribe.agent-reply.v1",
            "kind": "agent_reply",
            "channel": "4",
            "name": "Alpha",
            "emitted_at": "2026-12-30T10:00:05Z",
            "text": "PR 1 gotowy, 12/12 pass.",
        },
    ]
    ch4_bus.write_text(
        "\n".join(json.dumps(e) for e in ch4_entries) + "\n", encoding="utf-8"
    )

    ch6_entries = [
        {
            "schema": "codescribe.agent-user-message.v1",
            "kind": "agent_user_message",
            "channel": "6",
            "name": "Operator",
            "emitted_at": "2026-12-30T10:05:00Z",
            "text": "Beta, jak idzie TerminalSurface?",
        },
        {
            "schema": "codescribe.agent-reply.v1",
            "kind": "agent_reply",
            "channel": "6",
            "name": "Beta",
            "emitted_at": "2026-12-30T10:05:10Z",
            "text": "PR 2 zielony, 2/2 contract tests pass.",
        },
        {
            "schema": "codescribe.remote-outbound.v1",
            "kind": "remote_outbound_receipt",
            "state": "delivered",
        },
    ]
    ch6_bus.write_text(
        "\n".join(json.dumps(e) for e in ch6_entries) + "\n", encoding="utf-8"
    )

    invocations_log = tmp_path / "x9bus-invocations.jsonl"
    mock_x9bus = tmp_path / "mock-x9bus"
    mock_x9bus.write_text(
        f"#!{sys.executable}\n"
        "import json, os, pathlib, sys\n"
        f"log_path = pathlib.Path({str(invocations_log)!r})\n"
        "args = sys.argv[1:]\n"
        "stdin_text = sys.stdin.read()\n"
        "with log_path.open('a', encoding='utf-8') as f:\n"
        "    f.write(json.dumps({'args': args, 'stdin': stdin_text, 'env_marker': os.environ.get('VC_DOCK_ENV_MARKER')}) + '\\n')\n"
        "if '--send-text' in args and stdin_text.strip() == 'FAIL_ME':\n"
        "    sys.stderr.write('lease_expired\\n')\n"
        "    sys.exit(2)\n"
        "if '--send-text' in args and stdin_text.strip() == 'WRONG_RECEIPT_ID':\n"
        "    print(json.dumps({'kind': 'message_published', 'message_id': 'ffffffffffffffffffffffff'}))\n"
        "    sys.exit(0)\n"
        "if '--send-text' in args:\n"
        "    mid = args[args.index('--message-id') + 1] if '--message-id' in args else 'a1b2c3d4e5f60718293a4b5c'\n"
        "    print(json.dumps({'kind': 'message_published', 'message_id': mid}))\n"
        "    sys.exit(0)\n"
        "sys.exit(2)\n",
        encoding="utf-8",
    )
    mock_x9bus.chmod(0o755)

    result = subprocess.run(
        [
            str(binary),
            str(bridge_home),
            str(ch4_bus),
            str(ch6_bus),
            str(mock_x9bus),
            str(invocations_log),
        ],
        capture_output=True,
        text=True,
        timeout=90,
        check=False,
    )
    assert result.returncode == 0, (
        f"CockpitLayoutAndX9BusDockTests exited {result.returncode}\n"
        f"--- stdout ---\n{result.stdout}\n--- stderr ---\n{result.stderr}"
    )
    assert "CockpitLayoutAndX9BusDockTests passed" in result.stdout

    logged = [
        json.loads(line)
        for line in invocations_log.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(logged) == 6, (
        f"Expected 6 mock x9bus sends (1 ok + 2 identical-ID retries + 1 edited ok + 1 repeat ok + 1 mismatched receipt), got {logged}"
    )

    def _message_id(call: dict[str, object]) -> str:
        args = call["args"]
        assert isinstance(args, list)
        assert "--message-id" in args, f"Missing --message-id in {args}"
        idx = args.index("--message-id")
        mid = args[idx + 1]
        assert isinstance(mid, str) and len(mid) == 24
        assert all(c in "0123456789abcdef" for c in mid), f"Bad message-id: {mid}"
        return mid

    ok_call = logged[0]
    assert ok_call["args"][:3] == ["--send-text", "--channel", "6"]
    assert "--provider" in ok_call["args"] and "agy" in ok_call["args"]
    assert "--session" in ok_call["args"] and "sess-beta-6" in ok_call["args"]
    assert (
        "--lease" in ok_call["args"]
        and "66666666666666666666666666666666" in ok_call["args"]
    )
    assert "--bus" in ok_call["args"] and str(ch6_bus) in ok_call["args"]
    assert "--hold-seconds" in ok_call["args"]
    assert ok_call["stdin"] == "Przelaczamy sie na PR 3"
    assert ok_call["env_marker"] == "canonical-env-ok"

    m1 = _message_id(logged[0])
    m2_first_fail = _message_id(logged[1])
    m2_retry = _message_id(logged[2])
    m3_edited = _message_id(logged[3])
    m4_second_confirmed = _message_id(logged[4])
    m5_wrong_receipt = _message_id(logged[5])
    assert logged[5]["stdin"] == "WRONG_RECEIPT_ID"
    assert m5_wrong_receipt != "ffffffffffffffffffffffff"

    assert logged[1]["stdin"] == "FAIL_ME"
    assert logged[2]["stdin"] == "FAIL_ME"
    assert m2_first_fail == m2_retry, (
        f"Failed send + retry MUST reuse the exact same --message-id: {m2_first_fail} != {m2_retry}"
    )
    assert m2_first_fail != m1, "Distinct draft must use a fresh --message-id"
    assert m3_edited != m2_retry, (
        "Editing failed draft to new content must mint a fresh --message-id"
    )
    assert m4_second_confirmed != m3_edited, (
        "Sending a new message after confirmed delivery must mint a fresh --message-id"
    )
