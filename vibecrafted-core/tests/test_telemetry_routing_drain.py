"""Tests for OMP usage_history native quota collection, drain telemetry, and SDK routing."""

from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path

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
        # Antigravity exhausted (100% used)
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
