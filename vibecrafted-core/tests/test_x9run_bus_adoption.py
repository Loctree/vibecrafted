"""Tests for Layer 2 (`x9bus` <- `x9run` runtime adoption contract).

Covers:
- `capabilities --json` additive fields (`bus_ticket_handoff`, `external_products`,
  `supported_runtimes`, `headless_interactive`)
- `x9run frame sessions --json` and `x9run frame open --session <S> [--cwd <root>] --json`
- `x9run sessions --repo <root> [--agent <A>] [--limit N] --json`
- `env_allowlist` passthrough of `X9BUS_LAUNCH_TICKET` and `X9BUS_BRIDGE_HOME`
- `supervisor_async._publish_stream_session_identity` -> `x9bus --redeem-ticket`
- `x9run init <agent> --runtime headless --json` and `x9run resume <agent> --runtime headless --json`

𝚅𝚒𝚋𝚎𝚌𝚛𝚊𝚏𝚝𝚎𝚍. with AI Agents by Vetcoders (c)2024-2026 LibraxisAI
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from vibecrafted_core import (
    cli,
    env_allowlist,
    external_products,
    frame_sdk,
    workflow,
    workflow_capabilities,
)
from vibecrafted_core.supervisor_async import AsyncRunHandle, AsyncSupervisor


def test_env_allowlist_preserves_x9bus_launch_ticket() -> None:
    filtered = env_allowlist.filter_headless_worker_env(
        {
            "PATH": "/usr/bin:/bin",
            "X9BUS_LAUNCH_TICKET": "0123456789abcdef01234567",
            "X9BUS_BRIDGE_HOME": "/tmp/fake-bridge",
            "UNRELATED_SECRET": "should-be-dropped",
        }
    )
    assert filtered["X9BUS_LAUNCH_TICKET"] == "0123456789abcdef01234567"
    assert filtered["X9BUS_BRIDGE_HOME"] == "/tmp/fake-bridge"
    assert "UNRELATED_SECRET" not in filtered


@pytest.mark.parametrize(
    ("terminal_line", "terminal_version"),
    [
        ("alacritty 0.18.0 (c095ab1d)\n", "0.18.0"),
        ("vc-terminal 4.6.1 (c891fa74)\n", "4.6.1"),
    ],
)
def test_external_products_capabilities_reads_build_info_background_cols(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    terminal_line: str,
    terminal_version: str,
) -> None:
    fake_frame = tmp_path / "vc-frame"
    fake_frame.write_text("#!/bin/sh\n", encoding="utf-8")
    fake_term = tmp_path / "vc-terminal"
    fake_term.write_text("#!/bin/sh\n", encoding="utf-8")

    monkeypatch.setattr(external_products, "resolve_frame", lambda: fake_frame)
    monkeypatch.setattr(external_products, "resolve_terminal", lambda: fake_term)

    def _fake_run(argv: list[str], **_kwargs: object) -> SimpleNamespace:
        if argv[0] == str(fake_frame) and argv[1] == "--build-info":
            return SimpleNamespace(
                returncode=0,
                stdout=json.dumps(
                    {
                        "product": "vc-frame",
                        "version": "4.6.1",
                        "human_version": "4.6.1+g1234abcd",
                        "background_cols_default": 120,
                        "background_rows_default": 40,
                    }
                ),
            )
        if argv[0] == str(fake_term) and argv[1] == "--version":
            return SimpleNamespace(returncode=0, stdout=terminal_line)
        return SimpleNamespace(returncode=1, stdout="")

    monkeypatch.setattr(external_products.subprocess, "run", _fake_run)
    caps = external_products.external_products_capabilities()
    assert caps["vc-frame"]["available"] is True
    assert caps["vc-frame"]["version"] == "4.6.1+g1234abcd"
    assert caps["vc-frame"]["background_cols_default"] == 120
    assert caps["vc-terminal"]["available"] is True
    assert caps["vc-terminal"]["version"] == terminal_version


def test_workflow_capabilities_advertises_ticket_handoff_and_headless(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        workflow_capabilities,
        "external_products_capabilities",
        lambda: {
            "vc-frame": {
                "status": "available",
                "available": True,
                "path": "/usr/local/bin/vc-frame",
                "executable": "/usr/local/bin/vc-frame",
                "version": "4.6.1+g1234abcd",
                "background_cols_default": 120,
            },
            "vc-terminal": {
                "status": "available",
                "available": True,
                "path": "/Applications/vc-terminal.app/Contents/MacOS/vc-terminal",
                "executable": "/Applications/vc-terminal.app/Contents/MacOS/vc-terminal",
                "version": "0.18.0",
            },
        },
    )
    payload = workflow_capabilities.workflow_capabilities_payload()
    assert payload["bus_ticket_handoff"] is True
    assert payload["external_products"]["vc-frame"]["background_cols_default"] == 120
    assert payload["providers"]["agy"]["headless_interactive"] is True
    assert payload["providers"]["claude"]["headless_interactive"] is True
    assert payload["providers"]["codex"]["headless_interactive"] is True
    assert payload["providers"]["agy"]["supported_runtimes"] == [
        "plain",
        "visible",
        "headless",
    ]


def test_cli_frame_sessions_json(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    fake_frame = tmp_path / "vc-frame"
    monkeypatch.setattr(frame_sdk, "resolve_frame", lambda: fake_frame)
    monkeypatch.setattr(
        frame_sdk.subprocess,
        "run",
        lambda *_a, **_kw: SimpleNamespace(
            returncode=0,
            stdout="\x1b[32mvibecrafted\x1b[m [Created 1m ago]\nold-dead [Created 2h ago] (EXITED - attach to resurrect)\nwork-2 [Created 3m ago]\n",
        ),
    )
    rc = cli.main(["frame", "sessions", "--json"])
    assert rc == 0
    data = json.loads(capsys.readouterr().out)
    assert data == {
        "available": True,
        "schema": "vibecrafted.frame_sessions.v1",
        "sessions": ["vibecrafted", "work-2"],
    }


def test_cli_frame_open_switches_single_client_before_opening_terminal(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    fake_frame = tmp_path / "vc-frame"
    monkeypatch.setattr(frame_sdk, "resolve_frame", lambda: fake_frame)
    monkeypatch.setattr(frame_sdk, "_running_unified_vibecrafted_app", lambda: None)
    monkeypatch.setattr(frame_sdk, "_activate_vc_terminal_app", lambda: None)
    calls: list[list[str]] = []

    def _fake_run(argv: list[str], **_kw: object) -> SimpleNamespace:
        calls.append(list(argv))
        if argv[1:] == ["list-sessions"]:
            return SimpleNamespace(
                returncode=0, stdout="alpha [Created 1m ago]\nbeta [Created 2m ago]\n"
            )
        if argv[1:] == ["--session", "beta", "action", "list-clients"]:
            return SimpleNamespace(
                returncode=0, stdout="CLIENT_ID ZELLIJ_PANE_ID RUNNING_COMMAND\n"
            )
        if argv[1:] == ["--session", "alpha", "action", "list-clients"]:
            return SimpleNamespace(
                returncode=0,
                stdout="CLIENT_ID PANE_ID RUNNING_COMMAND\n7 terminal_1 zsh\n",
            )
        if argv[1:] == [
            "--session",
            "alpha",
            "--client-id",
            "7",
            "action",
            "switch-session",
            "beta",
        ]:
            return SimpleNamespace(returncode=0, stdout="")
        raise AssertionError(f"Unexpected call: {argv}")

    monkeypatch.setattr(frame_sdk.subprocess, "run", _fake_run)
    rc = cli.main(["frame", "open", "--session", "beta", "--json"])
    assert rc == 0
    data = json.loads(capsys.readouterr().out)
    assert data["ok"] is True
    assert data["action"] == "switched"
    assert data["from_session"] == "alpha"
    assert data["client_id"] == 7
    assert data["session"] == "beta"


def test_cli_sessions_merges_control_plane_and_filters_agent(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    cp_home = tmp_path / "cp"
    run_a = cp_home / "runtime_runs" / "work-aaa"
    run_b = cp_home / "runtime_runs" / "work-bbb"
    run_a.mkdir(parents=True)
    run_b.mkdir(parents=True)
    (run_a / "meta.json").write_text(
        json.dumps(
            {
                "run_id": "work-aaa",
                "agent": "agy",
                "root": str(repo),
                "provider_session_id": "sid-agy-1",
                "summary": "Implement headless bridge",
                "updated_at": "2026-11-28T20:00:00Z",
            }
        ),
        encoding="utf-8",
    )
    (run_b / "meta.json").write_text(
        json.dumps(
            {
                "run_id": "work-bbb",
                "agent": "claude",
                "root": str(repo),
                "provider_session_id": "sid-claude-1",
                "summary": "Audit plan",
                "updated_at": "2026-11-28T20:05:00Z",
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(frame_sdk, "control_plane_home", lambda: cp_home)
    monkeypatch.setattr(frame_sdk.shutil, "which", lambda _name: None)

    rc = cli.main(
        ["sessions", "--repo", str(repo), "--agent", "agy", "--limit", "5", "--json"]
    )
    assert rc == 0
    data = json.loads(capsys.readouterr().out)
    assert data["schema"] == "vibecrafted.sessions.v1"
    assert len(data["sessions"]) == 1
    assert data["sessions"][0]["session_id"] == "sid-agy-1"
    assert data["sessions"][0]["run_id"] == "work-aaa"
    assert data["sessions"][0]["title"] == "Implement headless bridge"


def test_supervisor_redeems_bus_ticket_once_on_session_publish(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    run_dir = tmp_path / "cp" / "runtime_runs" / "work-ticket-1"
    run_dir.mkdir(parents=True)
    meta_path = run_dir / "meta.json"
    meta_path.write_text(
        json.dumps({"run_id": "work-ticket-1", "agent": "agy"}), encoding="utf-8"
    )

    bridge_home = tmp_path / "bridge"
    ticket = "0123456789abcdef01234567"
    monkeypatch.setenv("X9BUS_LAUNCH_TICKET", ticket)
    monkeypatch.setenv("X9BUS_BRIDGE_HOME", str(bridge_home))
    monkeypatch.setattr(
        "vibecrafted_core.supervisor_async.control_plane_home", lambda: tmp_path / "cp"
    )
    monkeypatch.setattr(
        "vibecrafted_core.supervisor_async.shutil.which",
        lambda name: "/usr/local/bin/x9bus" if name == "x9bus" else None,
    )

    real_run = subprocess.run
    redeem_calls: list[list[str]] = []

    def _fake_run(argv: list[str], **kw: object) -> object:
        if argv and "--redeem-ticket" in argv:
            redeem_calls.append(list(argv))
            return SimpleNamespace(
                returncode=0, stdout='{"state":"attached"}', stderr=""
            )
        return real_run(argv, **kw)

    monkeypatch.setattr("vibecrafted_core.supervisor_async.subprocess.run", _fake_run)

    sup = AsyncSupervisor()
    handle = AsyncRunHandle(
        run_id="work-ticket-1",
        command=("agy",),
        root=tmp_path,
        process=MagicMock(),
        started_at=MagicMock(),
        meta_path=meta_path,
        agent="agy",
        stream_session_id="conv-real-uuid-1234",
        stream_session_source="provider_stream",
    )
    sup._publish_stream_session_identity(handle)
    sup._publish_stream_session_identity(handle)

    assert len(redeem_calls) == 1
    assert redeem_calls[0] == [
        "/usr/local/bin/x9bus",
        "--redeem-ticket",
        ticket,
        "--provider",
        "agy",
        "--session",
        "conv-real-uuid-1234",
        "--bridge-home",
        str(bridge_home),
    ]
    assert handle.bus_ticket_redeemed is True


def test_cli_headless_init_and_resume_json(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    repo = tmp_path / "work"
    repo.mkdir()
    subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "-c",
            "user.name=test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "--allow-empty",
            "-m",
            "init",
        ],
        check=True,
        capture_output=True,
    )
    captured: dict[str, object] = {}

    def _fake_launch(
        spec: object, source_dir: object, *, env: dict[str, str] | None = None
    ) -> dict[str, object]:
        captured["spec"] = spec
        captured["env"] = env
        return {"accepted": True, "run_id": "work-headless-init-1", "agent": "agy"}

    monkeypatch.setattr(cli, "launch_workflow", _fake_launch)
    rc = cli.main(
        [
            "init",
            "agy",
            "--runtime",
            "headless",
            "--permissions",
            "bypass",
            "--root",
            str(repo),
            "--prompt",
            "connect to bus",
            "--bus-ticket",
            "abcdef0123456789abcdef01",
            "--json",
        ]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["accepted"] is True
    assert payload["run_id"] == "work-headless-init-1"
    assert captured["env"] == {"X9BUS_LAUNCH_TICKET": "abcdef0123456789abcdef01"}

    monkeypatch.setattr(
        cli,
        "operator_continue_run",
        lambda run_id, **_kw: {
            "accepted": True,
            "run_id": "work-resumed-2",
            "resume_of": run_id,
        },
    )
    rc2 = cli.main(
        [
            "resume",
            "agy",
            "--runtime",
            "headless",
            "--permissions",
            "bypass",
            "--run-id",
            "work-headless-init-1",
            "--prompt",
            "continue",
            "--json",
        ]
    )
    assert rc2 == 0
    payload2 = json.loads(capsys.readouterr().out)
    assert payload2["accepted"] is True
    assert payload2["run_id"] == "work-resumed-2"


def test_runtime_script_exports_prefers_explicit_env_for_bus_ticket(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("X9BUS_LAUNCH_TICKET", raising=False)
    monkeypatch.delenv("X9BUS_BRIDGE_HOME", raising=False)

    exports = workflow._runtime_script_exports(
        run_id="work-script-1",
        prompt_path=tmp_path / "prompt.md",
        report_path=tmp_path / "report.md",
        transcript_path=tmp_path / "transcript.jsonl",
        meta_path=tmp_path / "meta.json",
        agent="agy",
        skill="workflow",
        runtime="terminal",
        env={
            "X9BUS_LAUNCH_TICKET": "0123456789abcdef01234567",
            "X9BUS_BRIDGE_HOME": str(tmp_path / "bridge"),
        },
    )

    assert exports["X9BUS_LAUNCH_TICKET"] == "0123456789abcdef01234567"
    assert exports["X9BUS_BRIDGE_HOME"] == str(tmp_path / "bridge")


def test_cli_resume_forwards_bus_ticket_via_env_without_mutating_os_environ(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    monkeypatch.delenv("X9BUS_LAUNCH_TICKET", raising=False)
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "-c",
            "user.name=test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "--allow-empty",
            "-m",
            "init",
        ],
        check=True,
        capture_output=True,
    )

    session_captured: dict[str, object] = {}

    def _fake_manual_resume(
        agent: str, session_id: str, source_dir: object, **kwargs: object
    ) -> dict[str, object]:
        session_captured["agent"] = agent
        session_captured["session_id"] = session_id
        session_captured["env"] = kwargs.get("env")
        session_captured["ambient"] = os.environ.get("X9BUS_LAUNCH_TICKET")
        return {"accepted": True, "run_id": "rsme-sess-1"}

    monkeypatch.setattr(cli, "manual_resume_session", _fake_manual_resume)
    rc_sess = cli.main(
        [
            "resume",
            "agy",
            "--runtime",
            "headless",
            "--session",
            "550e8400-e29b-41d4-a716-446655440000",
            "--bus-ticket",
            "fedcba9876543210fedcba98",
            "--prompt",
            "resume",
            "--repo",
            str(repo),
            "--json",
        ]
    )
    assert rc_sess == 0
    assert json.loads(capsys.readouterr().out)["run_id"] == "rsme-sess-1"
    assert session_captured["env"] == {
        "X9BUS_LAUNCH_TICKET": "fedcba9876543210fedcba98"
    }
    assert session_captured["ambient"] is None
    assert "X9BUS_LAUNCH_TICKET" not in os.environ

    run_captured: dict[str, object] = {}

    def _fake_continue(run_id: str, **kwargs: object) -> dict[str, object]:
        run_captured["run_id"] = run_id
        run_captured["env"] = kwargs.get("env")
        run_captured["ambient"] = os.environ.get("X9BUS_LAUNCH_TICKET")
        return {"accepted": True, "run_id": "work-resumed-9", "resume_of": run_id}

    monkeypatch.setattr(cli, "operator_continue_run", _fake_continue)
    rc_run = cli.main(
        [
            "resume",
            "agy",
            "--runtime",
            "headless",
            "--run-id",
            "work-old-1",
            "--bus-ticket",
            "00112233445566778899aabb",
            "--prompt",
            "continue",
            "--json",
        ]
    )
    assert rc_run == 0
    assert json.loads(capsys.readouterr().out)["run_id"] == "work-resumed-9"
    assert run_captured["env"] == {"X9BUS_LAUNCH_TICKET": "00112233445566778899aabb"}
    assert run_captured["ambient"] is None
    assert "X9BUS_LAUNCH_TICKET" not in os.environ


def test_supervisor_spawn_redeems_bus_ticket_immediately_on_explicit_resume(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("X9BUS_LAUNCH_TICKET", raising=False)
    monkeypatch.delenv("X9BUS_BRIDGE_HOME", raising=False)

    cp_home = tmp_path / "cp"
    run_dir = cp_home / "runtime_runs" / "rsme-bus-1"
    run_dir.mkdir(parents=True)
    meta_path = run_dir / "meta.json"
    bridge_home = tmp_path / "bridge"
    ticket = "abcdef0123456789abcdef01"

    monkeypatch.setattr(
        "vibecrafted_core.supervisor_async.control_plane_home", lambda: cp_home
    )
    monkeypatch.setattr(
        "vibecrafted_core.supervisor_async.shutil.which",
        lambda name: "/usr/local/bin/x9bus" if name == "x9bus" else None,
    )

    real_run = subprocess.run
    redeem_calls: list[list[str]] = []

    def _fake_run(argv: list[str], **kw: object) -> object:
        if argv and "--redeem-ticket" in argv:
            redeem_calls.append(list(argv))
            return SimpleNamespace(
                returncode=0, stdout='{"state":"attached"}', stderr=""
            )
        return real_run(argv, **kw)

    monkeypatch.setattr("vibecrafted_core.supervisor_async.subprocess.run", _fake_run)

    async def _run() -> AsyncRunHandle:
        sup = AsyncSupervisor()
        handle = await sup.spawn(
            run_id="rsme-bus-1",
            command=[sys.executable, "-c", "pass"],
            root=tmp_path,
            meta_path=meta_path,
            report_path=run_dir / "report.md",
            transcript_path=run_dir / "transcript.jsonl",
            env={
                "X9BUS_LAUNCH_TICKET": ticket,
                "X9BUS_BRIDGE_HOME": str(bridge_home),
                "VIBECRAFTED_AGENT": "agy",
                "VIBECRAFTED_AGENT_SESSION_ID": "resumed-uuid-999",
            },
        )
        await asyncio.wait_for(handle.process.wait(), timeout=5.0)
        return handle

    handle = asyncio.run(_run())

    assert redeem_calls == [
        [
            "/usr/local/bin/x9bus",
            "--redeem-ticket",
            ticket,
            "--provider",
            "agy",
            "--session",
            "resumed-uuid-999",
            "--bridge-home",
            str(bridge_home),
        ]
    ]
    assert handle.bus_ticket_redeemed is True


@pytest.mark.parametrize(
    ("ticket_argv", "expected_env"),
    [
        (
            ["--bus-ticket", "fedcba9876543210fedcba98"],
            {"X9BUS_LAUNCH_TICKET": "fedcba9876543210fedcba98"},
        ),
        ([], None),
    ],
    ids=["explicit", "absent"],
)
def test_cli_fork_session_bus_ticket_extra_env(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    ticket_argv: list[str],
    expected_env: dict[str, str] | None,
) -> None:
    # Pre-fix 932f0ab0 dropped --bus-ticket before manual_fork_session, so the
    # explicit case asserted env is None. Extra_env must not mutate os.environ.
    monkeypatch.delenv("X9BUS_LAUNCH_TICKET", raising=False)
    prompt = tmp_path / "task.md"
    prompt.write_text("fork the parent task\n", encoding="utf-8")
    captured: dict[str, object] = {}

    def _fake_manual_fork(
        agent: str, session: str, source_dir: object, **kwargs: object
    ) -> dict[str, object]:
        captured["env"] = kwargs.get("env")
        captured["ambient"] = os.environ.get("X9BUS_LAUNCH_TICKET")
        return {"accepted": True, "run_id": "fork-sess-1"}

    monkeypatch.setattr(workflow, "manual_fork_session", _fake_manual_fork)
    rc = cli.main(
        [
            "fork-session",
            "grok",
            "--session",
            "source-native-parent",
            "--root",
            str(tmp_path),
            "--file",
            str(prompt),
            *ticket_argv,
        ]
    )
    assert rc == 0
    assert json.loads(capsys.readouterr().out)["run_id"] == "fork-sess-1"
    assert captured["env"] == expected_env
    assert captured["ambient"] is None
    assert "X9BUS_LAUNCH_TICKET" not in os.environ


def test_manual_fork_session_forwards_ticket_without_adopting_source_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(tmp_path),
            "-c",
            "user.name=test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "--allow-empty",
            "-qm",
            "baseline",
        ],
        check=True,
    )
    monkeypatch.setattr(workflow, "find_run_for_identity_token", lambda _, **kw: None)
    monkeypatch.setattr(workflow, "lookup_run", lambda _: None)
    from vibecrafted_core.workflow_runtime import native_resume_argv

    monkeypatch.setattr(
        workflow,
        "_verified_native_resume_command",
        lambda agent, session, **_controls: (
            native_resume_argv(agent, session),
            "probe_confirmed",
            "test",
            workflow.resolve_execution_controls(agent),
        ),
    )
    captured: dict[str, object] = {}

    def launch(spec: object, source: object, **kwargs: object) -> dict[str, object]:
        captured["env"] = kwargs["env"]
        captured["argv"] = kwargs["worker_command_override"]
        return {"accepted": True, "run_id": spec.run_id}

    monkeypatch.setattr(workflow, "launch_workflow", launch)
    ticket = "0123456789abcdef01234567"
    result = workflow.manual_fork_session(
        "grok",
        "source-native",
        tmp_path,
        prompt="child work",
        root=tmp_path,
        env={
            "X9BUS_LAUNCH_TICKET": ticket,
            "VIBECRAFTED_AGENT_SESSION_ID": "source-native",
        },
    )
    assert result["accepted"], result
    env = captured["env"]
    assert env["X9BUS_LAUNCH_TICKET"] == ticket
    assert env["VIBECRAFTED_AGENT_SESSION_ID"] == ""
    assert env["VIBECRAFTED_FORK_SOURCE_SESSION_ID"] == "source-native"
    assert "--fork-session" in captured["argv"]


def test_fork_ticket_redeems_only_against_isolated_child_session(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    run_dir = tmp_path / "cp" / "runtime_runs" / "fork-ticket-child"
    run_dir.mkdir(parents=True)
    meta_path = run_dir / "meta.json"
    parent_session = "source-native-parent"
    child_session = "child-provider-uuid-42"
    meta_path.write_text(
        json.dumps(
            {
                "run_id": "fork-ticket-child",
                "agent": "grok",
                "native_fork": True,
                "fork_source_session_id": parent_session,
            }
        ),
        encoding="utf-8",
    )
    ticket = "0123456789abcdef01234567"
    bridge_home = tmp_path / "bridge"
    monkeypatch.setattr(
        "vibecrafted_core.supervisor_async.control_plane_home", lambda: tmp_path / "cp"
    )
    monkeypatch.setattr(
        "vibecrafted_core.supervisor_async.shutil.which",
        lambda name: "/usr/local/bin/x9bus" if name == "x9bus" else None,
    )
    redeem_calls: list[list[str]] = []
    real_run = subprocess.run

    def _fake_run(argv: list[str], **kw: object) -> object:
        if argv and "--redeem-ticket" in argv:
            redeem_calls.append(list(argv))
            return SimpleNamespace(
                returncode=0, stdout='{"state":"attached"}', stderr=""
            )
        return real_run(argv, **kw)

    monkeypatch.setattr("vibecrafted_core.supervisor_async.subprocess.run", _fake_run)
    sup = AsyncSupervisor()
    handle = AsyncRunHandle(
        run_id="fork-ticket-child",
        command=("grok",),
        root=tmp_path,
        process=MagicMock(),
        started_at=MagicMock(),
        meta_path=meta_path,
        agent="grok",
        stream_session_id=parent_session,
        stream_session_source="provider_stream",
        parent_sessions={"fork_source_session_id": parent_session},
        bus_launch_ticket=ticket,
        bus_bridge_home=str(bridge_home),
    )
    sup._publish_stream_session_identity(handle)
    assert redeem_calls == []
    handle.stream_session_id = child_session
    sup._publish_stream_session_identity(handle)
    assert redeem_calls == [
        [
            "/usr/local/bin/x9bus",
            "--redeem-ticket",
            ticket,
            "--provider",
            "grok",
            "--session",
            child_session,
            "--bridge-home",
            str(bridge_home),
        ]
    ]
    assert handle.bus_ticket_redeemed is True
