"""Quota-aware fleet routing and automated draining SDK.

Reads live quota & drain telemetry from the local vc-server (`/api/usage/quota`)
with a deterministic local fallback over `~/.vibecrafted/telemetry/*/quota.json`
and `~/.omp/agent/agent.db` (`usage_history`). Never invokes provider networks
unless `refresh=True` is explicitly requested.
"""

from __future__ import annotations

import http.client
import json
import os
import urllib.parse
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from vibecrafted_core.runtime.telemetry import native_quota

ROUTING_SCHEMA = "vibecrafted.quota-routing.v1"
MODEL_ROUTING_SCHEMA = "vibecrafted.model-routing.v1"
DRAIN_SCHEMA = "vibecrafted.telemetry-drain.v1"

DEFAULT_ROUTABLE_AGENTS: tuple[str, ...] = (
    "claude",
    "codex",
    "agy",
    "grok",
    "cursor",
    "copilot",
    "kimi",
    "junie",
)

_TASK_CLASS_BONUS: dict[str, dict[str, int]] = {
    "light": {
        "grok": 12,
        "cursor": 12,
        "kimi": 12,
        "agy": 6,
        "copilot": 6,
        "codex": -8,
        "claude": -8,
    },
    "heavy": {
        "claude": 12,
        "codex": 12,
        "agy": 8,
        "grok": 2,
        "cursor": 2,
        "kimi": -4,
        "copilot": -4,
        "junie": -4,
    },
    "architect": {
        "claude": 12,
        "codex": 12,
        "agy": 8,
        "grok": 2,
        "cursor": 2,
        "kimi": -4,
        "copilot": -4,
        "junie": -4,
    },
    "medium": {
        "claude": 6,
        "codex": 6,
        "agy": 6,
        "grok": 6,
        "cursor": 6,
    },
}

_SEVERITY_RANK = {"blocked": 0, "critical": 1, "warning": 2}


def _now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _server_base_url(base_url: str | None = None) -> str:
    if base_url:
        return base_url.rstrip("/")
    env_url = os.environ.get("VIBECRAFTED_SERVER_URL", "").strip()
    if env_url:
        return env_url.rstrip("/")
    port = os.environ.get("VIBECRAFTED_SERVER_PORT", "19432").strip() or "19432"
    return f"http://127.0.0.1:{port}"


