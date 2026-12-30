"""Quota-aware fleet routing and automated draining SDK.

Reads live quota & drain telemetry from the local vc-server (`/api/usage/quota`)
with a deterministic local fallback over `~/.vibecrafted/telemetry/*/quota.json`
and `~/.omp/agent/agent.db` (`usage_history`). Never invokes provider networks
unless `refresh=True` is explicitly requested.
"""

from __future__ import annotations

import http.client
import json
import math
import os
import re
import shutil
import subprocess
import urllib.parse
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta, timezone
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


_TOKSCALE_AGENT_IDS = {
    "claude": "claude",
    "codex": "codex",
    "openai": "codex",
    "chatgpt": "codex",
    "grok": "grok",
    "xai": "grok",
    "copilot": "copilot",
    "github-copilot": "copilot",
    "cursor": "cursor",
    "antigravity": "agy",
    "gemini": "agy",
    "agy": "agy",
    "google": "agy",
    "kimi": "kimi",
    "junie": "junie",
}
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_AGY_LIMIT_RE = re.compile(
    r"^(?P<head>.+?)\s+Limit Remaining\s+(?P<pct>\d+(?:\.\d+)?)%\s*(?P<when>.*)$"
)
_AGY_WHEN_RE = re.compile(
    r"(?P<date>\d{4}-\d{2}-\d{2})\s+(?P<time>\d{2}:\d{2})(?:\s+(?P<tz>[A-Za-z]{2,5}))?"
)
_AGY_TZ_HOURS = {
    "UTC": 0,
    "GMT": 0,
    "CET": 1,
    "CEST": 2,
    "EST": -5,
    "EDT": -4,
    "PST": -8,
    "PDT": -7,
}


def _vc_home(home: Path | None) -> Path:
    if home is not None:
        return home
    return Path(os.environ.get("VIBECRAFTED_HOME", "~/.vibecrafted")).expanduser()


def _split_server_url(url: str) -> urllib.parse.SplitResult | None:
    try:
        parts = urllib.parse.urlsplit(url)
        _ = parts.port  # urlsplit validates the port lazily.
    except ValueError:
        return None
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        return None
    return parts


def _guardian_server_url(
    home: Path | None = None, *, now: float | None = None
) -> str | None:
    """Return a ready http(s) guardian URL, or None when the file is unusable."""
    path = _vc_home(home) / "server" / "guardian.execution.json"
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(loaded, dict) or loaded.get("ready") is not True:
        return None
    if "expires_at" in loaded:
        expires = native_quota._window_epoch(loaded["expires_at"])
        if expires is None or expires <= _clock_s(now):
            return None
    url = loaded.get("server_url")
    if not isinstance(url, str):
        return None
    cleaned = url.strip()
    return cleaned.rstrip("/") if _split_server_url(cleaned) is not None else None


