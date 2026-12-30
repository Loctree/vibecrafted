"""Tests for OMP usage_history native quota collection, drain telemetry, and SDK routing."""

from __future__ import annotations

import json
import sqlite3
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from vibecrafted_core import cli, routing
from vibecrafted_core.runtime.telemetry import native_quota


def _make_omp_db(path: Path, now_s: float) -> Path:
    conn = sqlite3.connect(path)
    conn.execute(
        """
        CREATE TABLE usage_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            recorded_at INTEGER NOT NULL,
            provider TEXT NOT NULL,
            account_key TEXT NOT NULL,
            email TEXT,
            account_id TEXT,
            limit_id TEXT NOT NULL,
            label TEXT NOT NULL,
            window_label TEXT,
            used_fraction REAL,
            status TEXT,
            resets_at INTEGER
        )
        """
    )
    now_ms = int(now_s * 1000)
    two_hours_ago_ms = int((now_s - 7200) * 1000)
    reset_future_ms = int((now_s + 14 * 3600) * 1000)
    rows = [
        # Codex draining: 0.70 -> 0.82 over 2h = 6%/h burn rate, 18% left
        (
            two_hours_ago_ms,
            "openai-codex",
            "acct-1",
            "founder@vetcoders.io",
            "acc1",
            "codex:7d",
            "7 days",
            "7 days",
            0.70,
            "ok",
            reset_future_ms,
        ),
        (
            now_ms - 60_000,
            "openai-codex",
            "acct-1",
            "founder@vetcoders.io",
            "acc1",
            "codex:7d",
            "7 days",
            "7 days",
            0.82,
            "ok",
            reset_future_ms,
        ),
        # Claude fresh & idle (0% used)
        (
            now_ms - 120_000,
            "anthropic",
            "acct-c",
            "founder@vetcoders.io",
            "acc-c",
            "claude:7d",
            "Claude 7 Day",
            "7 Day",
            0.0,
            "ok",
            reset_future_ms,
        ),
        # Cursor fresh weekly (0% used) -> pool must map to anysphere
        (
            now_ms - 120_000,
            "cursor",
            "acct-cur",
            "founder@vetcoders.io",
            "acc-cur",
            "cursor:weekly",
            "Cursor Models",
            "Weekly",
            0.0,
            "ok",
            reset_future_ms,
        ),
        # Antigravity exhausted across both independent pools (100% used)
        (
            now_ms - 120_000,
            "google-antigravity",
            "acct-g",
            "founder@vetcoders.io",
            "acc-g",
            "agy:weekly",
            "Gemini",
            "Weekly",
            1.0,
            "exhausted",
            reset_future_ms,
        ),
        (
            now_ms - 120_000,
            "google-antigravity",
            "acct-g",
            "founder@vetcoders.io",
            "acc-g",
            "agy:claude-gpt:weekly",
            "Claude and GPT",
            "Weekly",
            1.0,
            "exhausted",
            reset_future_ms,
        ),
    ]
    conn.executemany(
        """
        INSERT INTO usage_history (
            recorded_at, provider, account_key, email, account_id,
            limit_id, label, window_label, used_fraction, status, resets_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        rows,
    )
    conn.commit()
    conn.close()
    return path


def test_collect_omp_usage_history_computes_burn_rate_and_pools(tmp_path: Path) -> None:
    now_s = time.time()
    db = _make_omp_db(tmp_path / "agent.db", now_s)

    codex = native_quota.collect_omp_usage_history("codex", db_path=db, now=now_s)
    assert codex["status"] == "observed"
    assert codex["scope"]["pool"] == "openai"
    assert len(codex["windows"]) == 1
    win = codex["windows"][0]
    assert win["used_ratio"] == 0.82
    assert win["remaining_ratio"] == 0.18
    assert win["stale"] is False
    assert win["burn_rate_pct_per_hour"] is not None
    assert 5.5 <= win["burn_rate_pct_per_hour"] <= 6.5
    assert (
        win["eta_exhaustion_seconds"] is not None and win["eta_exhaustion_seconds"] > 0
    )

    cursor = native_quota.collect_omp_usage_history("cursor", db_path=db, now=now_s)
    assert cursor["status"] == "observed"
    assert cursor["scope"]["pool"] == "anysphere"
    assert cursor["windows"][0]["remaining_ratio"] == 1.0


def test_compute_drain_metrics_classifies_states() -> None:
    now_s = time.time()
    exhausted = native_quota.compute_drain_metrics(
        "agy",
        [{"remaining_ratio": 0.0, "resets_at": int(now_s + 3600), "stale": False}],
        now=now_s,
    )
    assert exhausted["state"] == "exhausted"
    assert exhausted["routable"] is False
    assert exhausted["recommended_action"] == "hold_until_reset"

    draining = native_quota.compute_drain_metrics(
        "codex",
        [
            {
                "remaining_ratio": 0.20,
                "resets_at": int(now_s + 14 * 3600),
                "burn_rate_pct_per_hour": 4.0,
                "eta_exhaustion_seconds": 18000,
                "stale": False,
            }
        ],
        now=now_s,
    )
    assert draining["state"] == "draining"
    assert draining["routable"] is True
    assert draining["recommended_action"] == "throttle"


def test_routing_ranks_headroom_and_emits_draining_alerts(tmp_path: Path) -> None:
    now_s = time.time()
    db = _make_omp_db(tmp_path / "agent.db", now_s)
    board = routing._local_board(home=tmp_path / "vc-home", omp_db_path=db)

    alerts = routing.draining_alerts(board=board)
    alert_by_agent = {a["agent"]: a for a in alerts}
    assert "agy" in alert_by_agent
    assert alert_by_agent["agy"]["severity"] == "blocked"
    assert "codex" in alert_by_agent
    assert alert_by_agent["codex"]["severity"] in {"warning", "critical"}

    heavy = routing.evaluate_fleet_routing(task_class="heavy", board=board)
    assert heavy["schema"] == routing.ROUTING_SCHEMA
    assert heavy["recommended_agent"] == "claude"
    assert "agy" not in heavy["fallback_chain"]

    light = routing.evaluate_fleet_routing(
        task_class="light",
        candidates=["claude", "codex", "cursor", "agy"],
        board=board,
    )
    assert light["recommended_agent"] == "cursor"
    assert (
        routing.pick_agent(
            task_class="light", candidates=["claude", "cursor"], board=board
        )
        == "cursor"
    )


def test_cli_route_and_drain_json(tmp_path: Path, monkeypatch, capsys) -> None:
    now_s = time.time()
    db = _make_omp_db(tmp_path / "agent.db", now_s)
    monkeypatch.setenv("VIBECRAFTED_OMP_AGENT_DB", str(db))
    monkeypatch.setenv("VIBECRAFTED_HOME", str(tmp_path / "vc-home"))
    monkeypatch.setenv("VIBECRAFTED_SERVER_URL", "http://127.0.0.1:1")

    rc = cli.main(["route", "--task-class", "light", "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["schema"] == routing.ROUTING_SCHEMA
    assert payload["recommended_agent"] in {"cursor", "grok", "kimi"}
    assert len(payload["draining_alerts"]) >= 1

    rc2 = cli.main(["drain", "--json"])
    assert rc2 == 0
    drain_payload = json.loads(capsys.readouterr().out)
    assert drain_payload["schema"] == routing.DRAIN_SCHEMA
    assert drain_payload["draining_count"] >= 1


def test_auxiliary_extra_usage_and_stale_windows_never_false_exhaust_claude(
    tmp_path: Path,
) -> None:
    now_s = time.time()
    # 1. Exhausted auxiliary Extra Usage must not mask an available 7d subscription window
    active_drain = native_quota.compute_drain_metrics(
        "claude",
        [
            {
                "id": "anthropic:7d",
                "label": "Claude 7 Day",
                "remaining_ratio": 0.92,
                "window_minutes": 10080,
                "resets_at": int(now_s + 86400),
                "stale": False,
            },
            {
                "id": "anthropic:extra",
                "label": "Claude Extra Usage",
                "remaining_ratio": 0.0,
                "window_minutes": 0,
                "resets_at": None,
                "stale": False,
            },
        ],
        now=now_s,
    )
    assert active_drain["state"] in {"idle", "steady"}
    assert active_drain["routable"] is True
    assert active_drain["routing_score"] >= 80

    # 2. All-stale windows + stale pre-baked drain on disk must yield stale/routable, never exhausted
    vc_home = tmp_path / "vc-home"
    claude_dir = vc_home / "telemetry" / "claude"
    claude_dir.mkdir(parents=True)
    (claude_dir / "quota.json").write_text(
        json.dumps(
            {
                "quota": {
                    "windows": [
                        {
                            "id": "anthropic:7d",
                            "label": "Claude 7 Day",
                            "used_ratio": 0.0,
                            "remaining_ratio": 1.0,
                            "window_minutes": 10080,
                            "resets_at": int(now_s - 3600),
                            "stale": True,
                        },
                        {
                            "id": "anthropic:extra",
                            "label": "Claude Extra Usage",
                            "used_ratio": 1.0,
                            "remaining_ratio": 0.0,
                            "window_minutes": 0,
                            "resets_at": None,
                            "stale": True,
                        },
                    ],
                    "drain": {
                        "state": "exhausted",
                        "routable": False,
                        "routing_score": 0,
                    },
                }
            }
        ),
        encoding="utf-8",
    )
    board = routing._local_board(
        agents=["claude"], home=vc_home, omp_db_path=tmp_path / "missing.db"
    )
    decision = routing.evaluate_fleet_routing(candidates=["claude"], board=board)
    assert decision["recommended_agent"] == "claude"
    cand = decision["candidates"][0]
    assert cand["routable"] is True
    assert cand["drain_state"] == "stale"


def test_cli_route_tier_ranks_and_gates_models_from_telemetry(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    vc_home = tmp_path / "vc-home"
    caps_file = tmp_path / "caps.json"
    caps_file.write_text(
        json.dumps(
            {
                "providers": {
                    "claude": {"available": True},
                    "codex": {"available": True},
                    "agy": {"available": True},
                    "grok": {"available": True},
                }
            }
        ),
        encoding="utf-8",
    )
    snap = tmp_path / "telemetry.json"
    snap.write_text(
        json.dumps(
            {
                "providers": {
                    "claude": {
                        "remaining_ratio": 0.0,
                        "stale": False,
                        "window_id": "anthropic:5h",
                    },
                    "codex": {
                        "remaining_ratio": 0.88,
                        "stale": False,
                        "window_id": "codex:7d",
                    },
                    "agy": {
                        "remaining_ratio": 0.75,
                        "stale": False,
                        "window_id": "agy:weekly",
                    },
                    "grok": {
                        "remaining_ratio": 0.95,
                        "stale": False,
                        "window_id": "grok:daily",
                    },
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("VIBECRAFTED_HOME", str(vc_home))
    monkeypatch.setenv("X9RUN_HOME", str(vc_home))
    monkeypatch.setenv("X9RUN_CAPABILITIES_FILE", str(caps_file))
    monkeypatch.setenv("X9RUN_TELEMETRY_FILE", str(snap))

    rc = cli.main(["route", "--tier", "profesor", "--json"])
    assert rc == 1  # claude slot in profesor is quota-blocked
    payload = json.loads(capsys.readouterr().out)
    assert payload["schema"] == routing.MODEL_ROUTING_SCHEMA
    assert any(s.startswith("claude:") for s in payload["blocked_slots"])
    assert all(not s.startswith("claude:") for s in payload["recommended_slots"])


_SAMPLE_TOKSCALE_USAGE = [
    {
        "provider": "Claude",
        "plan": "Max 20x",
        "email": None,
        "metrics": [
            {
                "label": "Weekly",
                "used_percent": 37.0,
                "remaining_percent": 63.0,
                "remaining_label": None,
                "resets_at": "2027-01-05T01:00:00+00:00",
            },
            {
                "label": "Fable",
                "used_percent": 20.0,
                "remaining_percent": 80.0,
                "remaining_label": None,
                "resets_at": "2027-01-05T01:00:00+00:00",
            },
        ],
        "freshness": {"fetched_at": 1798599403, "stale": False},
    },
    {
        "provider": "Codex",
        "plan": "Pro",
        "metrics": [
            {
                "label": "Weekly",
                "used_percent": 2.0,
                "remaining_percent": 98.0,
                "resets_at": "2027-01-06T01:41:55+00:00",
            }
        ],
    },
    {
        "provider": "Copilot",
        "plan": "Individual",
        "metrics": [
            {
                "label": "Chat",
                "used_percent": 0.0,
                "remaining_percent": 100.0,
                "resets_at": "2027-01-01",
            },
            {
                "label": "Completions",
                "used_percent": 0.0,
                "remaining_percent": 100.0,
                "resets_at": "2027-01-01",
            },
            {
                "label": "Premium",
                "used_percent": 100.0,
                "remaining_percent": 0.0,
                "resets_at": "2027-01-01",
            },
        ],
    },
    {
        "provider": "Grok",
        "metrics": [
            {
                "label": "Weekly",
                "used_percent": 26.0,
                "remaining_percent": 74.0,
                "resets_at": "2027-01-03T21:49:59.253+00:00",
            }
        ],
    },
]

_SAMPLE_AGY_USAGE_TEXT = (
    "\r⠋ Fetching usage...\r⠙ Fetching usage...\r\x1b[32mQuota:\x1b[0m\n"
    "Gemini Models          Weekly Limit Remaining     66%   2027-01-05 09:48 CET\n"
    "Gemini Models          Five Hour Limit Remaining  84%   2026-12-30 07:27 CET\n"
    "Claude and GPT models  Weekly Limit Remaining     100%  \n"
    "Claude and GPT models  Five Hour Limit Remaining  100%  \n"
)


def test_server_base_url_discovers_guardian_execution_json_and_respects_precedence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("VIBECRAFTED_SERVER_URL", raising=False)
    monkeypatch.delenv("VIBECRAFTED_SERVER_PORT", raising=False)
    server_dir = tmp_path / "server"
    server_dir.mkdir(parents=True)
    guardian_file = server_dir / "guardian.execution.json"
    guardian_file.write_text(
        json.dumps(
            {
                "schema": "vibecrafted.supervisor-guardian.v1",
                "ready": True,
                "server_url": "http://127.0.0.1:3024/",
            }
        ),
        encoding="utf-8",
    )

    assert routing._server_base_url(home=tmp_path) == "http://127.0.0.1:3024"
    assert (
        routing._server_base_url("http://127.0.0.1:9999/", home=tmp_path)
        == "http://127.0.0.1:9999"
    )

    monkeypatch.setenv("VIBECRAFTED_SERVER_PORT", "18080")
    assert routing._server_base_url(home=tmp_path) == "http://127.0.0.1:18080"

    monkeypatch.setenv("VIBECRAFTED_SERVER_URL", "http://127.0.0.1:19090/")
    assert routing._server_base_url(home=tmp_path) == "http://127.0.0.1:19090"

    monkeypatch.delenv("VIBECRAFTED_SERVER_URL")
    monkeypatch.delenv("VIBECRAFTED_SERVER_PORT")

    # Non-ready or non-HTTP guardian entries must fall back cleanly.
    guardian_file.write_text(
        json.dumps({"ready": False, "server_url": "http://127.0.0.1:3024"}),
        encoding="utf-8",
    )
    assert routing._server_base_url(home=tmp_path) == "http://127.0.0.1:19432"

    guardian_file.write_text(
        json.dumps({"ready": True, "server_url": "file:///etc/passwd"}),
        encoding="utf-8",
    )
    assert routing._server_base_url(home=tmp_path) == "http://127.0.0.1:19432"


def test_parse_tokscale_usage_json_extracts_live_provider_windows() -> None:
    now_s = 1798599500.0  # 2026-12-30 UTC
    parsed = routing.parse_tokscale_usage_json(_SAMPLE_TOKSCALE_USAGE, now=now_s)

    assert set(parsed) >= {"claude", "codex", "copilot", "grok"}
    claude_windows = parsed["claude"]
    assert len(claude_windows) == 2
    by_label = {str(w["label"]).lower(): w for w in claude_windows}
    weekly = next(w for k, w in by_label.items() if "weekly" in k)
    fable = next(w for k, w in by_label.items() if "fable" in k)
    assert weekly["remaining_ratio"] == pytest.approx(0.63)
    assert weekly["used_ratio"] == pytest.approx(0.37)
    assert weekly["stale"] is False
    assert isinstance(weekly["resets_at"], int)
    assert fable["remaining_ratio"] == pytest.approx(0.80)
    assert fable["stale"] is False

    assert parsed["codex"][0]["remaining_ratio"] == pytest.approx(0.98)
    assert parsed["grok"][0]["remaining_ratio"] == pytest.approx(0.74)

    copilot_premium = next(
        w for w in parsed["copilot"] if "premium" in str(w["label"]).lower()
    )
    assert copilot_premium["remaining_ratio"] == pytest.approx(0.0)
    assert isinstance(copilot_premium["resets_at"], int)

    for wins in parsed.values():
        for win in wins:
            assert not native_quota._is_auxiliary_credit_window(win)


def test_parse_agy_usage_text_strips_spinner_and_extracts_windows() -> None:
    now_s = 1798599500.0  # 2026-12-30 02:58 UTC
    windows = routing.parse_agy_usage_text(_SAMPLE_AGY_USAGE_TEXT, now=now_s)

    assert len(windows) == 4
    gemini_weekly = next(
        w
        for w in windows
        if "gemini" in str(w["label"]).lower() and "weekly" in str(w["label"]).lower()
    )
    gemini_5h = next(
        w
        for w in windows
        if "gemini" in str(w["label"]).lower()
        and ("five hour" in str(w["label"]).lower() or "5h" in str(w["id"]).lower())
    )
    assert gemini_weekly["remaining_ratio"] == pytest.approx(0.66)
    assert gemini_weekly["used_ratio"] == pytest.approx(0.34)
    assert gemini_weekly["window_minutes"] == 10080
    assert gemini_weekly["stale"] is False
    assert isinstance(gemini_weekly["resets_at"], int)

    assert gemini_5h["remaining_ratio"] == pytest.approx(0.84)
    assert gemini_5h["window_minutes"] == 300
    assert gemini_5h["stale"] is False

    # Non-TTY piped `agy usage` emits TSV rows with ISO-8601 UTC reset stamps.
    piped_tsv = (
        "Gemini Models\tWeekly Limit Remaining\t65%\t2027-01-05T08:48:00Z\n"
        "Gemini Models\tFive Hour Limit Remaining\t80%\t2026-12-30T06:27:38Z\n"
        "Claude and GPT models\tWeekly Limit Remaining\t100%\t\n"
    )
    tsv_windows = routing.parse_agy_usage_text(piped_tsv, now=now_s)
    assert len(tsv_windows) == 3
    tsv_weekly = next(
        w
        for w in tsv_windows
        if w["window_minutes"] == 10080 and "gemini" in w["label"].lower()
    )
    assert tsv_weekly["remaining_ratio"] == pytest.approx(0.65)
    assert isinstance(tsv_weekly["resets_at"], int)
    assert tsv_weekly["resets_at"] == 1799138880
    assert tsv_weekly["stale"] is False


def test_fetch_quota_board_refresh_overlays_live_cli_quotas_only_when_refresh_true(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now_dt = datetime.now(UTC)
    now_s = now_dt.timestamp()
    resets_5d = (now_dt + timedelta(days=5)).replace(microsecond=0).isoformat()
    resets_6d = (now_dt + timedelta(days=6)).replace(microsecond=0).isoformat()
    resets_3d = (now_dt + timedelta(days=3)).replace(microsecond=0).isoformat()
    resets_2d_date = (now_dt + timedelta(days=2)).strftime("%Y-%m-%d")
    agy_weekly_dt = (now_dt + timedelta(days=5)).strftime("%Y-%m-%d %H:%M UTC")
    agy_5h_dt = (now_dt + timedelta(hours=4)).strftime("%Y-%m-%d %H:%M UTC")

    live_tokscale_payload = [
        {
            "provider": "Claude",
            "plan": "Max 20x",
            "email": None,
            "metrics": [
                {
                    "label": "Weekly",
                    "used_percent": 37.0,
                    "remaining_percent": 63.0,
                    "remaining_label": None,
                    "resets_at": resets_5d,
                },
                {
                    "label": "Fable",
                    "used_percent": 20.0,
                    "remaining_percent": 80.0,
                    "remaining_label": None,
                    "resets_at": resets_5d,
                },
            ],
            "freshness": {"fetched_at": int(now_s) - 30, "stale": False},
        },
        {
            "provider": "Codex",
            "plan": "Pro",
            "metrics": [
                {
                    "label": "Weekly",
                    "used_percent": 2.0,
                    "remaining_percent": 98.0,
                    "resets_at": resets_6d,
                }
            ],
        },
        {
            "provider": "Copilot",
            "plan": "Individual",
            "metrics": [
                {
                    "label": "Chat",
                    "used_percent": 0.0,
                    "remaining_percent": 100.0,
                    "resets_at": resets_2d_date,
                },
                {
                    "label": "Completions",
                    "used_percent": 0.0,
                    "remaining_percent": 100.0,
                    "resets_at": resets_2d_date,
                },
                {
                    "label": "Premium",
                    "used_percent": 100.0,
                    "remaining_percent": 0.0,
                    "resets_at": resets_2d_date,
                },
            ],
        },
        {
            "provider": "Grok",
            "metrics": [
                {
                    "label": "Weekly",
                    "used_percent": 26.0,
                    "remaining_percent": 74.0,
                    "resets_at": resets_3d,
                }
            ],
        },
    ]
    live_agy_text = (
        "\r⠋ Fetching usage...\r\x1b[32mQuota:\x1b[0m\n"
        f"Gemini Models          Weekly Limit Remaining     66%   {agy_weekly_dt}\n"
        f"Gemini Models          Five Hour Limit Remaining  84%   {agy_5h_dt}\n"
        "Claude and GPT models  Weekly Limit Remaining     100%  \n"
        "Claude and GPT models  Five Hour Limit Remaining  100%  \n"
    )

    vc_home = tmp_path / "vc-home"
    claude_dir = vc_home / "telemetry" / "claude"
    claude_dir.mkdir(parents=True)
    (claude_dir / "quota.json").write_text(
        json.dumps(
            {
                "quota": {
                    "windows": [
                        {
                            "id": "anthropic:7d",
                            "label": "Claude 7 Day",
                            "used_ratio": 1.0,
                            "remaining_ratio": 0.0,
                            "window_minutes": 10080,
                            "resets_at": int(now_s - 3600),
                            "stale": True,
                        }
                    ]
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.delenv("VIBECRAFTED_LIVE_CLI_QUOTA_DISABLE", raising=False)

    calls: list[list[str]] = []

    def fake_runner(cmd: list[str], *, timeout: float) -> tuple[int, str, str]:
        calls.append(list(cmd))
        prog = Path(cmd[0]).name
        if prog == "tokscale":
            return 0, json.dumps(live_tokscale_payload), ""
        if prog == "agy":
            return 0, live_agy_text, ""
        return 127, "", "not found"

    # 1. refresh=False MUST NEVER invoke live CLIs.
    offline_board = routing.fetch_quota_board(
        refresh=False,
        home=vc_home,
        omp_db_path=tmp_path / "missing.db",
        cli_runner=fake_runner,
    )
    assert calls == []
    offline_by_id = {row["id"]: row for row in offline_board["agents"]}
    assert offline_by_id["claude"]["state"] == "stale"

    # 2. refresh=True overlays fresh live tokscale + agy windows over stale files.
    live_board = routing.fetch_quota_board(
        refresh=True,
        home=vc_home,
        omp_db_path=tmp_path / "missing.db",
        cli_runner=fake_runner,
    )
    assert any(Path(cmd[0]).name == "tokscale" for cmd in calls)
    assert any(Path(cmd[0]).name == "agy" for cmd in calls)

    live_by_id = {row["id"]: row for row in live_board["agents"]}
    assert live_by_id["claude"]["state"] == "ok"
    assert any(
        "fable" in str(b["label"]).lower()
        and b["remaining_ratio"] == pytest.approx(0.80)
        for b in live_by_id["claude"]["bars"]
    )
    assert live_by_id["codex"]["state"] == "ok"
    assert live_by_id["codex"]["bars"][0]["remaining_ratio"] == pytest.approx(0.98)
    assert live_by_id["grok"]["state"] == "ok"
    assert live_by_id["grok"]["bars"][0]["remaining_ratio"] == pytest.approx(0.74)
    assert live_by_id["agy"]["state"] == "ok"
    assert min(
        b["remaining_ratio"] for b in live_by_id["agy"]["bars"]
    ) == pytest.approx(0.66)
    assert live_by_id["copilot"]["state"] == "exhausted"

    # 3. Opt-out env var suppresses live CLI overlay even on refresh=True.
    calls.clear()
    monkeypatch.setenv("VIBECRAFTED_LIVE_CLI_QUOTA_DISABLE", "1")
    routing.fetch_quota_board(
        refresh=True,
        home=vc_home,
        omp_db_path=tmp_path / "missing.db",
        cli_runner=fake_runner,
    )
    assert calls == []


def test_x9run_and_x9eval_ops_extract_claude_fable_from_quota_board_bars(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from runpy import run_path

    from vibecrafted_core.package_resources import resource_path

    vc_home = tmp_path / "vc-home"
    vc_home.mkdir()
    caps = tmp_path / "caps.json"
    caps.write_text(
        json.dumps(
            {
                "providers": {
                    "claude": {"available": True},
                    "codex": {"available": True},
                    "agy": {"available": True},
                    "grok": {"available": True},
                }
            }
        ),
        encoding="utf-8",
    )
    cfg = tmp_path / "x9run.toml"
    cfg.write_text(
        '[agents.claude]\nmodels = ["claude-fable-5-1", "claude-opus-5-5"]\n'
        '[agents.codex]\nmodels = ["gpt-6.3-astra"]\n',
        encoding="utf-8",
    )
    board = {
        "schema": "vibecrafted.quota-dashboard.v1",
        "agents": [
            {
                "id": "claude",
                "bars": [
                    {
                        "id": "tokscale:claude:weekly",
                        "label": "Claude Weekly",
                        "remaining_ratio": 0.63,
                        "window_minutes": 10080,
                        "stale": False,
                    },
                    {
                        "id": "tokscale:claude:fable",
                        "label": "Claude Fable",
                        "remaining_ratio": 0.45,
                        "window_minutes": 10080,
                        "stale": False,
                    },
                ],
            },
            {
                "id": "codex",
                "bars": [
                    {
                        "id": "tokscale:codex:weekly",
                        "label": "Codex Weekly",
                        "remaining_ratio": 0.98,
                        "window_minutes": 10080,
                        "stale": False,
                    }
                ],
            },
        ],
    }
    monkeypatch.setenv("VIBECRAFTED_HOME", str(vc_home))
    monkeypatch.setenv("X9RUN_HOME", str(vc_home))
    monkeypatch.setenv("VIBECRAFTED_OMP_AGENT_DB", str(tmp_path / "missing.db"))
    monkeypatch.delenv("X9RUN_TELEMETRY_FILE", raising=False)
    monkeypatch.delenv("X9EVAL_TELEMETRY_FILE", raising=False)

    for skill_name, script_name in (
        ("x9run", "x9run_ops.py"),
        ("x9eval", "x9eval_ops.py"),
    ):
        ns = run_path(str(resource_path("skills", skill_name, "scripts", script_name)))
        decision = ns["evaluate_model_routing"](
            selection="claude:claude-fable-5-1,claude:claude-opus-5-5,codex:gpt-6.3-astra",
            config_path=str(cfg),
            state_home=str(vc_home),
            quota_board=board,
            capabilities_file=str(caps),
        )
        by_slot = {row["slot"]: row for row in decision["slots"]}
        assert by_slot["claude:claude-fable-5-1"]["status"] == "eligible", skill_name
        assert by_slot["claude:claude-fable-5-1"]["remaining_ratio"] == pytest.approx(
            0.45
        ), skill_name
        assert by_slot["claude:claude-opus-5-5"]["remaining_ratio"] == pytest.approx(
            0.63
        ), skill_name


def test_multipool_exhaustion_or_critical_does_not_disable_healthy_sibling_pool(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Karol & Adrian review counterexamples: a single model pool at 0% or 8%
    must never disable or drop to critical an agent whose sibling pool has headroom.
    """
    from runpy import run_path

    from vibecrafted_core.package_resources import resource_path

    now_s = time.time()
    future_reset = int(now_s + 86400)

    # 1. Claude: Fable at 0% or 8% while Weekly is 63% -> claude stays routable & steady
    for fable_rem in (0.0, 0.08):
        board = {
            "schema": "vibecrafted.quota-dashboard.v1",
            "agents": [
                {
                    "id": "claude",
                    "agent": "claude",
                    "state": "ok",
                    "bars": [
                        {
                            "id": "tokscale:claude:weekly",
                            "label": "Claude Weekly",
                            "ratio": 0.37,
                            "remaining_ratio": 0.63,
                            "window_minutes": 10080,
                            "resets_at": future_reset,
                            "stale": False,
                        },
                        {
                            "id": "tokscale:claude:fable",
                            "label": "Claude Fable",
                            "ratio": round(1.0 - fable_rem, 4),
                            "remaining_ratio": fable_rem,
                            "window_minutes": 10080,
                            "resets_at": future_reset,
                            "stale": False,
                        },
                    ],
                }
            ],
        }
        decision = routing.evaluate_fleet_routing(candidates=["claude"], board=board)
        cand = decision["candidates"][0]
        assert cand["routable"] is True, fable_rem
        assert cand["drain_state"] == "steady", fable_rem
        assert cand["remaining_ratio"] == pytest.approx(0.63), fable_rem
        assert cand["routing_score"] >= 60, fable_rem

    # Claude: Weekly at 0% -> account pool exhausted -> claude unroutable
    claude_all_zero = native_quota.compute_drain_metrics(
        "claude",
        [
            {
                "id": "tokscale:claude:weekly",
                "label": "Claude Weekly",
                "remaining_ratio": 0.0,
                "window_minutes": 10080,
                "resets_at": future_reset,
                "stale": False,
            },
            {
                "id": "tokscale:claude:fable",
                "label": "Claude Fable",
                "remaining_ratio": 0.0,
                "window_minutes": 10080,
                "resets_at": future_reset,
                "stale": False,
            },
        ],
        now=now_s,
    )
    assert claude_all_zero["state"] == "exhausted"
    assert claude_all_zero["routable"] is False

    # 2. AGY: Gemini 5h at 0% or 8% while Claude/GPT pool is 100% -> agy stays routable & healthy
    for gemini_5h_rem in (0.0, 0.08):
        board = {
            "schema": "vibecrafted.quota-dashboard.v1",
            "agents": [
                {
                    "id": "agy",
                    "agent": "agy",
                    "state": "ok",
                    "bars": [
                        {
                            "id": "agy:gemini-models:weekly",
                            "label": "Gemini Models Weekly",
                            "ratio": 0.35,
                            "remaining_ratio": 0.65,
                            "window_minutes": 10080,
                            "resets_at": future_reset,
                            "stale": False,
                        },
                        {
                            "id": "agy:gemini-models:five-hour",
                            "label": "Gemini Models Five Hour",
                            "ratio": round(1.0 - gemini_5h_rem, 4),
                            "remaining_ratio": gemini_5h_rem,
                            "window_minutes": 300,
                            "resets_at": future_reset,
                            "stale": False,
                        },
                        {
                            "id": "agy:claude-and-gpt-models:weekly",
                            "label": "Claude and GPT models Weekly",
                            "ratio": 0.0,
                            "remaining_ratio": 1.0,
                            "window_minutes": 10080,
                            "resets_at": None,
                            "stale": False,
                        },
                        {
                            "id": "agy:claude-and-gpt-models:five-hour",
                            "label": "Claude and GPT models Five Hour",
                            "ratio": 0.0,
                            "remaining_ratio": 1.0,
                            "window_minutes": 300,
                            "resets_at": None,
                            "stale": False,
                        },
                    ],
                }
            ],
        }
        decision = routing.evaluate_fleet_routing(candidates=["agy"], board=board)
        cand = decision["candidates"][0]
        assert cand["routable"] is True, gemini_5h_rem
        assert cand["drain_state"] in {"idle", "steady"}, gemini_5h_rem
        assert cand["routing_score"] >= 90, gemini_5h_rem

    # AGY: ALL pools exhausted -> agy unroutable
    agy_all_zero = native_quota.compute_drain_metrics(
        "agy",
        [
            {
                "id": "agy:gemini-models:five-hour",
                "label": "Gemini Models Five Hour",
                "remaining_ratio": 0.0,
                "window_minutes": 300,
                "resets_at": future_reset,
                "stale": False,
            },
            {
                "id": "agy:claude-and-gpt-models:five-hour",
                "label": "Claude and GPT models Five Hour",
                "remaining_ratio": 0.0,
                "window_minutes": 300,
                "resets_at": future_reset,
                "stale": False,
            },
        ],
        now=now_s,
    )
    assert agy_all_zero["state"] == "exhausted"
    assert agy_all_zero["routable"] is False

    # 3. Model-level routing (x9run_ops & x9eval_ops): blocks ONLY the exhausted model pool
    vc_home = tmp_path / "vc-home"
    vc_home.mkdir()
    caps = tmp_path / "caps.json"
    caps.write_text(
        json.dumps(
            {
                "providers": {
                    "claude": {"available": True},
                    "agy": {"available": True},
                }
            }
        ),
        encoding="utf-8",
    )
    cfg = tmp_path / "x9run.toml"
    cfg.write_text(
        '[agents.claude]\nmodels = ["claude-fable-5-1", "claude-opus-5-5"]\n'
        '[agents.agy]\nmodels = ["gemini-4-neon-high"]\n',
        encoding="utf-8",
    )
    mixed_board = {
        "schema": "vibecrafted.quota-dashboard.v1",
        "agents": [
            {
                "id": "claude",
                "bars": [
                    {
                        "id": "tokscale:claude:weekly",
                        "label": "Claude Weekly",
                        "remaining_ratio": 0.63,
                        "window_minutes": 10080,
                        "stale": False,
                    },
                    {
                        "id": "tokscale:claude:fable",
                        "label": "Claude Fable",
                        "remaining_ratio": 0.0,
                        "window_minutes": 10080,
                        "stale": False,
                    },
                ],
            },
            {
                "id": "agy",
                "bars": [
                    {
                        "id": "agy:gemini-models:weekly",
                        "label": "Gemini Models Weekly",
                        "remaining_ratio": 0.65,
                        "window_minutes": 10080,
                        "stale": False,
                    },
                    {
                        "id": "agy:gemini-models:five-hour",
                        "label": "Gemini Models Five Hour",
                        "remaining_ratio": 0.0,
                        "window_minutes": 300,
                        "stale": False,
                    },
                    {
                        "id": "agy:claude-and-gpt-models:weekly",
                        "label": "Claude and GPT models Weekly",
                        "remaining_ratio": 1.0,
                        "window_minutes": 10080,
                        "stale": False,
                    },
                ],
            },
        ],
    }
    monkeypatch.setenv("VIBECRAFTED_HOME", str(vc_home))
    monkeypatch.setenv("X9RUN_HOME", str(vc_home))
    monkeypatch.setenv("VIBECRAFTED_OMP_AGENT_DB", str(tmp_path / "missing.db"))
    monkeypatch.delenv("X9RUN_TELEMETRY_FILE", raising=False)
    monkeypatch.delenv("X9EVAL_TELEMETRY_FILE", raising=False)

    for skill_name, script_name in (
        ("x9run", "x9run_ops.py"),
        ("x9eval", "x9eval_ops.py"),
    ):
        ns = run_path(str(resource_path("skills", skill_name, "scripts", script_name)))
        decision = ns["evaluate_model_routing"](
            selection="claude:claude-fable-5-1,claude:claude-opus-5-5,agy:gemini-4-neon-high",
            config_path=str(cfg),
            state_home=str(vc_home),
            quota_board=mixed_board,
            capabilities_file=str(caps),
        )
        by_slot = {row["slot"]: row for row in decision["slots"]}
        assert by_slot["claude:claude-fable-5-1"]["status"] == "blocked", skill_name
        assert by_slot["claude:claude-opus-5-5"]["status"] == "eligible", skill_name
        assert by_slot["claude:claude-opus-5-5"]["remaining_ratio"] == pytest.approx(
            0.63
        ), skill_name
        assert by_slot["agy:gemini-4-neon-high"]["status"] == "blocked", skill_name
        assert by_slot["agy:gemini-4-neon-high"]["remaining_ratio"] == pytest.approx(
            0.0
        ), skill_name


def test_overlay_merges_windows_preserves_server_5h_and_never_clobbers_fresh_with_stale() -> (
    None
):
    """Karol & Adrian review counterexamples: merging live CLI windows must
    never let stale CLI rows overwrite fresh server rows, must keep unmatched
    fresh server windows (such as 5h), and must preserve bar ``source``.
    """
    now_s = time.time()
    future_reset = int(now_s + 86400)

    def _fresh_server_board() -> dict:
        return {
            "schema": "vibecrafted.quota-dashboard.v1",
            "agents": [
                {
                    "id": "claude",
                    "agent": "claude",
                    "name": "Claude",
                    "present": True,
                    "state": "low",
                    "tokens": 1000,
                    "bars": [
                        {
                            "id": "anthropic:5h",
                            "label": "Claude 5 Hour",
                            "ratio": 0.98,
                            "remaining_ratio": 0.02,
                            "window_minutes": 300,
                            "resets_at": int(now_s + 3600),
                            "stale": False,
                            "source": "vc-server",
                        },
                        {
                            "id": "anthropic:7d",
                            "label": "Claude 7 Day",
                            "ratio": 0.60,
                            "remaining_ratio": 0.40,
                            "window_minutes": 10080,
                            "resets_at": future_reset,
                            "stale": False,
                            "source": "vc-server",
                        },
                    ],
                }
            ],
        }

    # Case 1: Stale tokscale Weekly (95% left, stale=True) must NOT replace fresh server 2% / 40%
    board_stale_cli = _fresh_server_board()
    routing._overlay_live_cli_windows(
        board_stale_cli,
        {
            "claude": [
                {
                    "id": "tokscale:claude:weekly",
                    "label": "Claude Weekly",
                    "used_ratio": 0.05,
                    "remaining_ratio": 0.95,
                    "window_minutes": 10080,
                    "resets_at": future_reset,
                    "stale": True,
                    "source": "tokscale.usage.cli",
                }
            ]
        },
    )
    claude_row = board_stale_cli["agents"][0]
    assert claude_row["drain"]["state"] == "critical"
    weekly_bar = next(b for b in claude_row["bars"] if b["window_minutes"] == 10080)
    five_h_bar = next(b for b in claude_row["bars"] if b["window_minutes"] == 300)
    assert weekly_bar["remaining_ratio"] == pytest.approx(0.40)
    assert weekly_bar["stale"] is False
    assert five_h_bar["remaining_ratio"] == pytest.approx(0.02)

    # Case 2: Fresh tokscale Weekly (63% left) updates Weekly AND preserves server's fresh 5h + source
    board_fresh_cli = _fresh_server_board()
    routing._overlay_live_cli_windows(
        board_fresh_cli,
        {
            "claude": [
                {
                    "id": "tokscale:claude:weekly",
                    "label": "Claude Weekly",
                    "used_ratio": 0.37,
                    "remaining_ratio": 0.63,
                    "window_minutes": 10080,
                    "resets_at": future_reset,
                    "stale": False,
                    "source": "tokscale.usage.cli",
                }
            ]
        },
    )
    claude_row2 = board_fresh_cli["agents"][0]
    bars_by_min = {b["window_minutes"]: b for b in claude_row2["bars"]}
    assert set(bars_by_min) == {300, 10080}
    assert bars_by_min[300]["remaining_ratio"] == pytest.approx(0.02)
    assert bars_by_min[300]["source"] == "vc-server"
    assert bars_by_min[10080]["remaining_ratio"] == pytest.approx(0.63)
    assert bars_by_min[10080]["source"] == "tokscale.usage.cli"
    assert claude_row2["drain"]["state"] == "critical"


def test_claude_fable_respects_exhausted_account_weekly_and_5h_in_x9run_and_x9eval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Karol PR #191 review #1: account-wide Claude limits (Weekly and 5h) cap
    all Claude models including Fable. Fable's own sub-limit can only tighten,
    never relax, an exhausted or tighter account-wide Claude window.
    """
    from runpy import run_path

    from vibecrafted_core.package_resources import resource_path

    vc_home = tmp_path / "vc-home"
    vc_home.mkdir()
    caps = tmp_path / "caps.json"
    caps.write_text(
        json.dumps({"providers": {"claude": {"available": True}}}),
        encoding="utf-8",
    )
    cfg = tmp_path / "x9run.toml"
    cfg.write_text(
        '[agents.claude]\nmodels = ["claude-fable-5-2", "claude-opus-5-6"]\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("VIBECRAFTED_HOME", str(vc_home))
    monkeypatch.setenv("X9RUN_HOME", str(vc_home))
    monkeypatch.setenv("VIBECRAFTED_OMP_AGENT_DB", str(tmp_path / "missing.db"))
    monkeypatch.delenv("X9RUN_TELEMETRY_FILE", raising=False)
    monkeypatch.delenv("X9EVAL_TELEMETRY_FILE", raising=False)

    scenarios = [
        (
            "account_weekly_zero",
            [
                {
                    "id": "tokscale:claude:weekly",
                    "label": "Claude Weekly",
                    "remaining_ratio": 0.0,
                    "window_minutes": 10080,
                    "stale": False,
                },
                {
                    "id": "tokscale:claude:fable",
                    "label": "Claude Fable",
                    "remaining_ratio": 0.80,
                    "window_minutes": 10080,
                    "stale": False,
                },
            ],
            "blocked",
            0.0,
            "blocked",
            0.0,
        ),
        (
            "account_5h_zero",
            [
                {
                    "id": "anthropic:5h",
                    "label": "Claude 5 Hour",
                    "remaining_ratio": 0.0,
                    "window_minutes": 300,
                    "stale": False,
                },
                {
                    "id": "tokscale:claude:weekly",
                    "label": "Claude Weekly",
                    "remaining_ratio": 0.63,
                    "window_minutes": 10080,
                    "stale": False,
                },
                {
                    "id": "tokscale:claude:fable",
                    "label": "Claude Fable",
                    "remaining_ratio": 0.80,
                    "window_minutes": 10080,
                    "stale": False,
                },
            ],
            "blocked",
            0.0,
            "blocked",
            0.0,
        ),
        (
            "account_tighter_than_fable",
            [
                {
                    "id": "tokscale:claude:weekly",
                    "label": "Claude Weekly",
                    "remaining_ratio": 0.40,
                    "window_minutes": 10080,
                    "stale": False,
                },
                {
                    "id": "tokscale:claude:fable",
                    "label": "Claude Fable",
                    "remaining_ratio": 0.80,
                    "window_minutes": 10080,
                    "stale": False,
                },
            ],
            "eligible",
            0.40,
            "eligible",
            0.40,
        ),
        (
            "fable_tighter_than_account",
            [
                {
                    "id": "tokscale:claude:weekly",
                    "label": "Claude Weekly",
                    "remaining_ratio": 0.80,
                    "window_minutes": 10080,
                    "stale": False,
                },
                {
                    "id": "tokscale:claude:fable",
                    "label": "Claude Fable",
                    "remaining_ratio": 0.20,
                    "window_minutes": 10080,
                    "stale": False,
                },
            ],
            "eligible",
            0.20,
            "eligible",
            0.80,
        ),
    ]

    for skill_name, script_name in (
        ("x9run", "x9run_ops.py"),
        ("x9eval", "x9eval_ops.py"),
    ):
        ns = run_path(str(resource_path("skills", skill_name, "scripts", script_name)))
        for (
            name,
            bars,
            exp_fable_status,
            exp_fable_rem,
            exp_opus_status,
            exp_opus_rem,
        ) in scenarios:
            board = {
                "schema": "vibecrafted.quota-dashboard.v1",
                "agents": [{"id": "claude", "bars": bars}],
            }
            decision = ns["evaluate_model_routing"](
                selection="claude:claude-fable-5-2,claude:claude-opus-5-6",
                config_path=str(cfg),
                state_home=str(vc_home),
                quota_board=board,
                capabilities_file=str(caps),
            )
            by_slot = {row["slot"]: row for row in decision["slots"]}
            fable = by_slot["claude:claude-fable-5-2"]
            opus = by_slot["claude:claude-opus-5-6"]
            assert fable["status"] == exp_fable_status, (skill_name, name, fable)
            assert fable["remaining_ratio"] == pytest.approx(exp_fable_rem), (
                skill_name,
                name,
                fable,
            )
            assert opus["status"] == exp_opus_status, (skill_name, name, opus)
            assert opus["remaining_ratio"] == pytest.approx(exp_opus_rem), (
                skill_name,
                name,
                opus,
            )


def test_overlay_never_clobbers_sibling_same_cadence_or_account_with_model_window() -> (
    None
):
    """Karol PR #191 review #2: windows from the same live CLI reading must
    never overwrite each other, and model-scoped or auxiliary windows (Spark,
    Sonnet, Opus, Extra usage) must never overwrite an account-wide Weekly bar.
    """
    now_s = time.time()
    future_reset = int(now_s + 86400)

    # Case 1: Codex Weekly 0% + Spark Weekly 100% from the same CLI reading
    board_codex = {"schema": "vibecrafted.quota-dashboard.v1", "agents": []}
    routing._overlay_live_cli_windows(
        board_codex,
        {
            "codex": [
                {
                    "id": "tokscale:codex:weekly",
                    "label": "Codex Weekly",
                    "used_ratio": 1.0,
                    "remaining_ratio": 0.0,
                    "window_minutes": 10080,
                    "resets_at": future_reset,
                    "stale": False,
                    "source": "tokscale.usage.cli",
                },
                {
                    "id": "tokscale:codex:spark-weekly",
                    "label": "Codex Spark Weekly",
                    "used_ratio": 0.0,
                    "remaining_ratio": 1.0,
                    "window_minutes": 10080,
                    "resets_at": future_reset,
                    "stale": False,
                    "source": "tokscale.usage.cli",
                },
            ]
        },
    )
    codex_row = board_codex["agents"][0]
    assert len(codex_row["bars"]) == 2
    assert codex_row["drain"]["state"] == "exhausted"
    assert codex_row["drain"]["routable"] is False

    # Case 2: Claude Weekly 0% + Sonnet 95% from the same CLI reading
    board_claude_sonnet = {"schema": "vibecrafted.quota-dashboard.v1", "agents": []}
    routing._overlay_live_cli_windows(
        board_claude_sonnet,
        {
            "claude": [
                {
                    "id": "tokscale:claude:weekly",
                    "label": "Claude Weekly",
                    "used_ratio": 1.0,
                    "remaining_ratio": 0.0,
                    "window_minutes": 10080,
                    "resets_at": future_reset,
                    "stale": False,
                    "source": "tokscale.usage.cli",
                },
                {
                    "id": "tokscale:claude:sonnet",
                    "label": "Claude Sonnet",
                    "used_ratio": 0.05,
                    "remaining_ratio": 0.95,
                    "window_minutes": 10080,
                    "resets_at": future_reset,
                    "stale": False,
                    "source": "tokscale.usage.cli",
                },
            ]
        },
    )
    claude_sonnet_row = board_claude_sonnet["agents"][0]
    assert len(claude_sonnet_row["bars"]) == 2
    assert claude_sonnet_row["drain"]["state"] == "exhausted"
    assert claude_sonnet_row["drain"]["routable"] is False

    # Case 3: Claude Weekly 63% + Extra usage 0% from the same CLI reading
    board_claude_extra = {"schema": "vibecrafted.quota-dashboard.v1", "agents": []}
    routing._overlay_live_cli_windows(
        board_claude_extra,
        {
            "claude": [
                {
                    "id": "tokscale:claude:weekly",
                    "label": "Claude Weekly",
                    "used_ratio": 0.37,
                    "remaining_ratio": 0.63,
                    "window_minutes": 10080,
                    "resets_at": future_reset,
                    "stale": False,
                    "source": "tokscale.usage.cli",
                },
                {
                    "id": "tokscale:claude:extra-usage",
                    "label": "Claude Extra usage",
                    "used_ratio": 1.0,
                    "remaining_ratio": 0.0,
                    "window_minutes": 10080,
                    "resets_at": future_reset,
                    "stale": False,
                    "source": "tokscale.usage.cli",
                },
            ]
        },
    )
    claude_extra_row = board_claude_extra["agents"][0]
    assert len(claude_extra_row["bars"]) == 2
    assert claude_extra_row["drain"]["routable"] is True
    assert claude_extra_row["drain"]["state"] in {"steady", "idle"}

    # Case 4: Server has fresh account-wide Weekly 0%, CLI brings ONLY model-scoped Spark/Opus/Sonnet
    for agent_id, server_bar, cli_bar in (
        (
            "codex",
            {
                "id": "codex:7d",
                "label": "Codex Weekly",
                "ratio": 1.0,
                "remaining_ratio": 0.0,
                "window_minutes": 10080,
                "resets_at": future_reset,
                "stale": False,
                "source": "vc-server",
            },
            {
                "id": "tokscale:codex:spark-weekly",
                "label": "Spark Weekly",
                "used_ratio": 0.0,
                "remaining_ratio": 1.0,
                "window_minutes": 10080,
                "resets_at": future_reset,
                "stale": False,
                "source": "tokscale.usage.cli",
            },
        ),
        (
            "claude",
            {
                "id": "anthropic:7d",
                "label": "Claude Weekly",
                "ratio": 1.0,
                "remaining_ratio": 0.0,
                "window_minutes": 10080,
                "resets_at": future_reset,
                "stale": False,
                "source": "vc-server",
            },
            {
                "id": "tokscale:claude:opus",
                "label": "Claude Opus",
                "used_ratio": 0.05,
                "remaining_ratio": 0.95,
                "window_minutes": 10080,
                "resets_at": future_reset,
                "stale": False,
                "source": "tokscale.usage.cli",
            },
        ),
    ):
        board_srv = {
            "schema": "vibecrafted.quota-dashboard.v1",
            "agents": [
                {
                    "id": agent_id,
                    "agent": agent_id,
                    "name": agent_id.capitalize(),
                    "present": True,
                    "state": "exhausted",
                    "tokens": 100,
                    "bars": [server_bar],
                }
            ],
        }
        routing._overlay_live_cli_windows(board_srv, {agent_id: [cli_bar]})
        row = board_srv["agents"][0]
        assert len(row["bars"]) == 2, agent_id
        assert any(b["source"] == "vc-server" for b in row["bars"]), agent_id
        assert any(b["source"] == "tokscale.usage.cli" for b in row["bars"]), agent_id
        assert row["drain"]["state"] == "exhausted", agent_id
        assert row["drain"]["routable"] is False, agent_id

    # Case 5: Server Anthropic OAuth id "seven_day" still merges cleanly with CLI "Claude Weekly"
    board_seven_day = {
        "schema": "vibecrafted.quota-dashboard.v1",
        "agents": [
            {
                "id": "claude",
                "agent": "claude",
                "name": "Claude",
                "present": True,
                "state": "ok",
                "tokens": 100,
                "bars": [
                    {
                        "id": "seven_day",
                        "label": "7-day",
                        "ratio": 0.60,
                        "remaining_ratio": 0.40,
                        "window_minutes": 10080,
                        "resets_at": future_reset,
                        "stale": False,
                        "source": "vc-server",
                    }
                ],
            }
        ],
    }
    routing._overlay_live_cli_windows(
        board_seven_day,
        {
            "claude": [
                {
                    "id": "tokscale:claude:weekly",
                    "label": "Claude Weekly",
                    "used_ratio": 0.37,
                    "remaining_ratio": 0.63,
                    "window_minutes": 10080,
                    "resets_at": future_reset,
                    "stale": False,
                    "source": "tokscale.usage.cli",
                }
            ]
        },
    )
    seven_day_row = board_seven_day["agents"][0]
    assert len(seven_day_row["bars"]) == 1
    assert seven_day_row["bars"][0]["remaining_ratio"] == pytest.approx(0.63)
    assert seven_day_row["bars"][0]["source"] == "tokscale.usage.cli"


def test_codex_review_session_5h_malformed_dates_nan_claude_subpools_and_devnull(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PR #191 round-3 contract tests covering Codex + Karol review findings:
    1) '5-hour' maps to 300m while unknown/'Session' returns None and never
       overwrites server Weekly 0%;
    2) malformed resets_at ('2027-02-30') and non-finite ratios ('NaN'/'inf')
       skip only the corrupt window without raising or becoming 100%;
    3) exhausted Claude single-model subpools (Sonnet/Opus/Haiku) isolate from
       account-wide Claude Weekly while account-wide 0% still blocks all models;
    4) _default_cli_runner passes stdin=subprocess.DEVNULL.
    """
    import subprocess
    from runpy import run_path
    from types import SimpleNamespace

    from vibecrafted_core.package_resources import resource_path

    now_s = time.time()
    future_reset = int(now_s + 86400)
    future_iso = datetime.fromtimestamp(future_reset, tz=UTC).isoformat()

    # 1. _window_minutes_for_label: 5-hour -> 300, unknown/Session -> None
    assert routing._window_minutes_for_label("5-hour") == 300
    assert routing._window_minutes_for_label("5 hour") == 300
    assert routing._window_minutes_for_label("Five Hour Limit Remaining") == 300
    assert routing._window_minutes_for_label("Session") is None
    assert routing._window_minutes_for_label("Custom Bucket") is None

    # Server Claude Weekly 0% + CLI Session 90% must keep both and stay exhausted
    parsed_session = routing.parse_tokscale_usage_json(
        [
            {
                "provider": "Claude",
                "metrics": [
                    {
                        "label": "Session",
                        "used_percent": 10.0,
                        "remaining_percent": 90.0,
                        "resets_at": future_iso,
                    }
                ],
            }
        ],
        now=now_s,
    )
    assert len(parsed_session["claude"]) == 1
    assert parsed_session["claude"][0]["window_minutes"] is None

    board_session = {
        "schema": "vibecrafted.quota-dashboard.v1",
        "agents": [
            {
                "id": "claude",
                "agent": "claude",
                "name": "Claude",
                "present": True,
                "state": "exhausted",
                "tokens": 100,
                "bars": [
                    {
                        "id": "anthropic:7d",
                        "label": "Claude Weekly",
                        "ratio": 1.0,
                        "remaining_ratio": 0.0,
                        "window_minutes": 10080,
                        "resets_at": future_reset,
                        "stale": False,
                        "source": "vc-server",
                    }
                ],
            }
        ],
    }
    routing._overlay_live_cli_windows(board_session, parsed_session)
    sess_row = board_session["agents"][0]
    assert len(sess_row["bars"]) == 2
    assert sess_row["drain"]["state"] == "exhausted"
    assert sess_row["drain"]["routable"] is False

    # CLI '5-hour' merges with server 5h (300m) and leaves server Weekly (10080m) untouched
    parsed_5h = routing.parse_tokscale_usage_json(
        [
            {
                "provider": "Claude",
                "metrics": [
                    {
                        "label": "5-hour",
                        "used_percent": 25.0,
                        "remaining_percent": 75.0,
                        "resets_at": future_iso,
                    }
                ],
            }
        ],
        now=now_s,
    )
    assert parsed_5h["claude"][0]["window_minutes"] == 300
    board_5h = {
        "schema": "vibecrafted.quota-dashboard.v1",
        "agents": [
            {
                "id": "claude",
                "agent": "claude",
                "name": "Claude",
                "present": True,
                "state": "low",
                "tokens": 100,
                "bars": [
                    {
                        "id": "anthropic:5h",
                        "label": "Claude 5 Hour",
                        "ratio": 0.80,
                        "remaining_ratio": 0.20,
                        "window_minutes": 300,
                        "resets_at": future_reset,
                        "stale": False,
                        "source": "vc-server",
                    },
                    {
                        "id": "anthropic:7d",
                        "label": "Claude Weekly",
                        "ratio": 0.50,
                        "remaining_ratio": 0.50,
                        "window_minutes": 10080,
                        "resets_at": future_reset,
                        "stale": False,
                        "source": "vc-server",
                    },
                ],
            }
        ],
    }
    routing._overlay_live_cli_windows(board_5h, parsed_5h)
    bars_5h = {b["window_minutes"]: b for b in board_5h["agents"][0]["bars"]}
    assert set(bars_5h) == {300, 10080}
    assert bars_5h[300]["remaining_ratio"] == pytest.approx(0.75)
    assert bars_5h[10080]["remaining_ratio"] == pytest.approx(0.50)

    # 2. Malformed resets_at ('2027-02-30') and non-finite ratios ('NaN'/'inf')
    parsed_bad = routing.parse_tokscale_usage_json(
        [
            {
                "provider": "Claude",
                "metrics": [
                    {
                        "label": "Weekly",
                        "used_percent": 38.0,
                        "remaining_percent": 62.0,
                        "resets_at": future_iso,
                    },
                    {
                        "label": "Bad Date",
                        "used_percent": 50.0,
                        "remaining_percent": 50.0,
                        "resets_at": "2027-02-30",
                    },
                    {
                        "label": "NaN Bucket",
                        "used_percent": None,
                        "remaining_percent": "NaN",
                        "resets_at": future_iso,
                    },
                    {
                        "label": "Inf Bucket",
                        "used_percent": "inf",
                        "remaining_percent": None,
                        "resets_at": future_iso,
                    },
                ],
            }
        ],
        now=now_s,
    )
    assert len(parsed_bad["claude"]) == 1
    assert parsed_bad["claude"][0]["label"] == "Claude Weekly"
    assert parsed_bad["claude"][0]["remaining_ratio"] == pytest.approx(0.62)

    agy_with_bad_date = (
        "Gemini Models          Weekly Limit Remaining     66%   2027-01-05 09:48 CET\n"
        "Gemini Models          Five Hour Limit Remaining  84%   2027-02-30 07:27 CET\n"
    )
    parsed_agy_bad = routing.parse_agy_usage_text(agy_with_bad_date, now=now_s)
    assert len(parsed_agy_bad) == 1
    assert parsed_agy_bad[0]["window_minutes"] == 10080
    assert parsed_agy_bad[0]["remaining_ratio"] == pytest.approx(0.66)

    # 3. Exhausted Claude single-model subpools (Sonnet / Opus Weekly / Haiku)
    for pool_label, expected_pool in (
        ("Claude Sonnet", "sonnet"),
        ("Claude Opus Weekly", "opus"),
        ("Claude Haiku", "haiku"),
        ("Claude Fable", "fable"),
        ("Claude Weekly", "default"),
    ):
        assert (
            native_quota.window_pool_key("claude", {"label": pool_label})
            == expected_pool
        )

    for subpool_id, subpool_label in (
        ("tokscale:claude:sonnet", "Claude Sonnet"),
        ("tokscale:claude:opus-weekly", "Claude Opus Weekly"),
        ("tokscale:claude:haiku", "Claude Haiku"),
    ):
        sub_board = {
            "schema": "vibecrafted.quota-dashboard.v1",
            "agents": [
                {
                    "id": "claude",
                    "agent": "claude",
                    "state": "ok",
                    "bars": [
                        {
                            "id": "tokscale:claude:weekly",
                            "label": "Claude Weekly",
                            "ratio": 0.20,
                            "remaining_ratio": 0.80,
                            "window_minutes": 10080,
                            "resets_at": future_reset,
                            "stale": False,
                        },
                        {
                            "id": subpool_id,
                            "label": subpool_label,
                            "ratio": 1.0,
                            "remaining_ratio": 0.0,
                            "window_minutes": 10080,
                            "resets_at": future_reset,
                            "stale": False,
                        },
                    ],
                }
            ],
        }
        decision = routing.evaluate_fleet_routing(
            candidates=["claude"], board=sub_board
        )
        cand = decision["candidates"][0]
        assert cand["routable"] is True, subpool_label
        assert cand["drain_state"] == "steady", subpool_label
        assert cand["remaining_ratio"] == pytest.approx(0.80), subpool_label

    # Model-level routing isolates Sonnet/Opus/Haiku AND still caps all under Weekly 0%
    vc_home = tmp_path / "vc-home-subpools"
    vc_home.mkdir()
    caps = tmp_path / "caps-subpools.json"
    caps.write_text(
        json.dumps({"providers": {"claude": {"available": True}}}),
        encoding="utf-8",
    )
    cfg = tmp_path / "x9run-subpools.toml"
    cfg.write_text(
        '[agents.claude]\nmodels = ["claude-sonnet-5-6", "claude-opus-5-6", "claude-haiku-5-5"]\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("VIBECRAFTED_HOME", str(vc_home))
    monkeypatch.setenv("X9RUN_HOME", str(vc_home))
    monkeypatch.setenv("VIBECRAFTED_OMP_AGENT_DB", str(tmp_path / "missing.db"))
    monkeypatch.delenv("X9RUN_TELEMETRY_FILE", raising=False)
    monkeypatch.delenv("X9EVAL_TELEMETRY_FILE", raising=False)

    subpool_board = {
        "schema": "vibecrafted.quota-dashboard.v1",
        "agents": [
            {
                "id": "claude",
                "bars": [
                    {
                        "id": "tokscale:claude:weekly",
                        "label": "Claude Weekly",
                        "remaining_ratio": 0.80,
                        "window_minutes": 10080,
                        "stale": False,
                    },
                    {
                        "id": "tokscale:claude:sonnet",
                        "label": "Claude Sonnet",
                        "remaining_ratio": 0.0,
                        "window_minutes": 10080,
                        "stale": False,
                    },
                    {
                        "id": "tokscale:claude:opus-weekly",
                        "label": "Claude Opus Weekly",
                        "remaining_ratio": 0.40,
                        "window_minutes": 10080,
                        "stale": False,
                    },
                ],
            }
        ],
    }
    account_zero_board = {
        "schema": "vibecrafted.quota-dashboard.v1",
        "agents": [
            {
                "id": "claude",
                "bars": [
                    {
                        "id": "tokscale:claude:weekly",
                        "label": "Claude Weekly",
                        "remaining_ratio": 0.0,
                        "window_minutes": 10080,
                        "stale": False,
                    },
                    {
                        "id": "tokscale:claude:opus-weekly",
                        "label": "Claude Opus Weekly",
                        "remaining_ratio": 0.80,
                        "window_minutes": 10080,
                        "stale": False,
                    },
                ],
            }
        ],
    }

    for skill_name, script_name in (
        ("x9run", "x9run_ops.py"),
        ("x9eval", "x9eval_ops.py"),
    ):
        ns = run_path(str(resource_path("skills", skill_name, "scripts", script_name)))
        dec = ns["evaluate_model_routing"](
            selection="claude:claude-sonnet-5-6,claude:claude-opus-5-6,claude:claude-haiku-5-5",
            config_path=str(cfg),
            state_home=str(vc_home),
            quota_board=subpool_board,
            capabilities_file=str(caps),
        )
        by_slot = {row["slot"]: row for row in dec["slots"]}
        assert by_slot["claude:claude-sonnet-5-6"]["status"] == "blocked", skill_name
        assert by_slot["claude:claude-sonnet-5-6"]["remaining_ratio"] == pytest.approx(
            0.0
        ), skill_name
        assert by_slot["claude:claude-opus-5-6"]["status"] == "eligible", skill_name
        assert by_slot["claude:claude-opus-5-6"]["remaining_ratio"] == pytest.approx(
            0.40
        ), skill_name
        assert by_slot["claude:claude-haiku-5-5"]["status"] == "eligible", skill_name
        assert by_slot["claude:claude-haiku-5-5"]["remaining_ratio"] == pytest.approx(
            0.80
        ), skill_name

        dec_zero = ns["evaluate_model_routing"](
            selection="claude:claude-sonnet-5-6,claude:claude-opus-5-6,claude:claude-haiku-5-5",
            config_path=str(cfg),
            state_home=str(vc_home),
            quota_board=account_zero_board,
            capabilities_file=str(caps),
        )
        by_slot_zero = {row["slot"]: row for row in dec_zero["slots"]}
        assert by_slot_zero["claude:claude-opus-5-6"]["status"] == "blocked", skill_name
        assert by_slot_zero["claude:claude-opus-5-6"][
            "remaining_ratio"
        ] == pytest.approx(0.0), skill_name
        assert by_slot_zero["claude:claude-haiku-5-5"]["status"] == "blocked", (
            skill_name
        )

    # 4. _default_cli_runner must pass stdin=subprocess.DEVNULL
    captured_kwargs: dict[str, object] = {}

    def fake_subprocess_run(cmd: list[str], **kwargs: object) -> object:
        captured_kwargs.update(kwargs)
        return SimpleNamespace(returncode=0, stdout="[]", stderr="")

    monkeypatch.setattr(routing.subprocess, "run", fake_subprocess_run)
    rc, out, err = routing._default_cli_runner(
        ["tokscale", "--no-spinner", "usage", "--json"], timeout=3.0
    )
    assert (rc, out, err) == (0, "[]", "")
    assert captured_kwargs.get("stdin") is subprocess.DEVNULL


def test_claude_bare_model_subpool_labels_merge_with_server_weekly_windows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Karol PR #191 round-4 contract (fabr.py): tokscale reports Claude
    per-model caps as bare 'Fable' / 'Sonnet' / 'Opus' / 'Haiku' without a
    cadence word. They are weekly caps and must merge over server
    'Claude 7 Day (Fable)' (10080m) so a refreshed 100% live reading replaces
    an older 0% server bar and a drained 0% live reading replaces a 90% bar,
    while unknown labels like 'Session' still return None.
    """
    from runpy import run_path

    from vibecrafted_core.package_resources import resource_path

    now_s = time.time()
    future_iso = datetime.fromtimestamp(int(now_s + 160 * 3600), tz=UTC).isoformat()

    assert routing._window_minutes_for_label("Session") is None

    for pool_label, pool_id in (
        ("Fable", "fable"),
        ("Sonnet", "sonnet"),
        ("Opus", "opus"),
        ("Haiku", "haiku"),
    ):
        parsed = routing.parse_tokscale_usage_json(
            [
                {
                    "provider": "Claude",
                    "metrics": [
                        {
                            "label": "Weekly",
                            "used_percent": 40.0,
                            "remaining_percent": 60.0,
                            "resets_at": future_iso,
                        },
                        {
                            "label": pool_label,
                            "used_percent": 0.0,
                            "remaining_percent": 100.0,
                            "resets_at": future_iso,
                        },
                    ],
                    "freshness": {"stale": False},
                }
            ],
            now=now_s,
        )
        sub_win = next(
            w for w in parsed["claude"] if pool_id in str(w["label"]).lower()
        )
        assert sub_win["window_minutes"] == 10080, pool_label
        assert routing._window_merge_key("claude", sub_win) == (pool_id, "weekly")

    # End-to-end overlay + evaluate_model_routing (matching Karol's fabr.py)
    vc_home = tmp_path / "vc-home-fabr"
    vc_home.mkdir()
    caps = tmp_path / "caps-fabr.json"
    caps.write_text(
        json.dumps({"providers": {"claude": {"available": True}}}),
        encoding="utf-8",
    )
    cfg = tmp_path / "x9run-fabr.toml"
    cfg.write_text(
        '[agents.claude]\nmodels = ["claude-opus-5-6", "claude-fable-5-2"]\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("VIBECRAFTED_HOME", str(vc_home))
    monkeypatch.setenv("X9RUN_HOME", str(vc_home))
    monkeypatch.setenv("VIBECRAFTED_OMP_AGENT_DB", str(tmp_path / "missing.db"))
    monkeypatch.delenv("X9RUN_TELEMETRY_FILE", raising=False)
    monkeypatch.delenv("X9EVAL_TELEMETRY_FILE", raising=False)

    def _overlay_case(left_server: float, left_live: float) -> dict[str, object]:
        board: dict[str, object] = {
            "schema": "vibecrafted.quota-dashboard.v1",
            "agents": [
                {
                    "id": "claude",
                    "agent": "claude",
                    "tokens": 0,
                    "bars": [
                        {
                            "id": "anthropic:7d",
                            "label": "Claude 7 Day",
                            "ratio": 0.4,
                            "remaining_ratio": 0.6,
                            "window_minutes": 10080,
                            "resets_at": int(now_s + 36000),
                            "stale": False,
                            "source": "vc-server",
                        },
                        {
                            "id": "anthropic:7d:fable",
                            "label": "Claude 7 Day (Fable)",
                            "ratio": 1.0 - left_server,
                            "remaining_ratio": left_server,
                            "window_minutes": 10080,
                            "resets_at": int(now_s - 60),
                            "stale": False,
                            "source": "vc-server",
                        },
                    ],
                }
            ],
        }
        live = routing.parse_tokscale_usage_json(
            [
                {
                    "provider": "Claude",
                    "metrics": [
                        {
                            "label": "Weekly",
                            "used_percent": 40.0,
                            "remaining_percent": 60.0,
                            "resets_at": future_iso,
                        },
                        {
                            "label": "Fable",
                            "used_percent": (1.0 - left_live) * 100.0,
                            "remaining_percent": left_live * 100.0,
                            "resets_at": future_iso,
                        },
                    ],
                    "freshness": {"stale": False},
                }
            ],
            now=now_s,
        )
        routing._overlay_live_cli_windows(board, live)
        return board

    recovered_board = _overlay_case(0.0, 1.0)
    assert len(recovered_board["agents"][0]["bars"]) == 2
    drained_board = _overlay_case(0.9, 0.0)
    assert len(drained_board["agents"][0]["bars"]) == 2

    for skill_name, script_name in (
        ("x9run", "x9run_ops.py"),
        ("x9eval", "x9eval_ops.py"),
    ):
        ns = run_path(str(resource_path("skills", skill_name, "scripts", script_name)))
        dec_recovered = ns["evaluate_model_routing"](
            selection="claude:claude-opus-5-6,claude:claude-fable-5-2",
            config_path=str(cfg),
            state_home=str(vc_home),
            quota_board=recovered_board,
            capabilities_file=str(caps),
        )
        by_slot_rec = {row["slot"]: row for row in dec_recovered["slots"]}
        assert by_slot_rec["claude:claude-fable-5-2"]["status"] == "eligible", (
            skill_name
        )
        assert by_slot_rec["claude:claude-opus-5-6"]["status"] == "eligible", skill_name

        dec_drained = ns["evaluate_model_routing"](
            selection="claude:claude-opus-5-6,claude:claude-fable-5-2",
            config_path=str(cfg),
            state_home=str(vc_home),
            quota_board=drained_board,
            capabilities_file=str(caps),
        )
        by_slot_dr = {row["slot"]: row for row in dec_drained["slots"]}
        assert by_slot_dr["claude:claude-fable-5-2"]["status"] == "blocked", skill_name
        assert by_slot_dr["claude:claude-opus-5-6"]["status"] == "eligible", skill_name


def test_agy_account_cap_blocks_fleet_and_model_routing_while_isolated_pool_leaves_siblings_unblocked(
    tmp_path: Path,
) -> None:
    """PR #191 follow-up (Codex #1, #3, #4): AGY account cap governs all AGY pools;
    a spent model pool never blocks an unmeasured sibling; local telemetry/agy/quota.json
    gets the same pool isolation as live boards."""
    from runpy import run_path

    from vibecrafted_core.package_resources import resource_path

    now_s = time.time()
    future_reset = int(now_s + 86400)
    vc_home = tmp_path / "vc-home"
    vc_home.mkdir()
    caps = tmp_path / "caps.json"
    caps.write_text(
        json.dumps(
            {
                "providers": {
                    "agy": {"available": True},
                    "claude": {"available": True},
                }
            }
        ),
        encoding="utf-8",
    )
    cfg = tmp_path / "x9run.toml"
    cfg.write_text(
        '[agents.agy]\nmodels = ["gemini-4-neon-xhigh", "claude-opus-5-6"]\n'
        '[agents.claude]\nmodels = ["claude-fable-5-2", "claude-opus-5-6"]\n',
        encoding="utf-8",
    )

    # 1. AGY Account Weekly = 0%, Gemini = 80%, Claude/GPT = 90% -> blocks fleet & both pools
    acct_zero_board = {
        "schema": "vibecrafted.quota-dashboard.v1",
        "agents": [
            {
                "id": "agy",
                "agent": "agy",
                "state": "ok",
                "bars": [
                    {
                        "id": "agy:account:weekly",
                        "label": "Account Weekly",
                        "ratio": 1.0,
                        "remaining_ratio": 0.0,
                        "window_minutes": 10080,
                        "resets_at": future_reset,
                        "stale": False,
                    },
                    {
                        "id": "agy:gemini:weekly",
                        "label": "Gemini Models Weekly",
                        "ratio": 0.2,
                        "remaining_ratio": 0.8,
                        "window_minutes": 10080,
                        "resets_at": future_reset,
                        "stale": False,
                    },
                    {
                        "id": "agy:claude-and-gpt:weekly",
                        "label": "Claude and GPT models Weekly",
                        "ratio": 0.1,
                        "remaining_ratio": 0.9,
                        "window_minutes": 10080,
                        "resets_at": future_reset,
                        "stale": False,
                    },
                ],
            }
        ],
    }
    fleet_zero = routing.evaluate_fleet_routing(
        candidates=["agy"], board=acct_zero_board
    )
    agy_cand = fleet_zero["candidates"][0]
    assert agy_cand["routable"] is False
    assert agy_cand["drain_state"] == "exhausted"
    assert agy_cand["remaining_ratio"] == pytest.approx(0.0)

    # 2. AGY Account Weekly = 35% caps both Gemini (80%) and Claude/GPT (90%) at 35%
    acct_cap_board = json.loads(json.dumps(acct_zero_board))
    acct_cap_board["agents"][0]["bars"][0]["ratio"] = 0.65
    acct_cap_board["agents"][0]["bars"][0]["remaining_ratio"] = 0.35
    fleet_cap = routing.evaluate_fleet_routing(candidates=["agy"], board=acct_cap_board)
    assert fleet_cap["candidates"][0]["routable"] is True
    assert fleet_cap["candidates"][0]["remaining_ratio"] == pytest.approx(0.35)

    # 3. Single spent pool with NO account cap and NO sibling reading -> sibling stays unmeasured/eligible
    gemini_only_zero_board = {
        "schema": "vibecrafted.quota-dashboard.v1",
        "agents": [
            {
                "id": "agy",
                "agent": "agy",
                "state": "exhausted",
                "bars": [
                    {
                        "id": "agy:gemini:five-hour",
                        "label": "Gemini Models Five Hour",
                        "ratio": 1.0,
                        "remaining_ratio": 0.0,
                        "window_minutes": 300,
                        "resets_at": future_reset,
                        "stale": False,
                    }
                ],
            },
            {
                "id": "claude",
                "agent": "claude",
                "state": "exhausted",
                "bars": [
                    {
                        "id": "tokscale:claude:fable",
                        "label": "Claude Fable",
                        "ratio": 1.0,
                        "remaining_ratio": 0.0,
                        "window_minutes": 10080,
                        "resets_at": future_reset,
                        "stale": False,
                    }
                ],
            },
        ],
    }

    # 4. Local telemetry/agy/quota.json file fallback with Gemini 0% + Claude/GPT 90%
    local_home = tmp_path / "local-file-home"
    agy_dir = local_home / "telemetry" / "agy"
    agy_dir.mkdir(parents=True)
    (agy_dir / "quota.json").write_text(
        json.dumps(
            {
                "quota": {
                    "windows": [
                        {
                            "id": "agy:gemini:five-hour",
                            "label": "Gemini Models Five Hour",
                            "used_ratio": 1.0,
                            "remaining_ratio": 0.0,
                            "window_minutes": 300,
                            "resets_at": future_reset,
                            "stale": False,
                        },
                        {
                            "id": "agy:claude-and-gpt:weekly",
                            "label": "Claude and GPT models Weekly",
                            "used_ratio": 0.1,
                            "remaining_ratio": 0.9,
                            "window_minutes": 10080,
                            "resets_at": future_reset,
                            "stale": False,
                        },
                    ]
                }
            }
        ),
        encoding="utf-8",
    )

    for skill_name, script_name in (
        ("x9run", "x9run_ops.py"),
        ("x9eval", "x9eval_ops.py"),
    ):
        ns = run_path(str(resource_path("skills", skill_name, "scripts", script_name)))

        dec_acct_zero = ns["evaluate_model_routing"](
            selection="agy:gemini-4-neon-xhigh,agy:claude-opus-5-6",
            config_path=str(cfg),
            state_home=str(vc_home),
            quota_board=acct_zero_board,
            capabilities_file=str(caps),
        )
        by_slot = {row["slot"]: row for row in dec_acct_zero["slots"]}
        assert by_slot["agy:gemini-4-neon-xhigh"]["status"] == "blocked", skill_name
        assert by_slot["agy:claude-opus-5-6"]["status"] == "blocked", skill_name

        dec_acct_cap = ns["evaluate_model_routing"](
            selection="agy:gemini-4-neon-xhigh,agy:claude-opus-5-6",
            config_path=str(cfg),
            state_home=str(vc_home),
            quota_board=acct_cap_board,
            capabilities_file=str(caps),
        )
        by_cap = {row["slot"]: row for row in dec_acct_cap["slots"]}
        assert by_cap["agy:gemini-4-neon-xhigh"]["remaining_ratio"] == pytest.approx(
            0.35
        ), skill_name
        assert by_cap["agy:claude-opus-5-6"]["remaining_ratio"] == pytest.approx(
            0.35
        ), skill_name

        dec_iso = ns["evaluate_model_routing"](
            selection="agy:gemini-4-neon-xhigh,agy:claude-opus-5-6,claude:claude-fable-5-2,claude:claude-opus-5-6",
            config_path=str(cfg),
            state_home=str(vc_home),
            quota_board=gemini_only_zero_board,
            capabilities_file=str(caps),
        )
        by_iso = {row["slot"]: row for row in dec_iso["slots"]}
        assert by_iso["agy:gemini-4-neon-xhigh"]["status"] == "blocked", skill_name
        assert by_iso["agy:claude-opus-5-6"]["status"] == "eligible", skill_name
        assert by_iso["agy:claude-opus-5-6"]["remaining_ratio"] is None, skill_name
        assert by_iso["claude:claude-fable-5-2"]["status"] == "blocked", skill_name
        assert by_iso["claude:claude-opus-5-6"]["status"] == "eligible", skill_name
        assert by_iso["claude:claude-opus-5-6"]["remaining_ratio"] is None, skill_name

        dec_file = ns["evaluate_model_routing"](
            selection="agy:gemini-4-neon-xhigh,agy:claude-opus-5-6",
            config_path=str(cfg),
            state_home=str(local_home),
            quota_board={"agents": []},
            capabilities_file=str(caps),
        )
        by_file = {row["slot"]: row for row in dec_file["slots"]}
        assert by_file["agy:gemini-4-neon-xhigh"]["status"] == "blocked", skill_name
        assert by_file["agy:claude-opus-5-6"]["status"] == "eligible", skill_name
        assert by_file["agy:claude-opus-5-6"]["remaining_ratio"] == pytest.approx(
            0.9
        ), skill_name


def test_expired_readings_and_auxiliary_extra_usage_never_block_primary_quota(
    tmp_path: Path,
) -> None:
    """PR #191 follow-up (Codex #5): expired reset timestamps become stale at read time;
    exhausted optional Extra Usage never masks stale/missing primary subscription quota."""
    from runpy import run_path

    from vibecrafted_core.package_resources import resource_path

    now_s = time.time()
    past_reset = int(now_s - 60)

    # 1. Expired primary window (resets_at 60s ago) with saved stale=False -> must be stale, routable=True
    expired_windows = [
        {
            "id": "anthropic:7d",
            "label": "Claude Weekly",
            "used_ratio": 1.0,
            "remaining_ratio": 0.0,
            "window_minutes": 10080,
            "resets_at": past_reset,
            "stale": False,
        }
    ]
    drain_expired = native_quota.compute_drain_metrics(
        "claude", expired_windows, now=now_s
    )
    assert drain_expired["state"] == "stale"
    assert drain_expired["routable"] is True

    # Local quota.json with expired window marked stale=False must also report stale/routable
    vc_home = tmp_path / "vc-home"
    claude_dir = vc_home / "telemetry" / "claude"
    claude_dir.mkdir(parents=True)
    (claude_dir / "quota.json").write_text(
        json.dumps({"quota": {"windows": expired_windows}}),
        encoding="utf-8",
    )
    local_board = routing._local_board(
        agents=["claude"], home=vc_home, omp_db_path=tmp_path / "absent.db"
    )
    fleet_exp = routing.evaluate_fleet_routing(candidates=["claude"], board=local_board)
    assert fleet_exp["candidates"][0]["drain_state"] == "stale"
    assert fleet_exp["candidates"][0]["routable"] is True

    # 2. Stale primary + fresh Extra Usage at 0% -> must NOT promote Extra Usage to governing exhausted
    stale_plus_extra = [
        {
            "id": "anthropic:7d",
            "label": "Claude Weekly",
            "used_ratio": 0.4,
            "remaining_ratio": 0.6,
            "window_minutes": 10080,
            "resets_at": past_reset,
            "stale": True,
        },
        {
            "id": "anthropic:extra",
            "label": "Claude Extra Usage",
            "used_ratio": 1.0,
            "remaining_ratio": 0.0,
            "window_minutes": None,
            "resets_at": None,
            "stale": False,
        },
    ]
    gov = native_quota.select_governing_window("claude", stale_plus_extra, now=now_s)
    assert gov is not None
    assert gov["id"] == "anthropic:7d"
    drain_extra = native_quota.compute_drain_metrics(
        "claude", stale_plus_extra, now=now_s
    )
    assert drain_extra["state"] == "stale"
    assert drain_extra["routable"] is True

    # 3. Only fresh Extra Usage at 0% (no primary windows) -> unmeasured, routable=True
    only_extra = [stale_plus_extra[1]]
    assert native_quota.select_governing_window("claude", only_extra, now=now_s) is None
    drain_only_extra = native_quota.compute_drain_metrics(
        "claude", only_extra, now=now_s
    )
    assert drain_only_extra["routable"] is True
    assert drain_only_extra["state"] != "exhausted"

    # Verify both model routers agree on expired and stale+Extra Usage cases
    caps = tmp_path / "caps.json"
    caps.write_text(
        json.dumps({"providers": {"claude": {"available": True}}}), encoding="utf-8"
    )
    cfg = tmp_path / "x9run.toml"
    cfg.write_text('[agents.claude]\nmodels = ["claude-opus-5-6"]\n', encoding="utf-8")
    for board_bars in (expired_windows, stale_plus_extra, only_extra):
        board = {
            "schema": "vibecrafted.quota-dashboard.v1",
            "agents": [{"id": "claude", "agent": "claude", "bars": board_bars}],
        }
        for skill_name, script_name in (
            ("x9run", "x9run_ops.py"),
            ("x9eval", "x9eval_ops.py"),
        ):
            ns = run_path(
                str(resource_path("skills", skill_name, "scripts", script_name))
            )
            dec = ns["evaluate_model_routing"](
                selection="claude:claude-opus-5-6",
                config_path=str(cfg),
                state_home=str(tmp_path / "iso"),
                quota_board=board,
                capabilities_file=str(caps),
            )
            slot = dec["slots"][0]
            assert slot["status"] == "eligible", (skill_name, board_bars, slot)


def test_server_ratio_only_bars_survive_live_cli_overlay_without_dropping_exhausted_window() -> (
    None
):
    """PR #191 follow-up (Codex #2): server bar with ratio=1.0 and no remaining_ratio
    must not be dropped when live Weekly overlay merges alongside it."""
    now_s = time.time()
    future_reset = int(now_s + 3600)
    future_iso = datetime.fromtimestamp(now_s + 86400 * 3, tz=UTC).isoformat()

    board = {
        "schema": "vibecrafted.quota-dashboard.v1",
        "agents": [
            {
                "id": "codex",
                "agent": "codex",
                "state": "exhausted",
                "bars": [
                    {
                        "id": "codex:5h",
                        "label": "Codex 5h",
                        "ratio": 1.0,
                        "window_minutes": 300,
                        "resets_at": future_reset,
                        "stale": False,
                        "source": "vc-server",
                    }
                ],
            }
        ],
    }
    live = routing.parse_tokscale_usage_json(
        [
            {
                "provider": "Codex",
                "metrics": [
                    {
                        "label": "Weekly",
                        "used_percent": 20.0,
                        "remaining_percent": 80.0,
                        "resets_at": future_iso,
                    }
                ],
                "freshness": {"stale": False},
            }
        ],
        now=now_s,
    )
    routing._overlay_live_cli_windows(board, live)
    codex = board["agents"][0]
    assert codex["state"] == "exhausted"
    assert codex["drain"]["routable"] is False
    assert any(
        b.get("window_minutes") == 300
        and b.get("remaining_ratio") == pytest.approx(0.0)
        for b in codex["bars"]
    )
    decision = routing.evaluate_fleet_routing(candidates=["codex"], board=board)
    assert decision["candidates"][0]["routable"] is False


def test_guardian_receipt_expiry_and_malformed_url_fall_back_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PR #191 follow-up (Codex #7): expired or malformed guardian receipts fall back cleanly."""
    monkeypatch.delenv("VIBECRAFTED_SERVER_URL", raising=False)
    monkeypatch.delenv("VIBECRAFTED_SERVER_PORT", raising=False)

    vc_home = tmp_path / "vc-home"
    srv_dir = vc_home / "server"
    srv_dir.mkdir(parents=True)
    receipt = srv_dir / "guardian.execution.json"

    # 1. Expired receipt -> ignored, falls back to default 19432
    receipt.write_text(
        json.dumps(
            {
                "ready": True,
                "expires_at": 1,
                "server_url": "http://127.0.0.1:3456",
            }
        ),
        encoding="utf-8",
    )
    assert routing._guardian_server_url(home=vc_home) is None
    assert routing._server_base_url(home=vc_home) == "http://127.0.0.1:19432"

    # 2. Malformed URLs (invalid IPv6 / non-numeric port) -> ignored without raising ValueError
    for bad_url in ("http://[", "http://localhost:bad"):
        receipt.write_text(
            json.dumps(
                {
                    "ready": True,
                    "expires_at": int(time.time() + 3600),
                    "server_url": bad_url,
                }
            ),
            encoding="utf-8",
        )
        assert routing._guardian_server_url(home=vc_home) is None, bad_url
        board = routing.fetch_quota_board(
            refresh=False,
            agents=["codex"],
            home=vc_home,
            omp_db_path=tmp_path / "absent.db",
        )
        assert isinstance(board.get("agents"), list), bad_url

    # 3. Valid non-expired receipt -> honored
    receipt.write_text(
        json.dumps(
            {
                "ready": True,
                "expires_at": int(time.time() + 3600),
                "server_url": "http://127.0.0.1:3456/",
            }
        ),
        encoding="utf-8",
    )
    assert routing._guardian_server_url(home=vc_home) == "http://127.0.0.1:3456"
    assert routing._server_base_url(home=vc_home) == "http://127.0.0.1:3456"


def test_drain_and_route_expose_per_pool_headroom_tightest_pool_and_pool_alerts(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """PR #191 follow-up (Adrian + Codex #9): drain and route expose per-pool headroom,
    reset times, tightest sub-pool annotation, and pool-scoped draining alerts while
    keeping sibling pools routable."""
    now_s = time.time()
    future_reset = int(now_s + 7200)
    board_zero = {
        "schema": "vibecrafted.quota-dashboard.v1",
        "agents": [
            {
                "id": "agy",
                "agent": "agy",
                "state": "ok",
                "bars": [
                    {
                        "id": "agy:gemini-models:five-hour",
                        "label": "Gemini Models Five Hour",
                        "ratio": 1.0,
                        "remaining_ratio": 0.0,
                        "window_minutes": 300,
                        "resets_at": future_reset,
                        "stale": False,
                        "source": "agy.usage.cli",
                    },
                    {
                        "id": "agy:claude-and-gpt-models:weekly",
                        "label": "Claude and GPT models Weekly",
                        "ratio": 0.0,
                        "remaining_ratio": 1.0,
                        "window_minutes": 10080,
                        "resets_at": None,
                        "stale": False,
                        "source": "agy.usage.cli",
                    },
                ],
            }
        ],
    }

    report = routing.drain_report(board=board_zero)
    assert report["draining_count"] >= 1
    assert any(
        a["agent"] == "agy"
        and a.get("pool") == "gemini"
        and a.get("scope") == "pool"
        and a["severity"] == "blocked"
        for a in report["draining_alerts"]
    ), report["draining_alerts"]
    agy_row = report["agents"][0]
    pools_by_name = {p["pool"]: p for p in agy_row["pools"]}
    assert set(pools_by_name) == {"gemini", "claude_gpt"}
    assert pools_by_name["gemini"]["remaining_ratio"] == pytest.approx(0.0)
    assert pools_by_name["gemini"]["resets_at"] == future_reset
    assert pools_by_name["gemini"]["stale"] is False
    assert pools_by_name["gemini"]["drain_state"] == "exhausted"
    assert pools_by_name["claude_gpt"]["remaining_ratio"] == pytest.approx(1.0)
    assert agy_row["tightest_pool"]["pool"] == "gemini"
    assert agy_row["tightest_pool"]["remaining_ratio"] == pytest.approx(0.0)

    decision = routing.evaluate_fleet_routing(candidates=["agy"], board=board_zero)
    cand = decision["candidates"][0]
    assert cand["routable"] is True
    assert cand["remaining_ratio"] == pytest.approx(1.0)
    assert cand["tightest_pool"]["pool"] == "gemini"
    assert len(cand["pools"]) == 2
    assert any(
        a["agent"] == "agy" and a.get("pool") == "gemini"
        for a in decision["draining_alerts"]
    )

    # Human-readable CLI output must surface tightest sub-pool (e.g. Gemini 8% alongside AGY 100%)
    board_low = json.loads(json.dumps(board_zero))
    board_low["agents"][0]["bars"][0]["ratio"] = 0.92
    board_low["agents"][0]["bars"][0]["remaining_ratio"] = 0.08
    monkeypatch.setattr(routing, "fetch_quota_board", lambda **kwargs: board_low)

    assert cli.main(["route", "--candidates", "agy"]) == 0
    route_out = capsys.readouterr().out
    assert "gemini" in route_out.lower()
    assert "8%" in route_out

    assert cli.main(["drain"]) == 0
    drain_out = capsys.readouterr().out
    assert "gemini" in drain_out.lower()
    assert "8%" in drain_out
    expected_reset = datetime.fromtimestamp(future_reset, tz=UTC).strftime(
        "%Y-%m-%d %H:%MZ"
    )
    assert f"reset={expected_reset}" in drain_out
    assert f"reset={future_reset}" not in drain_out


def test_targeted_route_refresh_only_queries_requested_candidate_sources(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PR #191 follow-up (Codex #8): route --refresh --candidates codex must not invoke agy."""
    called_bins: list[str] = []

    def fake_fetch(
        *,
        refresh: bool = False,
        agents: list[str] | tuple[str, ...] | None = None,
        **kwargs: object,
    ) -> dict[str, object]:
        def fake_runner(
            cmd: list[str], *, timeout: float = 8.0
        ) -> tuple[int, str, str]:
            _ = timeout
            called_bins.append(Path(cmd[0]).name)
            return (
                0,
                json.dumps(
                    [
                        {
                            "provider": "Codex",
                            "metrics": [
                                {
                                    "label": "Weekly",
                                    "used_percent": 10.0,
                                    "remaining_percent": 90.0,
                                    "resets_at": datetime.fromtimestamp(
                                        time.time() + 86400, tz=UTC
                                    ).isoformat(),
                                }
                            ],
                            "freshness": {"stale": False},
                        }
                    ]
                ),
                "",
            )

        return orig_fetch(
            refresh=refresh,
            agents=agents,
            home=tmp_path / "isolated-home",
            omp_db_path=tmp_path / "absent.db",
            cli_runner=fake_runner,
        )

    orig_fetch = routing.fetch_quota_board
    monkeypatch.setattr(routing, "fetch_quota_board", fake_fetch)
    decision = routing.evaluate_fleet_routing(candidates=["codex"], refresh=True)
    assert decision["recommended_agent"] == "codex"
    assert "tokscale" in called_bins
    assert "agy" not in called_bins


def test_karol_review_edge_inputs_parity_across_routing_x9run_and_x9eval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PR #192 Karol + Grok review contract: identical edge inputs must agree across
    routing.py (native_quota), x9run_ops.py, and x9eval_ops.py:
    1) non-dict elements in bars never crash evaluate_fleet_routing
    2) numeric strings ('0.0', '0.5') parse as numbers; unparseable present ratios
       (NaN, 'abc') never score higher than a stale reading
    3) string window_minutes ('10080', '0', 'abc') never raise TypeError
    4) single-pool exhaustion without sibling/account observation (AGY gemini-only 0%,
       Claude fable-only 0%) leaves sibling/account routable in routing.py just like
       x9run_ops/x9eval_ops while still emitting pool-scoped blocked alerts
    5) naive ISO past timestamps and ms-epoch past timestamps are treated as expired
       (stale), and huge integer resets (10**400) never raise OverflowError.
    """
    import math
    from runpy import run_path

    from vibecrafted_core.package_resources import resource_path

    now_s = time.time()
    future_reset = int(now_s + 86400)
    past_reset = int(now_s - 3600)
    naive_past_iso = (
        datetime.fromtimestamp(past_reset, tz=UTC).replace(tzinfo=None).isoformat()
    )

    vc_home = tmp_path / "vc-home-parity"
    vc_home.mkdir()
    caps = tmp_path / "caps-parity.json"
    caps.write_text(
        json.dumps(
            {
                "providers": {
                    "codex": {"available": True},
                    "agy": {"available": True},
                    "claude": {"available": True},
                }
            }
        ),
        encoding="utf-8",
    )
    cfg = tmp_path / "x9run-parity.toml"
    cfg.write_text(
        '[agents.codex]\nmodels = ["gpt-6.3-astra"]\n'
        '[agents.agy]\nmodels = ["gemini-helium-high", "claude-opus-5-5"]\n'
        '[agents.claude]\nmodels = ["claude-fable-5-1", "claude-opus-5-5"]\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("VIBECRAFTED_HOME", str(vc_home))
    monkeypatch.setenv("X9RUN_HOME", str(vc_home))
    monkeypatch.setenv("VIBECRAFTED_OMP_AGENT_DB", str(tmp_path / "missing.db"))
    monkeypatch.delenv("X9RUN_TELEMETRY_FILE", raising=False)
    monkeypatch.delenv("X9EVAL_TELEMETRY_FILE", raising=False)

    scripts = {
        skill_name: run_path(
            str(resource_path("skills", skill_name, "scripts", script_name))
        )
        for skill_name, script_name in (
            ("x9run", "x9run_ops.py"),
            ("x9eval", "x9eval_ops.py"),
        )
    }

    def eval_all(
        agent: str, bars: list[object], selection: str
    ) -> tuple[dict[str, object], dict[str, dict[str, dict[str, object]]]]:
        board = {
            "schema": "vibecrafted.quota-dashboard.v1",
            "agents": [{"id": agent, "agent": agent, "state": "ok", "bars": bars}],
        }
        route_dec = routing.evaluate_fleet_routing(candidates=[agent], board=board)
        script_slots: dict[str, dict[str, dict[str, object]]] = {}
        for name, ns in scripts.items():
            dec = ns["evaluate_model_routing"](
                selection=selection,
                config_path=str(cfg),
                state_home=str(vc_home),
                quota_board=board,
                capabilities_file=str(caps),
            )
            script_slots[name] = {row["slot"]: row for row in dec["slots"]}
        return route_dec, script_slots

    def bar(wid: str = "five_hour", **kwargs: object) -> dict[str, object]:
        return {
            "id": wid,
            "label": wid,
            "window_minutes": 300,
            "stale": False,
            **kwargs,
        }

    # Baseline stale 0.0 reading scores across all 3 deciders
    stale_bars = [bar(remaining_ratio=0.0, resets_at=past_reset)]
    stale_route_dec, stale_scripts = eval_all(
        "codex", stale_bars, "codex:gpt-6.3-astra"
    )
    stale_route_score = stale_route_dec["candidates"][0]["routing_score"]
    stale_script_scores = {
        name: slots["codex:gpt-6.3-astra"]["score"]
        for name, slots in stale_scripts.items()
    }
    assert stale_route_dec["candidates"][0]["drain_state"] == "stale"

    # 1. Non-dict bar elements must never crash any decider
    non_dict_bars: list[object] = [
        "x",
        None,
        42,
        bar(remaining_ratio=0.4, resets_at=future_reset),
    ]
    r_nd, s_nd = eval_all("codex", non_dict_bars, "codex:gpt-6.3-astra")
    assert r_nd["candidates"][0]["routable"] is True
    assert r_nd["candidates"][0]["remaining_ratio"] == pytest.approx(0.4)
    for name, slots in s_nd.items():
        assert slots["codex:gpt-6.3-astra"]["status"] == "eligible", name
        assert slots["codex:gpt-6.3-astra"]["remaining_ratio"] == pytest.approx(0.4), (
            name
        )

    # 2a. Numeric string ratios ('0.0' -> exhausted, '0.5' -> 0.5)
    r_str0, s_str0 = eval_all(
        "codex",
        [bar(remaining_ratio="0.0", resets_at=future_reset)],
        "codex:gpt-6.3-astra",
    )
    assert r_str0["candidates"][0]["routable"] is False
    assert r_str0["candidates"][0]["drain_state"] == "exhausted"
    for name, slots in s_str0.items():
        assert slots["codex:gpt-6.3-astra"]["status"] == "blocked", name
        assert slots["codex:gpt-6.3-astra"]["remaining_ratio"] == pytest.approx(0.0), (
            name
        )

    r_str5, s_str5 = eval_all(
        "codex",
        [bar(remaining_ratio="0.5", resets_at=future_reset)],
        "codex:gpt-6.3-astra",
    )
    assert r_str5["candidates"][0]["routable"] is True
    assert r_str5["candidates"][0]["remaining_ratio"] == pytest.approx(0.5)
    for name, slots in s_str5.items():
        assert slots["codex:gpt-6.3-astra"]["remaining_ratio"] == pytest.approx(0.5), (
            name
        )

    # 2b. Unparseable present ratios (NaN, 'abc') must never score better than a stale reading
    for bad_label, bad_bars in (
        ("nan", [bar(remaining_ratio=math.nan, resets_at=future_reset)]),
        ("abc", [bar(remaining_ratio="abc", resets_at=future_reset)]),
        ("inf-used", [bar(used_ratio="inf", resets_at=future_reset)]),
    ):
        r_bad, s_bad = eval_all("codex", bad_bars, "codex:gpt-6.3-astra")
        cand = r_bad["candidates"][0]
        assert cand["routable"] is True, bad_label
        assert cand["drain_state"] == "stale", (bad_label, cand)
        assert cand["routing_score"] <= stale_route_score, (
            bad_label,
            cand["routing_score"],
            stale_route_score,
        )
        for name, slots in s_bad.items():
            assert slots["codex:gpt-6.3-astra"]["score"] <= stale_script_scores[name], (
                bad_label,
                name,
                slots["codex:gpt-6.3-astra"],
            )

    # 3. String window_minutes ('10080', '0', 'abc') must never raise TypeError
    for wm in ("10080", "0", "abc"):
        r_wm, s_wm = eval_all(
            "codex",
            [bar(window_minutes=wm, remaining_ratio=0.5, resets_at=future_reset)],
            "codex:gpt-6.3-astra",
        )
        assert r_wm["candidates"][0]["routable"] is True, wm
        assert r_wm["candidates"][0]["remaining_ratio"] == pytest.approx(0.5), wm
        for name, slots in s_wm.items():
            assert slots["codex:gpt-6.3-astra"]["remaining_ratio"] == pytest.approx(
                0.5
            ), (wm, name)

    # 4a. AGY gemini-only 0% (sibling claude_gpt unknown) -> AGY stays routable in routing.py,
    #     gemini pool alert emitted, and x9run/x9eval block only gemini while keeping claude-opus eligible
    r_agy, s_agy = eval_all(
        "agy",
        [bar("agy:gemini:five-hour", remaining_ratio=0.0, resets_at=future_reset)],
        "agy:gemini-helium-high,agy:claude-opus-5-5",
    )
    assert r_agy["candidates"][0]["routable"] is True, r_agy["candidates"][0]
    assert any(
        a["agent"] == "agy" and a.get("pool") == "gemini" and a["severity"] == "blocked"
        for a in r_agy["draining_alerts"]
    ), r_agy["draining_alerts"]
    for name, slots in s_agy.items():
        assert slots["agy:gemini-helium-high"]["status"] == "blocked", name
        assert slots["agy:claude-opus-5-5"]["status"] == "eligible", name

    # 4b. Claude fable-only 0% (account unknown) -> Claude stays routable in routing.py,
    #     fable pool alert emitted, and x9run/x9eval block only fable while keeping opus eligible
    r_cl, s_cl = eval_all(
        "claude",
        [bar("tokscale:claude:fable", remaining_ratio=0.0, resets_at=future_reset)],
        "claude:claude-fable-5-1,claude:claude-opus-5-5",
    )
    assert r_cl["candidates"][0]["routable"] is True, r_cl["candidates"][0]
    assert any(
        a["agent"] == "claude"
        and a.get("pool") == "fable"
        and a["severity"] == "blocked"
        for a in r_cl["draining_alerts"]
    ), r_cl["draining_alerts"]
    for name, slots in s_cl.items():
        assert slots["claude:claude-fable-5-1"]["status"] == "blocked", name
        assert slots["claude:claude-opus-5-5"]["status"] == "eligible", name

    # 5. Naive ISO past, ms-epoch past -> stale in all 3; huge int reset -> never crashes
    for reset_label, reset_val in (
        ("naive-iso-past", naive_past_iso),
        ("ms-epoch-past", past_reset * 1000),
    ):
        bars_exp = [bar(remaining_ratio=0.0, resets_at=reset_val)]
        assert native_quota.is_window_stale(bars_exp[0], now=now_s) is True, reset_label
        r_exp, s_exp = eval_all("codex", bars_exp, "codex:gpt-6.3-astra")
        assert r_exp["candidates"][0]["routable"] is True, reset_label
        assert r_exp["candidates"][0]["drain_state"] == "stale", reset_label
        for name, ns in scripts.items():
            summary = ns["_summarize_windows"](bars_exp, now_s=now_s)
            assert summary is not None and summary["stale"] is True, (reset_label, name)
            assert s_exp[name]["codex:gpt-6.3-astra"]["status"] == "eligible", (
                reset_label,
                name,
            )

    huge_bars = [bar(remaining_ratio=0.5, resets_at=10**400)]
    r_huge, s_huge = eval_all("codex", huge_bars, "codex:gpt-6.3-astra")
    assert r_huge["candidates"][0]["routable"] is True
    assert r_huge["candidates"][0]["remaining_ratio"] == pytest.approx(0.5)
    for name, slots in s_huge.items():
        assert slots["codex:gpt-6.3-astra"]["remaining_ratio"] == pytest.approx(0.5), (
            name
        )

    # 6. _local_board must keep Gemini-only OMP history (routable sibling + pool alert)
    omp_single_db = tmp_path / "omp-gemini-only.db"
    conn = sqlite3.connect(omp_single_db)
    conn.execute(
        """
        CREATE TABLE usage_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            recorded_at INTEGER NOT NULL,
            provider TEXT NOT NULL,
            account_key TEXT NOT NULL,
            email TEXT,
            account_id TEXT,
            limit_id TEXT NOT NULL,
            label TEXT NOT NULL,
            window_label TEXT,
            used_fraction REAL,
            status TEXT,
            resets_at INTEGER
        )
        """
    )
    conn.execute(
        """
        INSERT INTO usage_history (
            recorded_at, provider, account_key, email, account_id,
            limit_id, label, window_label, used_fraction, status, resets_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            int((now_s - 60) * 1000),
            "google-antigravity",
            "acct-g",
            "founder@vetcoders.io",
            "acc-g",
            "agy:weekly",
            "Gemini",
            "Weekly",
            1.0,
            "exhausted",
            future_reset * 1000,
        ),
    )
    conn.commit()
    conn.close()
    local_board = routing._local_board(
        home=tmp_path / "vc-home-single-pool", omp_db_path=omp_single_db
    )
    local_dec = routing.evaluate_fleet_routing(candidates=["agy"], board=local_board)
    assert local_dec["candidates"][0]["routable"] is True
    assert any(
        a["agent"] == "agy" and a.get("pool") == "gemini" and a["severity"] == "blocked"
        for a in local_dec["draining_alerts"]
    ), local_dec["draining_alerts"]