def _local_board(
    agents: Sequence[str] | None = None,
    *,
    home: Path | None = None,
    omp_db_path: Path | None = None,
) -> dict[str, Any]:
    vc_home = (
        home
        if home is not None
        else Path(os.environ.get("VIBECRAFTED_HOME", "~/.vibecrafted")).expanduser()
    )
    wanted = (
        tuple(a.strip().lower() for a in agents if a and a.strip())
        if agents
        else (*DEFAULT_ROUTABLE_AGENTS, "omp")
    )
    rows: list[dict[str, Any]] = []
    for agent_id in wanted:
        quota_file = vc_home / "telemetry" / agent_id / "quota.json"
        if agent_id == "agy" and not quota_file.is_file():
            quota_file = (
                Path.home() / ".gemini" / "agy-monitor" / "runtime" / "quota.json"
            )
        elif agent_id == "kimi" and not quota_file.is_file():
            quota_file = Path.home() / ".kimi-code" / "runtime" / "quota.json"

        raw: dict[str, Any] = {}
        if quota_file.is_file():
            try:
                loaded = json.loads(quota_file.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    raw = loaded
            except (OSError, ValueError):
                raw = {}

        quota_block = raw.get("quota") if isinstance(raw.get("quota"), dict) else {}
        windows = (
            quota_block.get("windows")
            if isinstance(quota_block.get("windows"), list)
            else []
        )
        all_windows_stale = bool(windows) and all(
            isinstance(w, dict) and w.get("stale") for w in windows
        )
        if (
            not windows or all_windows_stale
        ) and agent_id in native_quota.OMP_PROVIDER_MAP:
            omp_obs = native_quota.collect_omp_usage_history(
                agent_id, db_path=omp_db_path
            )
            omp_windows = omp_obs.get("windows")
            if omp_windows and (
                not windows or any(not w.get("stale") for w in omp_windows)
            ):
                windows = omp_windows

        metrics = raw.get("metrics") if isinstance(raw.get("metrics"), dict) else {}
        tokens = int(
            metrics.get("processed_total") or metrics.get("estimated_tokens") or 0
        )
        drain = (
            native_quota.compute_drain_metrics(
                agent_id, windows, tokens_recent_24h=tokens
            )
            if windows or not isinstance(quota_block.get("drain"), dict)
            else quota_block["drain"]
        )

        bars = []
        for w in windows:
            if not isinstance(w, dict):
                continue
            bars.append(
                {
                    "id": w.get("id") or w.get("label") or "quota",
                    "label": w.get("label") or w.get("id") or "quota",
                    "ratio": w.get("used_ratio"),
                    "remaining_ratio": w.get("remaining_ratio"),
                    "window_minutes": w.get("window_minutes"),
                    "resets_at": w.get("resets_at"),
                    "stale": bool(w.get("stale")),
                }
            )

        state = "unknown"
        if drain["state"] == "exhausted":
            state = "exhausted"
        elif drain["state"] in {"critical", "draining"}:
            state = "low"
        elif drain["state"] == "stale":
            state = "stale"
        elif bars:
            state = "stale" if all(b.get("stale") for b in bars) else "ok"
        elif raw:
            state = "unknown"
        else:
            state = "absent"

        rows.append(
            {
                "id": agent_id,
                "agent": agent_id,
                "name": agent_id.capitalize(),
                "present": bool(raw or bars),
                "state": state,
                "tokens": tokens,
                "bars": bars,
                "drain": drain,
            }
        )

    board = {
        "schema": "vibecrafted.quota-dashboard.v1",
        "generated_at": _now_iso(),
        "agents": rows,
        "draining_alerts": _alerts_from_agents(rows),
    }
    return board


def fetch_quota_board(
    *,
    refresh: bool = False,
    agents: Sequence[str] | None = None,
    base_url: str | None = None,
    timeout_s: float = 4.0,
    home: Path | None = None,
    omp_db_path: Path | None = None,
) -> dict[str, Any]:
    """Fetch live quota board from vc-server, falling back to local files if unreachable."""
    default_home = (Path.home() / ".vibecrafted").resolve()
    custom_home_env = os.environ.get("VIBECRAFTED_HOME", "").strip()
    isolated_home = home is not None or (
        bool(custom_home_env)
        and Path(custom_home_env).expanduser().resolve() != default_home
    )
    explicit_server = bool(
        base_url
        or os.environ.get("VIBECRAFTED_SERVER_URL", "").strip()
        or os.environ.get("VIBECRAFTED_SERVER_PORT", "").strip()
    )
    if isolated_home and not explicit_server:
        return _local_board(agents=agents, home=home, omp_db_path=omp_db_path)

    params: dict[str, str] = {}
    if refresh:
        params["refresh"] = "preflight"
    if agents:
        params["agents"] = ",".join(a.strip().lower() for a in agents if a.strip())
    query = f"?{urllib.parse.urlencode(params)}" if params else ""
    parsed = urllib.parse.urlsplit(
        f"{_server_base_url(base_url)}/api/usage/quota{query}"
    )
    if parsed.scheme in {"http", "https"} and parsed.hostname:
        conn_cls = (
            http.client.HTTPSConnection
            if parsed.scheme == "https"
            else http.client.HTTPConnection
        )
        path_with_query = parsed.path or "/api/usage/quota"
        if parsed.query:
            path_with_query = f"{path_with_query}?{parsed.query}"
        conn = conn_cls(parsed.hostname, parsed.port, timeout=timeout_s)
        try:
            conn.request("GET", path_with_query, headers={"Accept": "application/json"})
            resp = conn.getresponse()
            if resp.status == 200:
                payload = json.loads(resp.read().decode("utf-8"))
                if isinstance(payload, dict) and isinstance(
                    payload.get("agents"), list
                ):
                    return payload
        except (OSError, ValueError, http.client.HTTPException):
            pass
        finally:
            conn.close()
    return _local_board(agents=agents, home=home, omp_db_path=omp_db_path)


def _truthy_env(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in {"1", "true", "yes", "on"}


def maybe_collect_tokscale(
    state_home: str | Path | None = None,
) -> dict[str, Any] | None:
    """Optional tokscale reading. Startup reads cache/import; CLI only on refresh."""
    if _truthy_env("VIBECRAFTED_TOKSCALE_DISABLE"):
        return None
    try:
        from vibecrafted_core.runtime.telemetry.tokscale import collect_tokscale_usage
    except ImportError:
        return None
    reading = collect_tokscale_usage(
        state_home=Path(state_home).expanduser() if state_home else None
    )
    if not isinstance(reading, dict):
        return None
    if reading.get("status") in {"unavailable", "absent"} and not reading.get("models"):
        return None
    return reading


def _tightest_bar(bars: list[dict[str, Any]]) -> dict[str, Any] | None:
    valid = [
        b for b in bars if isinstance(b, dict) and b.get("remaining_ratio") is not None
    ]
    if not valid:
        return None
    fresh = [b for b in valid if not b.get("stale")]
    pool = fresh if fresh else valid
    primary = [b for b in pool if not native_quota._is_auxiliary_credit_window(b)]
    eval_pool = primary if primary else pool
    return min(eval_pool, key=lambda b: float(b["remaining_ratio"]))


def _ensure_drain(agent_row: dict[str, Any]) -> dict[str, Any]:
    existing = agent_row.get("drain")
    bars = agent_row.get("bars") if isinstance(agent_row.get("bars"), list) else []
    if (
        isinstance(existing, dict)
        and "state" in existing
        and "routing_score" in existing
    ):
        if not bars or existing.get("state") != "exhausted":
            return existing
        tightest = _tightest_bar(bars)
        all_bars_stale = all(b.get("stale") for b in bars if isinstance(b, dict))
        if (
            not all_bars_stale
            and tightest is not None
            and float(tightest.get("remaining_ratio", 0.0)) <= 0.01
        ):
            return existing
    windows = [
        {
            "id": b.get("id"),
            "label": b.get("label"),
            "window_minutes": b.get("window_minutes"),
            "remaining_ratio": b.get("remaining_ratio"),
            "used_ratio": b.get("ratio"),
            "resets_at": b.get("resets_at"),
            "stale": bool(b.get("stale")),
        }
        for b in bars
        if isinstance(b, dict) and b.get("remaining_ratio") is not None
    ]
    tokens = int(agent_row.get("tokens") or 0)
    return native_quota.compute_drain_metrics(
        str(agent_row.get("id") or agent_row.get("agent") or "unknown"),
        windows,
        tokens_recent_24h=tokens,
    )


def _alerts_from_agents(agents: list[dict[str, Any]]) -> list[dict[str, Any]]:
    alerts: list[dict[str, Any]] = []
    for row in agents:
        if not isinstance(row, dict):
            continue
        drain = _ensure_drain(row)
        d_state = str(drain.get("state") or "idle")
        severity = {
            "exhausted": "blocked",
            "critical": "critical",
            "draining": "warning",
        }.get(d_state)
        if severity is None:
            continue
        bars = row.get("bars") if isinstance(row.get("bars"), list) else []
        tightest = _tightest_bar(bars)
        alerts.append(
            {
                "agent": str(row.get("id") or row.get("agent") or ""),
                "severity": severity,
                "drain_state": d_state,
                "remaining_ratio": tightest.get("remaining_ratio")
                if tightest
                else None,
                "burn_rate_pct_per_hour": drain.get("burn_rate_pct_per_hour"),
                "eta_exhaustion_seconds": drain.get("eta_exhaustion_seconds"),
                "resets_at": tightest.get("resets_at") if tightest else None,
                "recommended_action": drain.get("recommended_action", "throttle"),
                "reason": drain.get("reason", ""),
            }
        )
    alerts.sort(
        key=lambda a: (
            _SEVERITY_RANK.get(str(a.get("severity")), 9),
            str(a.get("agent")),
        )
    )
    return alerts


def draining_alerts(
    board: dict[str, Any] | None = None,
    *,
    refresh: bool = False,
) -> list[dict[str, Any]]:
    """Return active draining/critical/exhausted alerts across all telemetry providers."""
    snapshot = board if board is not None else fetch_quota_board(refresh=refresh)
    if isinstance(snapshot.get("draining_alerts"), list):
        return list(snapshot["draining_alerts"])
    agents = snapshot.get("agents") if isinstance(snapshot.get("agents"), list) else []
    return _alerts_from_agents(agents)


def evaluate_fleet_routing(
    *,
    task_class: str = "medium",
    candidates: Sequence[str] | None = None,
    exclude: Sequence[str] | None = None,
    board: dict[str, Any] | None = None,
    refresh: bool = False,
) -> dict[str, Any]:
    """Rank fleet agents by live quota headroom, draining velocity, and task class."""
    normalized_class = (task_class or "medium").strip().lower() or "medium"
    snapshot = board if board is not None else fetch_quota_board(refresh=refresh)
    agents = snapshot.get("agents") if isinstance(snapshot.get("agents"), list) else []
    alerts = _alerts_from_agents(agents)

    allow_set = (
        {c.strip().lower() for c in candidates if c and c.strip()}
        if candidates
        else None
    )
    deny_set = {e.strip().lower() for e in (exclude or ()) if e and e.strip()}
    bonuses = _TASK_CLASS_BONUS.get(normalized_class, _TASK_CLASS_BONUS["medium"])

    ranked: list[dict[str, Any]] = []
    for row in agents:
        if not isinstance(row, dict):
            continue
        agent_id = str(row.get("id") or row.get("agent") or "").strip().lower()
        if not agent_id or agent_id == "omp":
            continue
        if allow_set is not None and agent_id not in allow_set:
            continue
        if agent_id in deny_set:
            continue
        drain = _ensure_drain(row)
        state = str(row.get("state") or "unknown")
        routable = bool(drain.get("routable", True)) and state != "exhausted"
        base_score = int(drain.get("routing_score", 70))
        adjusted = (
            0
            if not routable
            else max(1, min(100, base_score + bonuses.get(agent_id, 0)))
        )
        bars = row.get("bars") if isinstance(row.get("bars"), list) else []
        tightest = _tightest_bar(bars)
        ranked.append(
            {
                "agent": agent_id,
                "state": state,
                "drain_state": str(drain.get("state") or "idle"),
                "routable": routable,
                "routing_score": adjusted,
                "remaining_ratio": tightest.get("remaining_ratio")
                if tightest
                else None,
                "resets_at": tightest.get("resets_at") if tightest else None,
                "eta_exhaustion_seconds": drain.get("eta_exhaustion_seconds"),
                "recommended_action": str(drain.get("recommended_action") or "use"),
                "reason": str(drain.get("reason") or ""),
            }
        )

    ranked.sort(
        key=lambda c: (not c["routable"], -int(c["routing_score"]), str(c["agent"]))
    )
    fallback_chain = [c["agent"] for c in ranked if c["routable"]]
    return {
        "schema": ROUTING_SCHEMA,
        "generated_at": _now_iso(),
        "task_class": normalized_class,
        "recommended_agent": fallback_chain[0] if fallback_chain else None,
        "fallback_chain": fallback_chain,
        "draining_alerts": alerts,
        "candidates": ranked,
    }


def pick_agent(
    *,
    task_class: str = "medium",
    candidates: Sequence[str] | None = None,
    exclude: Sequence[str] | None = None,
    board: dict[str, Any] | None = None,
) -> str | None:
    """Return the highest-headroom routable agent for a given task class."""
    decision = evaluate_fleet_routing(
        task_class=task_class,
        candidates=candidates,
        exclude=exclude,
        board=board,
    )
    return decision.get("recommended_agent")


def drain_report(
    *,
    board: dict[str, Any] | None = None,
    refresh: bool = False,
) -> dict[str, Any]:
    """Return automated draining report across all telemetry providers."""
    snapshot = board if board is not None else fetch_quota_board(refresh=refresh)
    agents = snapshot.get("agents") if isinstance(snapshot.get("agents"), list) else []
    alerts = _alerts_from_agents(agents)
    rows = []
    for row in agents:
        if not isinstance(row, dict):
            continue
        drain = _ensure_drain(row)
        bars = row.get("bars") if isinstance(row.get("bars"), list) else []
        tightest = _tightest_bar(bars)
        rows.append(
            {
                "agent": str(row.get("id") or row.get("agent") or ""),
                "state": str(row.get("state") or "unknown"),
                "drain": drain,
                "remaining_ratio": tightest.get("remaining_ratio")
                if tightest
                else None,
                "resets_at": tightest.get("resets_at") if tightest else None,
            }
        )
    return {
        "schema": DRAIN_SCHEMA,
        "generated_at": _now_iso(),
        "draining_count": len(alerts),
        "draining_alerts": alerts,
        "agents": rows,
    }


def evaluate_model_routing(
    *,
    tier: str | None = None,
    selection: str | None = None,
    config_path: str | Path | None = None,
    repo: str | Path | None = None,
    state_home: str | Path | None = None,
    telemetry_snapshot: str | Path | None = None,
    capabilities_file: str | Path | None = None,
    audit_inputs: Sequence[str | Path] | None = None,
    eval_inputs: Sequence[str | Path] | None = None,
    refresh: bool = False,
) -> dict[str, Any]:
    """Rank and gate concrete agent:model[:effort] slots from live + historical telemetry."""
    from runpy import run_path

    from .package_resources import resource_path

    ops_script = resource_path("skills", "x9run", "scripts", "x9run_ops.py")
    ns = run_path(str(ops_script))
    board = (
        fetch_quota_board(
            refresh=refresh,
            home=Path(state_home).expanduser() if state_home else None,
        )
        if telemetry_snapshot is None
        else None
    )
    tokscale = maybe_collect_tokscale(state_home=state_home)
    if tokscale is not None and board is not None:
        board = dict(board)
        board["tokscale"] = tokscale
    return ns["evaluate_model_routing"](
        selection=selection or tier,
        config_path=str(config_path) if config_path else None,
        repo=str(repo) if repo else None,
        state_home=str(state_home) if state_home else None,
        telemetry_snapshot=str(telemetry_snapshot) if telemetry_snapshot else None,
        quota_board=board,
        capabilities_file=str(capabilities_file) if capabilities_file else None,
        audit_inputs=[str(p) for p in (audit_inputs or ())],
        eval_inputs=[str(p) for p in (eval_inputs or ())],
    )