def _server_base_url(base_url: str | None = None, *, home: Path | None = None) -> str:
    if base_url:
        return base_url.rstrip("/")
    env_url = os.environ.get("VIBECRAFTED_SERVER_URL", "").strip()
    if env_url:
        return env_url.rstrip("/")
    port = os.environ.get("VIBECRAFTED_SERVER_PORT", "").strip()
    if port:
        return f"http://127.0.0.1:{port}"
    guardian = _guardian_server_url(home=home)
    if guardian:
        return guardian
    return "http://127.0.0.1:19432"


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
        governing = native_quota.select_governing_window(agent_id, windows)
        if (
            governing is None or native_quota.is_window_stale(governing)
        ) and agent_id in native_quota.OMP_PROVIDER_MAP:
            omp_obs = native_quota.collect_omp_usage_history(
                agent_id, db_path=omp_db_path
            )
            omp_windows = omp_obs.get("windows") or []
            fallback = native_quota.select_governing_window(agent_id, omp_windows)
            omp_pools = native_quota.summarize_agent_pools(agent_id, omp_windows)
            local_pools = native_quota.summarize_agent_pools(agent_id, windows)
            omp_has_fresh = any(not p["stale"] for p in omp_pools)
            local_has_fresh = any(not p["stale"] for p in local_pools)
            if (
                (
                    fallback is not None
                    and (
                        governing is None or not native_quota.is_window_stale(fallback)
                    )
                )
                or (omp_has_fresh and not local_has_fresh)
                or (not windows and bool(omp_pools))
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

        bars = _bars_from_windows(windows)

        state = _state_for_drain(drain, bars) if raw or bars else "absent"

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


def _clock_s(now: float | None) -> float:
    return datetime.now(UTC).timestamp() if now is None else float(now)


def _clamp_ratio(value: float) -> float:
    return round(max(0.0, min(1.0, value)), 4)


def _optional_float(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, str):
        value = value.strip().rstrip("%")
    elif not isinstance(value, (int, float)):
        return None
    try:
        val = float(value)
    except (ValueError, OverflowError):
        return None
    return val if math.isfinite(val) else None


def _ratio_pair(
    raw: dict[str, Any], *, used_key: str, remaining_key: str, percent: bool
) -> tuple[float, float] | None:
    used = _optional_float(raw.get(used_key))
    remaining = _optional_float(raw.get(remaining_key))
    for value, parsed in (
        (raw.get(used_key), used),
        (raw.get(remaining_key), remaining),
    ):
        if (
            parsed is None
            and value is not None
            and not (isinstance(value, str) and not value.strip())
        ):
            return None
    if used is None and remaining is None:
        return None
    scale = 100.0 if percent else 1.0
    if used is not None:
        used = used / scale
    if remaining is not None:
        remaining = remaining / scale
    if used is None and remaining is not None:
        used = 1.0 - remaining
    if remaining is None and used is not None:
        remaining = 1.0 - used
    if used is None or remaining is None:
        return None
    return _clamp_ratio(used), _clamp_ratio(remaining)


def _window_minutes_for_label(label: str) -> int | None:
    normalized = re.sub(r"[^a-z0-9]+", " ", label.lower()).strip()
    words = set(normalized.split())
    if "5h" in words or "5 hour" in normalized or "five hour" in normalized:
        return 300
    if words & {"daily", "24h", "1d"} or "1 day" in normalized:
        return 1440
    if (
        words & {"monthly", "30d", "chat", "completions", "premium"}
        or "30 day" in normalized
        or "thirty day" in normalized
    ):
        return 43200
    if (
        words & {"weekly", "7d", "1w"}
        or "7 day" in normalized
        or "seven day" in normalized
        or "1 week" in normalized
    ):
        return 10080
    return None


def _slug(label: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", label.lower()).strip("-")
    return slug or "quota"


def _parse_reset_epoch_strict(value: Any) -> tuple[int | None, bool]:
    if value is None or (isinstance(value, str) and value.strip() in {"", "-"}):
        return None, True
    epoch = native_quota._window_epoch(value)
    return (int(epoch), True) if epoch is not None else (None, False)


def _parse_reset_epoch(value: Any) -> int | None:
    return _parse_reset_epoch_strict(value)[0]


def _tokscale_provider_rows(payload: Any) -> list[Any]:
    if isinstance(payload, list):
        return payload
    if not isinstance(payload, dict):
        return []
    for key in ("providers", "usage", "entries"):
        block = payload.get(key)
        if isinstance(block, list):
            return block
        if isinstance(block, dict):
            rows: list[Any] = []
            for name, item in block.items():
                if isinstance(item, dict) and "provider" not in item:
                    rows.append({**item, "provider": name})
                else:
                    rows.append(item)
            return rows
    return []


def parse_tokscale_usage_json(
    payload: Any, *, now: float | None = None
) -> dict[str, list[dict[str, Any]]]:
    """Map a `tokscale usage --json` payload onto canonical quota windows."""
    now_s = _clock_s(now)
    grouped: dict[str, list[dict[str, Any]]] = {}
    for entry in _tokscale_provider_rows(payload):
        if not isinstance(entry, dict):
            continue
        provider = str(entry.get("provider") or "").strip()
        agent_id = _TOKSCALE_AGENT_IDS.get(provider.lower())
        if agent_id is None:
            continue
        metrics = entry.get("metrics")
        if not isinstance(metrics, list):
            continue
        freshness = (
            entry.get("freshness") if isinstance(entry.get("freshness"), dict) else {}
        )
        fresh_stale = bool(freshness.get("stale", False))
        for metric in metrics:
            if not isinstance(metric, dict):
                continue
            ratios = _ratio_pair(
                metric,
                used_key="used_percent",
                remaining_key="remaining_percent",
                percent=True,
            )
            if ratios is None:
                ratios = _ratio_pair(
                    metric,
                    used_key="used_ratio",
                    remaining_key="remaining_ratio",
                    percent=False,
                )
            if ratios is None:
                continue
            used_ratio, remaining_ratio = ratios
            metric_label = str(metric.get("label") or "quota").strip() or "quota"
            resets_at, reset_ok = _parse_reset_epoch_strict(metric.get("resets_at"))
            if not reset_ok:
                continue
            window_minutes = _window_minutes_for_label(metric_label)
            window = {
                "id": f"tokscale:{agent_id}:{_slug(metric_label)}",
                "label": f"{provider or agent_id} {metric_label}",
                "used_ratio": used_ratio,
                "remaining_ratio": remaining_ratio,
                "window_minutes": window_minutes,
                "resets_at": resets_at,
                "stale": fresh_stale or (resets_at is not None and resets_at <= now_s),
                "source": "tokscale.usage.cli",
            }
            if (
                window_minutes is None
                and agent_id == "claude"
                and native_quota.window_pool_key(agent_id, window) != "default"
            ):
                window["window_minutes"] = 10080
            grouped.setdefault(agent_id, []).append(window)
    return grouped


def _agy_reset_epoch_strict(when: str) -> tuple[int | None, bool]:
    text = when.strip()
    if not text or text == "-":
        return None, True
    epoch, ok = _parse_reset_epoch_strict(text)
    if ok and epoch is not None:
        return epoch, True
    match = _AGY_WHEN_RE.search(text)
    if match is None:
        return None, False
    try:
        parsed = datetime.strptime(
            f"{match.group('date')} {match.group('time')}", "%Y-%m-%d %H:%M"
        )
    except ValueError:
        return None, False
    tz_name = (match.group("tz") or "").upper()
    offset_hours = _AGY_TZ_HOURS.get(tz_name, 0)
    parsed = parsed.replace(tzinfo=timezone(timedelta(hours=offset_hours)))
    return int(parsed.timestamp()), True


def _agy_reset_epoch(when: str) -> int | None:
    return _agy_reset_epoch_strict(when)[0]


def _agy_pool_and_window(head: str) -> tuple[str, str]:
    tokens = head.split()
    if len(tokens) >= 2 and f"{tokens[-2]} {tokens[-1]}".lower() == "five hour":
        return " ".join(tokens[:-2]), f"{tokens[-2]} {tokens[-1]}"
    if not tokens:
        return head.strip(), "quota"
    return " ".join(tokens[:-1]), tokens[-1]


def parse_agy_usage_text(
    raw_text: str, *, now: float | None = None
) -> list[dict[str, Any]]:
    """Parse `agy usage` text, including spinner frames and ANSI color."""
    now_s = _clock_s(now)
    cleaned = _ANSI_RE.sub("", raw_text or "")
    windows: list[dict[str, Any]] = []
    for raw_line in cleaned.split("\n"):
        line = raw_line.split("\r")[-1].strip()
        match = _AGY_LIMIT_RE.match(line)
        if match is None:
            continue
        pool, window_name = _agy_pool_and_window(match.group("head"))
        remaining_ratio = _clamp_ratio(float(match.group("pct")) / 100.0)
        used_ratio = _clamp_ratio(1.0 - remaining_ratio)
        label = f"{pool} {window_name}".strip()
        resets_at, reset_ok = _agy_reset_epoch_strict(match.group("when") or "")
        if not reset_ok:
            continue
        windows.append(
            {
                "id": f"agy:{_slug(pool)}:{_slug(window_name)}",
                "label": label,
                "used_ratio": used_ratio,
                "remaining_ratio": remaining_ratio,
                "window_minutes": _window_minutes_for_label(f"{window_name} {label}"),
                "resets_at": resets_at,
                "stale": resets_at is not None and resets_at <= now_s,
                "source": "agy.usage.cli",
            }
        )
    return windows


def _default_cli_runner(cmd: list[str], *, timeout: float) -> tuple[int, str, str]:
    try:
        completed = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return 127, "", ""
    return completed.returncode, completed.stdout or "", completed.stderr or ""


def collect_live_cli_quota_windows(
    *,
    agents: Sequence[str] | None = None,
    timeout_s: float = 8.0,
    now: float | None = None,
    cli_runner: Callable[..., tuple[int, str, str]] | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Read live tokscale and agy quota CLIs into canonical windows.

    A caller-supplied ``cli_runner`` is invoked even when the binaries are
    absent from PATH. The default runner skips a missing binary silently.
    """
    wanted = (
        None
        if agents is None
        else {str(agent).strip().lower() for agent in agents if str(agent).strip()}
    )
    run_agy = wanted is None or "agy" in wanted
    run_tokscale = wanted is None or any(agent != "agy" for agent in wanted)

    def _invoke(cmd: list[str]) -> tuple[int, str, str] | None:
        if cli_runner is not None:
            return cli_runner(cmd, timeout=timeout_s)
        if shutil.which(cmd[0]) is None:
            return None
        return _default_cli_runner(cmd, timeout=timeout_s)

    collected: dict[str, list[dict[str, Any]]] = {}
    if run_tokscale:
        invoked = _invoke(["tokscale", "--no-spinner", "usage", "--json"])
        if invoked is not None and invoked[0] == 0 and invoked[1].strip():
            try:
                payload = json.loads(invoked[1])
            except ValueError:
                payload = None
            if payload is not None:
                for agent_id, windows in parse_tokscale_usage_json(
                    payload, now=now
                ).items():
                    if windows and (wanted is None or agent_id in wanted):
                        collected[agent_id] = windows
    if run_agy:
        invoked = _invoke(["agy", "usage"])
        if invoked is not None and invoked[0] == 0 and invoked[1].strip():
            windows = parse_agy_usage_text(invoked[1], now=now)
            if windows and (wanted is None or "agy" in wanted):
                collected["agy"] = windows
    return collected


def _bars_from_windows(windows: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    bars: list[dict[str, Any]] = []
    for window in windows:
        if not isinstance(window, dict):
            continue
        # Preserve malformed evidence through a board round trip.
        remaining = native_quota.window_remaining_ratio(window)
        used = window.get("used_ratio")
        bars.append(
            {
                "id": window.get("id") or window.get("label") or "quota",
                "label": window.get("label") or window.get("id") or "quota",
                "ratio": used if used is not None else window.get("ratio"),
                "remaining_ratio": remaining
                if remaining is not None
                else window.get("remaining_ratio"),
                "window_minutes": window.get("window_minutes"),
                "resets_at": window.get("resets_at"),
                "stale": native_quota.is_window_stale(window),
                **({"source": window["source"]} if window.get("source") else {}),
                **{
                    key: window[key]
                    for key in ("burn_rate_pct_per_hour", "eta_exhaustion_seconds")
                    if window.get(key) is not None
                },
            }
        )
    return bars


def _state_for_drain(drain: dict[str, Any], bars: Sequence[dict[str, Any]]) -> str:
    if drain.get("state") == "exhausted":
        return "exhausted"
    if drain.get("state") in {"critical", "draining"}:
        return "low"
    if drain.get("state") == "stale":
        return "stale"
    dict_bars = [bar for bar in bars if isinstance(bar, dict)]
    if not dict_bars:
        return "unknown"
    all_stale = all(native_quota.is_window_stale(bar) for bar in dict_bars)
    return "stale" if all_stale else "ok"


_GENERIC_WINDOW_TOKENS = frozenset(
    [
        "anthropic",
        "openai",
        "xai",
        "oauth",
        "tokscale",
        "agy",
        "claude",
        "codex",
        "grok",
        "copilot",
        "limit",
        "remaining",
        "usage",
        "quota",
        "credits",
        "window",
        "5h",
        "5",
        "five",
        "hour",
        "hours",
        "daily",
        "day",
        "days",
        "24h",
        "weekly",
        "week",
        "1w",
        "7d",
        "7",
        "seven",
        "monthly",
        "month",
        "30d",
        "30",
        "thirty",
        "one",
        "all",
        "models",
        "account",
        "overall",
        "global",
        "total",
        "primary",
        "secondary",
        "session",
    ]
)


def _window_merge_key(agent_id: str, window: dict[str, Any]) -> tuple[str, str]:
    label = str(window.get("label") or window.get("id") or "quota")
    if native_quota._is_auxiliary_credit_window(window):
        return "auxiliary", _slug(label)

    pool = native_quota.window_pool_key(agent_id, window)
    if agent_id == "copilot":
        text = f"{window.get('id') or ''} {label}".lower()
        for bucket in ("chat", "completions", "premium"):
            if bucket in text:
                return pool, bucket

    if pool == "default":
        generic = _GENERIC_WINDOW_TOKENS.union(_slug(agent_id).split("-"))
        for value in (label, str(window.get("id") or "")):
            qualifiers = [t for t in _slug(value).split("-") if t not in generic]
            if qualifiers:
                pool = f"model:{'-'.join(qualifiers)}"
                break

    minutes = _optional_float(window.get("window_minutes")) or 0
    if 240 <= minutes <= 360:
        return pool, "5h"
    if 1200 <= minutes <= 1800:
        return pool, "daily"
    if 8640 <= minutes <= 11520:
        return pool, "weekly"
    if 38880 <= minutes <= 46080:
        return pool, "monthly"
    text = label.lower().replace("-", " ")
    for cadence, keywords in (
        ("5h", ("5h", "five hour", "5 hour")),
        ("daily", ("daily", "24h")),
        ("weekly", ("weekly", "7d", "7 day")),
        ("monthly", ("monthly", "30d")),
    ):
        if any(keyword in text for keyword in keywords):
            return pool, cadence
    if agent_id == "claude" and pool in native_quota._CLAUDE_MODEL_POOLS:
        return pool, "weekly"
    return pool, _slug(label)


def _merge_quota_windows(
    agent_id: str,
    existing_bars: Sequence[dict[str, Any]],
    incoming_windows: Sequence[dict[str, Any]],
) -> list[dict[str, Any]]:
    merged = []
    for bar in existing_bars:
        if not isinstance(bar, dict):
            continue
        window = dict(bar)
        ratio = window.pop("ratio", None)
        remaining = native_quota.window_remaining_ratio(bar)
        if remaining is not None:
            window["remaining_ratio"] = remaining
        if ratio is not None and window.get("used_ratio") is None:
            window["used_ratio"] = ratio
        window["stale"] = native_quota.is_window_stale(window)
        merged.append(window)

    # Each original slot can absorb one reading. Siblings never replace each other.
    existing_slots: dict[tuple[str, str], list[int]] = {}
    for idx, window in enumerate(merged):
        existing_slots.setdefault(_window_merge_key(agent_id, window), []).append(idx)

    for inc in incoming_windows:
        if not isinstance(inc, dict):
            continue
        key = _window_merge_key(agent_id, inc)
        inc_stale = native_quota.is_window_stale(inc)
        inc = {**inc, "stale": inc_stale}
        slots = existing_slots.get(key)
        if slots:
            idx = slots.pop(0)
            if inc_stale and not merged[idx].get("stale"):
                continue
            merged[idx] = inc
        else:
            # Keep unmatched stale pools visible. Freshness is ranked per pool.
            merged.append(inc)
    return merged


def _overlay_live_cli_windows(
    board: dict[str, Any], live: dict[str, list[dict[str, Any]]]
) -> None:
    if not live:
        board["draining_alerts"] = _alerts_from_agents(
            board.get("agents") if isinstance(board.get("agents"), list) else []
        )
        return
    agents = board.get("agents")
    if not isinstance(agents, list):
        agents = []
        board["agents"] = agents
    by_id: dict[str, dict[str, Any]] = {}
    for row in agents:
        if isinstance(row, dict):
            by_id[str(row.get("id") or row.get("agent") or "")] = row
    for agent_id, windows in live.items():
        if not windows:
            continue
        row = by_id.get(agent_id)
        if row is None:
            row = {
                "id": agent_id,
                "agent": agent_id,
                "name": agent_id.capitalize(),
                "tokens": 0,
            }
            agents.append(row)
            by_id[agent_id] = row
        tokens = int(row.get("tokens") or 0)
        merged = _merge_quota_windows(agent_id, row.get("bars") or [], windows)
        drain = native_quota.compute_drain_metrics(
            agent_id, merged, tokens_recent_24h=tokens
        )
        bars = _bars_from_windows(merged)
        row["bars"] = bars
        row["drain"] = drain
        row["state"] = _state_for_drain(drain, bars)
        row["present"] = True
    board["draining_alerts"] = _alerts_from_agents(agents)


def fetch_quota_board(
    *,
    refresh: bool = False,
    agents: Sequence[str] | None = None,
    base_url: str | None = None,
    timeout_s: float = 4.0,
    home: Path | None = None,
    omp_db_path: Path | None = None,
    cli_runner: Callable[..., tuple[int, str, str]] | None = None,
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
    board: dict[str, Any] | None = None
    skip_http = (
        isolated_home
        and not explicit_server
        and _guardian_server_url(home=home) is None
    )
    if not skip_http:
        params: dict[str, str] = {}
        if refresh:
            params["refresh"] = "preflight"
        if agents:
            params["agents"] = ",".join(
                agent.strip().lower() for agent in agents if agent.strip()
            )
        query = f"?{urllib.parse.urlencode(params)}" if params else ""
        parsed = _split_server_url(
            f"{_server_base_url(base_url, home=home)}/api/usage/quota{query}"
        )
        if parsed is not None and parsed.hostname:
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
                conn.request(
                    "GET", path_with_query, headers={"Accept": "application/json"}
                )
                resp = conn.getresponse()
                if resp.status == 200:
                    payload = json.loads(resp.read().decode("utf-8"))
                    if isinstance(payload, dict) and isinstance(
                        payload.get("agents"), list
                    ):
                        board = payload
            except (OSError, ValueError, http.client.HTTPException):
                board = None
            finally:
                conn.close()
    if board is None:
        board = _local_board(agents=agents, home=home, omp_db_path=omp_db_path)
    if refresh and not _truthy_env("VIBECRAFTED_LIVE_CLI_QUOTA_DISABLE"):
        live = collect_live_cli_quota_windows(
            agents=agents,
            timeout_s=max(timeout_s, 8.0),
            cli_runner=cli_runner,
        )
        _overlay_live_cli_windows(board, live)
    return board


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


def _tightest_bar(
    bars: list[dict[str, Any]], *, agent: str = ""
) -> dict[str, Any] | None:
    return native_quota.select_governing_window(agent, bars)


def _ensure_drain(agent_row: dict[str, Any]) -> dict[str, Any]:
    agent_id = str(agent_row.get("id") or agent_row.get("agent") or "unknown")
    existing = agent_row.get("drain")
    bars = agent_row.get("bars") if isinstance(agent_row.get("bars"), list) else []
    if (
        not any(isinstance(bar, dict) for bar in bars)
        and isinstance(existing, dict)
        and "state" in existing
        and "routing_score" in existing
    ):
        return existing
    # Native selection normalizes dashboard ratios and expiry at read time.
    # Pass complete bars so the governing window retains its burn rate and ETA.
    return native_quota.compute_drain_metrics(
        agent_id, bars, tokens_recent_24h=int(agent_row.get("tokens") or 0)
    )


def _pool_fields(agent_id: str, bars: list[dict[str, Any]]) -> dict[str, Any]:
    pools = native_quota.summarize_agent_pools(agent_id, bars)
    tightest = min(
        pools, key=lambda p: (p["stale"], p["remaining_ratio"]), default=None
    )
    return {"pools": pools, "tightest_pool": tightest}


def _alerts_from_agents(agents: list[dict[str, Any]]) -> list[dict[str, Any]]:
    severity = {"exhausted": "blocked", "critical": "critical", "draining": "warning"}
    pool_actions = {
        "exhausted": "avoid_pool",
        "critical": "reroute_pool",
        "draining": "throttle_pool",
    }
    alerts: list[dict[str, Any]] = []
    for row in agents:
        if not isinstance(row, dict):
            continue
        drain = _ensure_drain(row)
        state = str(drain.get("state") or "idle")
        bars = row.get("bars") if isinstance(row.get("bars"), list) else []
        agent_id = str(row.get("id") or row.get("agent") or "")
        if state in severity:
            governing = _tightest_bar(bars, agent=agent_id) or {}
            alerts.append(
                {
                    "agent": agent_id,
                    "scope": "agent",
                    "pool": None,
                    "severity": severity[state],
                    "drain_state": state,
                    "remaining_ratio": governing.get("remaining_ratio"),
                    "burn_rate_pct_per_hour": drain.get("burn_rate_pct_per_hour"),
                    "eta_exhaustion_seconds": drain.get("eta_exhaustion_seconds"),
                    "resets_at": governing.get("resets_at"),
                    "recommended_action": drain.get("recommended_action", "throttle"),
                    "reason": drain.get("reason", ""),
                }
            )
        if state == "exhausted":
            continue
        for pool in native_quota.summarize_agent_pools(agent_id, bars):
            pool_state = pool["drain_state"]
            if pool_state not in severity:
                continue
            if pool["pool"] == "default" and state in severity:
                continue
            alerts.append(
                {
                    "agent": agent_id,
                    "scope": "pool",
                    "pool": pool["pool"],
                    "severity": severity[pool_state],
                    "drain_state": pool_state,
                    "remaining_ratio": pool["remaining_ratio"],
                    "burn_rate_pct_per_hour": None,
                    "eta_exhaustion_seconds": None,
                    "resets_at": pool["resets_at"],
                    "recommended_action": pool_actions[pool_state],
                    "reason": (
                        f"Pool '{pool['pool']}' {pool['used_percent']:.1f}% used "
                        f"({pool_state}); sibling pools remain available"
                    ),
                }
            )
    alerts.sort(
        key=lambda a: (
            _SEVERITY_RANK[a["severity"]],
            a["agent"],
            a["pool"] or "",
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
    agents = snapshot.get("agents") if isinstance(snapshot.get("agents"), list) else []
    if not agents and isinstance(snapshot.get("draining_alerts"), list):
        return list(snapshot["draining_alerts"])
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
    snapshot = (
        board
        if board is not None
        else fetch_quota_board(refresh=refresh, agents=candidates)
    )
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
        bars = row.get("bars") if isinstance(row.get("bars"), list) else []
        state = (
            _state_for_drain(drain, bars)
            if bars
            else str(row.get("state") or "unknown")
        )
        routable = bool(drain.get("routable", True)) and state != "exhausted"
        base_score = int(drain.get("routing_score", 70))
        adjusted = (
            0
            if not routable
            else max(1, min(100, base_score + bonuses.get(agent_id, 0)))
        )
        tightest = _tightest_bar(bars, agent=agent_id)
        ranked.append(
            {
                "agent": agent_id,
                "state": state,
                **_pool_fields(agent_id, bars),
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
        agent_id = str(row.get("id") or row.get("agent") or "")
        tightest = _tightest_bar(bars, agent=agent_id)
        rows.append(
            {
                "agent": agent_id,
                "state": _state_for_drain(drain, bars)
                if bars
                else str(row.get("state") or "unknown"),
                **_pool_fields(agent_id, bars),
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
