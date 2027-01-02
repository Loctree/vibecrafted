"""Allowlisted native rate-limit observations, separate from token accounting.

The existing fleet engine owns persistence and scheduling. This adapter reads
bounded local Codex rollout tails and reuses that engine's per-file scan cache.
Explicit quota refreshes can also request JSON from provider CLIs. Local
scans never launch them or estimate capacity from token consumption.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shutil
import sqlite3
import subprocess
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

PARSER_VERSION = 1
MAX_FILES = 8
MAX_LIMITS = 16
MAX_RECORD_BYTES = 16 * 1024
MAX_TAIL_BYTES = 512 * 1024
STALE_SECONDS = 300
LIVE_CLI_QUOTA_STALE_SECONDS = 1800
TOKSCALE_USAGE_SOURCE = "tokscale.cli.usage"
AGY_USAGE_SOURCE = "agy.cli.usage"
LIVE_CLI_SOURCES = (TOKSCALE_USAGE_SOURCE, AGY_USAGE_SOURCE)
OMP_HISTORY_STALE_SECONDS = 24 * 3600
SOURCE = "codex.native.token_count.rate_limits"
OMP_HISTORY_SOURCE = "omp.agent_db.usage_history"

OMP_PROVIDER_MAP: dict[str, tuple[str, str]] = {
    "codex": ("openai-codex", "openai"),
    "claude": ("anthropic", "anthropic"),
    "cursor": ("cursor", "anysphere"),
    "copilot": ("github-copilot", "github"),
    "agy": ("google-antigravity", "google"),
    "grok": ("xai-oauth", "xai"),
    "kimi": ("kimi-code", "moonshot"),
}


def _timestamp(value: object) -> float | None:
    if not isinstance(value, str):
        return None
    try:
        stamp = datetime.fromisoformat(value)
        return stamp.timestamp() if stamp.tzinfo is not None else None
    except (ValueError, OverflowError):
        return None


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        return float(value) if math.isfinite(value) else None
    except OverflowError:
        return None


def _text(value: object) -> str | None:
    if not isinstance(value, str) or not 0 < len(value) <= 128:
        return None
    return value if all(char.isprintable() for char in value) else None


def _scope_key(scope: dict) -> tuple:
    return tuple(
        _text(scope.get(key))
        for key in ("pool", "account", "model", "limit_id", "plan_type")
    )


def _event(line: bytes, now: float) -> dict | None:
    if (
        len(line) > MAX_RECORD_BYTES
        or b'"rate_limits"' not in line
        or b'"token_count"' not in line
    ):
        return None
    try:
        event = json.loads(line)
    except (ValueError, UnicodeError):
        return None
    if not isinstance(event, dict):
        return None
    payload = event.get("payload")
    if not isinstance(payload, dict) or (
        event.get("type") != "token_count" and payload.get("type") != "token_count"
    ):
        return None
    limits = payload.get("rate_limits")
    observed_at = event.get("timestamp")
    observed_ts = _timestamp(observed_at)
    if (
        not isinstance(limits, dict)
        or observed_ts is None
        or observed_ts > now + STALE_SECONDS
    ):
        return None
    scope = {"pool": "openai"}
    for key in ("limit_id", "plan_type"):
        value = _text(limits.get(key))
        if limits.get(key) is not None and value is None:
            return None
        if value is not None:
            scope[key] = value
    for native_key, key in (("account_id", "account"), ("model", "model")):
        value = _text(limits.get(native_key))
        if limits.get(native_key) is not None and value is None:
            return None
        if value is not None:
            scope[key] = value
    # No account/model is inferred from a conversation's model or token totals.
    windows = []
    for key in ("primary", "secondary"):
        native = limits.get(key)
        if not isinstance(native, dict):
            continue
        used = _number(native.get("used_percent"))
        duration = _number(native.get("window_minutes"))
        reset = _number(native.get("resets_at"))
        if (
            used is None
            or not 0 <= used <= 100
            or duration is None
            or duration <= 0
            or not duration.is_integer()
            or reset is None
            or reset <= 0
            or not reset.is_integer()
        ):
            continue
        windows.append(
            {
                "id": key,
                "used_ratio": used / 100,
                "remaining_ratio": (100 - used) / 100,
                "window_minutes": int(duration),
                "resets_at": int(reset),
                "observed_at": observed_at,
                "source": SOURCE,
                "scope": dict(scope),
            }
        )
    return {"observed_at": observed_at, "scope": scope, "windows": windows}


def _read_limits(path: Path, now: float) -> list[dict]:
    with path.open("rb") as stream:
        size = path.stat().st_size
        start = max(0, size - MAX_TAIL_BYTES)
        stream.seek(start)
        raw = stream.read(MAX_TAIL_BYTES)
    lines = raw.splitlines(keepends=True)
    if start and lines:
        start += len(lines[0])
        lines = lines[1:]  # The first line can be a cut private payload.
    latest = {}
    for line in lines:
        offset = start
        start += len(line)
        if not line.endswith(b"\n"):
            continue  # A partially written EOF is not a native observation yet.
        observation = _event(line, now)
        if observation is None:
            continue
        observation["source_event"] = {
            "offset": offset,
            "length": len(line),
            "sha256": hashlib.sha256(line).hexdigest(),
        }
        key = _scope_key(observation["scope"])
        previous = latest.get(key)
        if previous is None or _timestamp(observation["observed_at"]) >= _timestamp(
            previous["observed_at"]
        ):
            latest[key] = observation
    return list(latest.values())


def _retained_limits(path: Path, cached: dict, stat) -> list[dict]:
    old = cached.get("signature")
    limits = cached.get("limits")
    if not isinstance(old, dict) or not isinstance(limits, list):
        return []
    if (
        old.get("device") != stat.st_dev
        or old.get("inode") != stat.st_ino
        or not isinstance(old.get("size"), int)
        or old["size"] > stat.st_size
    ):
        return []
    verified = []
    try:
        with path.open("rb") as stream:
            for observation in limits[:MAX_LIMITS]:
                proof = (
                    observation.get("source_event")
                    if isinstance(observation, dict)
                    else None
                )
                if not isinstance(proof, dict):
                    continue
                offset, length = proof.get("offset"), proof.get("length")
                if (
                    isinstance(offset, bool)
                    or not isinstance(offset, int)
                    or offset < 0
                    or isinstance(length, bool)
                    or not isinstance(length, int)
                    or not 0 < length <= MAX_RECORD_BYTES
                ):
                    continue
                stream.seek(offset)
                if hashlib.sha256(stream.read(length)).hexdigest() == proof.get(
                    "sha256"
                ):
                    verified.append(observation)
    except OSError:
        pass
    return verified


def _project_window(raw: object, now: float) -> dict | None:
    if (
        not isinstance(raw, dict)
        or not isinstance(raw.get("scope"), dict)
        or raw.get("source") != SOURCE
    ):
        return None
    ratio, duration, reset = (
        _number(raw.get(key)) for key in ("used_ratio", "window_minutes", "resets_at")
    )
    stamp = _timestamp(raw.get("observed_at"))
    scope = {
        key: value
        for key in ("pool", "account", "model", "limit_id", "plan_type")
        if (value := _text(raw["scope"].get(key))) is not None
    }
    if (
        raw.get("id") not in {"primary", "secondary"}
        or scope.get("pool") != "openai"
        or ratio is None
        or not 0 <= ratio <= 1
        or duration is None
        or duration <= 0
        or not duration.is_integer()
        or reset is None
        or reset <= 0
        or not reset.is_integer()
        or stamp is None
        or stamp > now + STALE_SECONDS
    ):
        return None
    return {
        "id": raw["id"],
        "used_ratio": ratio,
        "remaining_ratio": 1 - ratio,
        "window_minutes": int(duration),
        "resets_at": int(reset),
        "observed_at": raw["observed_at"],
        "source": SOURCE,
        "scope": scope,
        "age_s": max(0, int(now - stamp)),
        "stale": now - stamp > STALE_SECONDS or reset <= now,
    }


def collect_codex(
    paths: list[Path], file_cache: dict, *, now: float | None = None
) -> dict:
    """Normalize at most eight tails; unchanged signatures do not reopen files."""
    now = datetime.now(UTC).timestamp() if now is None else now
    candidates = []
    for path in paths:
        try:
            stat = path.stat()
        except OSError:
            continue
        candidates.append((stat.st_mtime_ns, path, stat))
    latest = {}
    for _mtime, path, stat in sorted(
        candidates, key=lambda item: item[0], reverse=True
    )[:MAX_FILES]:
        key = str(path)
        entry = file_cache.setdefault(key, {})
        if not isinstance(entry, dict):
            entry = file_cache[key] = {}
        signature = {
            "parser": PARSER_VERSION,
            "size": stat.st_size,
            "mtime_ns": stat.st_mtime_ns,
            "device": stat.st_dev,
            "inode": stat.st_ino,
        }
        cached = entry.get("native_quota")
        if (
            isinstance(cached, dict)
            and cached.get("signature") == signature
            and isinstance(cached.get("limits"), list)
        ):
            limits = cached["limits"]
        else:
            try:
                limits = _read_limits(path, now)
            except OSError:
                limits = []
            # Appended non-quota output can move the last observation outside
            # the bounded tail. Retain the known observation at its original
            # timestamp, never after truncate/replacement or a new native event.
            if not limits and isinstance(cached, dict):
                limits = _retained_limits(path, cached, stat)
            entry["native_quota"] = {"signature": signature, "limits": limits}
        for observation in limits:
            if not isinstance(observation, dict) or not isinstance(
                observation.get("scope"), dict
            ):
                continue
            stamp = _timestamp(observation.get("observed_at"))
            if stamp is None or stamp > now + STALE_SECONDS:
                continue
            scope = observation["scope"]
            if scope.get("pool") != "openai":
                continue
            group = _scope_key(scope)
            previous = latest.get(group)
            if previous is None or stamp > _timestamp(previous["observed_at"]):
                latest[group] = observation
    windows = []
    ordered = sorted(
        latest.values(), key=lambda item: _timestamp(item["observed_at"]), reverse=True
    )
    # Explicit native account changes select the newest observed local account;
    # no old account's window is relabelled as the new account's capacity.
    current_account = ordered[0]["scope"].get("account") if ordered else None
    for observation in ordered[:MAX_LIMITS]:
        if observation["scope"].get("account") != current_account:
            continue
        raw_windows = observation.get("windows")
        if not isinstance(raw_windows, list):
            continue
        for raw in raw_windows[:2]:
            window = _project_window(raw, now)
            if window is not None and _scope_key(window["scope"]) == _scope_key(
                observation["scope"]
            ):
                windows.append(window)
    if not windows:
        return {
            "status": "unavailable",
            "reason": "No native rate-limit window found in bounded local Codex observations",
            "windows": [],
            "source": SOURCE,
            "provenance": "native_local_rate_limits",
            "scope": {"pool": "openai"},
        }
    scope = (
        dict(windows[0]["scope"])
        if all(window["scope"] == windows[0]["scope"] for window in windows)
        else {"pool": "openai"}
    )
    if current_account is not None:
        scope["account"] = current_account
    return {
        "status": "stale" if all(window["stale"] for window in windows) else "observed",
        "windows": windows,
        "observed_at": max(
            windows, key=lambda window: _timestamp(window["observed_at"])
        )["observed_at"],
        "source": SOURCE,
        "provenance": "native_local_rate_limits",
        "scope": scope,
    }


def _omp_db_path(db_path: Path | None = None) -> Path | None:
    if db_path is not None:
        return db_path
    if "VIBECRAFTED_OMP_AGENT_DB" in os.environ:
        raw = os.environ["VIBECRAFTED_OMP_AGENT_DB"].strip()
        if not raw or raw.lower() == "none":
            return None
        return Path(raw).expanduser()
    override = os.environ.get("OMP_AGENT_DB", "").strip()
    if override:
        if override.lower() == "none":
            return None
        return Path(override).expanduser()
    return Path.home() / ".omp" / "agent" / "agent.db"


def _window_minutes_from_label(window_label: str | None, label: str | None) -> int:
    text = f"{window_label or ''} {label or ''}".lower()
    if "5 hour" in text or "5h" in text:
        return 300
    if "7 day" in text or "weekly" in text:
        return 10080
    if "month" in text or "30 day" in text:
        return 43200
    if "24 hour" in text or "daily" in text or "1 day" in text:
        return 1440
    return 0


def _iso_from_epoch(seconds: float) -> str:
    return datetime.fromtimestamp(seconds, tz=UTC).isoformat(timespec="seconds")


def _compute_window_burn_rate(
    conn: sqlite3.Connection,
    provider: str,
    account_key: str,
    limit_id: str,
    latest_ts_ms: int,
    latest_used: float,
    resets_at_s: int | None,
    window_minutes: int,
) -> float | None:
    """Estimate %/hour burn rate from recent usage_history deltas or elapsed window pace."""
    cutoff_ms = latest_ts_ms - 24 * 3600 * 1000
    try:
        rows = conn.execute(
            """
            SELECT recorded_at, used_fraction
            FROM usage_history
            WHERE provider = ? AND account_key = ? AND limit_id = ?
              AND used_fraction IS NOT NULL AND recorded_at >= ? AND recorded_at < ?
            ORDER BY recorded_at ASC
            LIMIT 64
            """,
            (provider, account_key, limit_id, cutoff_ms, latest_ts_ms),
        ).fetchall()
    except sqlite3.Error:
        rows = []

    for rec_ms, prev_used in rows:
        if prev_used is None:
            continue
        dt_hours = (latest_ts_ms - int(rec_ms)) / 3_600_000.0
        delta_used = latest_used - float(prev_used)
        if dt_hours >= 0.05 and delta_used > 0.0005:
            return round((delta_used * 100.0) / dt_hours, 3)

    # Fallback: average pace across elapsed fraction of the active window
    if resets_at_s and window_minutes > 0 and latest_used >= 0.02:
        window_seconds = window_minutes * 60
        window_start_s = resets_at_s - window_seconds
        elapsed_hours = ((latest_ts_ms / 1000.0) - window_start_s) / 3600.0
        if elapsed_hours >= 0.25:
            return round((latest_used * 100.0) / elapsed_hours, 3)
    return None


def collect_omp_usage_history(
    agent: str,
    *,
    db_path: Path | None = None,
    now: float | None = None,
) -> dict:
    """Read-only native quota window projection from local ~/.omp/agent/agent.db usage_history."""
    mapping = OMP_PROVIDER_MAP.get(agent)
    if mapping is None:
        return {
            "status": "unavailable",
            "reason": f"No OMP usage_history provider mapping for {agent}",
            "windows": [],
            "source": OMP_HISTORY_SOURCE,
            "provenance": "omp_local_usage_history",
            "scope": {"pool": agent},
        }
    provider, pool = mapping
    path = _omp_db_path(db_path)
    if path is None or not path.is_file():
        return {
            "status": "unavailable",
            "reason": "Local OMP usage_history database not present",
            "windows": [],
            "source": OMP_HISTORY_SOURCE,
            "provenance": "omp_local_usage_history",
            "scope": {"pool": pool},
        }

    now_s = datetime.now(UTC).timestamp() if now is None else now
    try:
        conn = sqlite3.connect(
            f"file:{path}?mode=ro", uri=True, timeout=1.5, check_same_thread=False
        )
    except sqlite3.Error:
        return {
            "status": "unavailable",
            "reason": "Could not open local OMP usage_history database",
            "windows": [],
            "source": OMP_HISTORY_SOURCE,
            "provenance": "omp_local_usage_history",
            "scope": {"pool": pool},
        }

    try:
        rows = conn.execute(
            """
            SELECT u.recorded_at, u.account_key, u.email, u.account_id,
                   u.limit_id, u.label, u.window_label, u.used_fraction,
                   u.status, u.resets_at
            FROM usage_history u
            INNER JOIN (
                SELECT account_key, limit_id, MAX(recorded_at) AS max_rec
                FROM usage_history
                WHERE provider = ?
                GROUP BY account_key, limit_id
            ) latest
              ON u.provider = ?
             AND u.account_key = latest.account_key
             AND u.limit_id = latest.limit_id
             AND u.recorded_at = latest.max_rec
            ORDER BY u.recorded_at DESC
            LIMIT 24
            """,
            (provider, provider),
        ).fetchall()

        if not rows:
            return {
                "status": "unavailable",
                "reason": f"No usage_history rows found for {provider}",
                "windows": [],
                "source": OMP_HISTORY_SOURCE,
                "provenance": "omp_local_usage_history",
                "scope": {"pool": pool},
            }

        # Deduplicate by (label, window_label) preferring the newest non-expired row.
        seen_keys: set[tuple[str, str]] = set()
        windows: list[dict] = []
        primary_account: str | None = None

        for (
            recorded_ms,
            account_key,
            email,
            account_id,
            limit_id,
            label,
            window_label,
            used_fraction,
            row_status,
            resets_ms,
        ) in rows:
            rec_s = float(recorded_ms) / 1000.0
            resets_s = int(resets_ms // 1000) if resets_ms else None
            used = _number(used_fraction)
            if used is None:
                # Some rows (e.g. GitHub Copilot monthly status=ok) omit used_fraction.
                if str(row_status or "").lower() == "ok":
                    used = 0.0
                elif str(row_status or "").lower() == "exhausted":
                    used = 1.0
                else:
                    continue
            used_clamped = max(0.0, min(1.0, used))
            dedup = (str(label or limit_id), str(window_label or ""))
            if dedup in seen_keys:
                continue
            seen_keys.add(dedup)

            acct = _text(email) or _text(account_id)
            if primary_account is None and acct:
                primary_account = acct
            w_minutes = _window_minutes_from_label(window_label, label)
            expired = resets_s is not None and resets_s <= now_s
            age_s = max(0, int(now_s - rec_s))
            stale = expired or age_s > OMP_HISTORY_STALE_SECONDS
            burn_pct_h = _compute_window_burn_rate(
                conn,
                provider,
                str(account_key or ""),
                str(limit_id or ""),
                int(recorded_ms),
                used_clamped,
                resets_s,
                w_minutes,
            )
            remaining = max(0.0, 1.0 - used_clamped)
            eta_s: int | None = None
            if burn_pct_h and burn_pct_h > 0 and remaining > 0:
                eta_s = int((remaining * 100.0 / burn_pct_h) * 3600.0)

            w_scope: dict[str, str] = {"pool": pool}
            if acct:
                w_scope["account"] = acct
            if _text(limit_id):
                w_scope["limit_id"] = str(limit_id)

            win_label = (
                f"{label} ({window_label})"
                if label and window_label and window_label.lower() not in label.lower()
                else str(label or window_label or limit_id)
            )
            windows.append(
                {
                    "id": str(limit_id or win_label),
                    "label": win_label,
                    "used_ratio": round(used_clamped, 4),
                    "remaining_ratio": round(remaining, 4),
                    "window_minutes": w_minutes,
                    "resets_at": resets_s,
                    "observed_at": _iso_from_epoch(rec_s),
                    "source": OMP_HISTORY_SOURCE,
                    "scope": w_scope,
                    "age_s": age_s,
                    "stale": stale,
                    "burn_rate_pct_per_hour": burn_pct_h,
                    "eta_exhaustion_seconds": eta_s,
                }
            )
    except sqlite3.Error:
        return {
            "status": "unavailable",
            "reason": "Failed reading local OMP usage_history",
            "windows": [],
            "source": OMP_HISTORY_SOURCE,
            "provenance": "omp_local_usage_history",
            "scope": {"pool": pool},
        }
    finally:
        conn.close()

    if not windows:
        return {
            "status": "unavailable",
            "reason": f"No usable quota windows in usage_history for {provider}",
            "windows": [],
            "source": OMP_HISTORY_SOURCE,
            "provenance": "omp_local_usage_history",
            "scope": {"pool": pool},
        }

    # Prefer non-stale windows if any exist alongside old expired historical ones.
    fresh_windows = [w for w in windows if not w["stale"]]
    selected = fresh_windows if fresh_windows else windows[:4]
    scope: dict[str, str] = {"pool": pool}
    if primary_account:
        scope["account"] = primary_account
    newest_observed = max(
        selected, key=lambda item: _timestamp(item["observed_at"]) or 0.0
    )["observed_at"]
    return {
        "status": "stale" if all(w["stale"] for w in selected) else "observed",
        "windows": selected[:6],
        "observed_at": newest_observed,
        "source": OMP_HISTORY_SOURCE,
        "provenance": "omp_local_usage_history",
        "scope": scope,
    }


def _finite_number(value: object) -> float | None:
    if isinstance(value, str):
        try:
            value = float(value.strip())
        except (ValueError, OverflowError):
            return None
    return _number(value)


def _is_auxiliary_credit_window(window: dict) -> bool:
    """Return True for auxiliary prepaid / extra-usage buckets that must not mask primary timed subscriptions."""
    text = f"{window.get('id') or ''} {window.get('label') or ''}".lower()
    text = text.replace("-", " ").replace("_", " ")
    if any(tok in text for tok in ("prepaid", "extra usage", ":extra", "extra credit")):
        return True
    minutes = _finite_number(window.get("window_minutes"))
    return (minutes is None or minutes <= 0) and window.get("resets_at") is None


_CLAUDE_MODEL_POOLS: tuple[str, ...] = ("fable", "opus", "sonnet", "haiku", "extra")


def window_pool_key(agent: str, window: dict) -> str:
    aid = (agent or "").strip().lower()
    text = f"{window.get('id') or ''} {window.get('label') or ''}".lower()
    if aid == "claude":
        for pool in _CLAUDE_MODEL_POOLS:
            if pool in text:
                return pool
        return "default"
    if aid == "agy":
        if "gemini" in text:
            return "gemini"
        if any(token in text for token in ("3p", "claude", "gpt", "anthropic")):
            return "claude_gpt"
    if aid == "copilot" and "premium" in text:
        return "premium"
    return "default"


def window_remaining_ratio(window: dict) -> float | None:
    """Normalize native remaining/used ratios and dashboard usage bars."""
    remaining = _finite_number(window.get("remaining_ratio"))
    if remaining is None:
        used = _finite_number(window.get("used_ratio"))
        if used is None:
            used = _finite_number(window.get("ratio"))
        if used is None:
            return None
        # Avoid rounding 99% usage just above the 1% exhaustion threshold.
        remaining = round(1.0 - used, 15)
    return max(0.0, min(1.0, remaining))


def _window_epoch(value: object) -> float | None:
    if isinstance(value, str):
        try:
            stamp = datetime.fromisoformat(value.strip())
            if stamp.tzinfo is None:
                stamp = stamp.replace(tzinfo=UTC)
            return stamp.timestamp()
        except (ValueError, OverflowError, OSError):
            return None
    epoch = _number(value)
    if epoch is not None and abs(epoch) >= 1e11:
        return epoch / 1000.0
    return epoch


def _cli_reset(value: object) -> int | None:
    stamp = _window_epoch(value) if isinstance(value, str) else None
    return int(stamp) if stamp is not None else None


def _cli_observation(
    source: str, observed_at: str, scope: dict, windows: list[dict]
) -> dict:
    for window in windows:
        window.update(source=source, observed_at=observed_at, scope=dict(scope))
    return {
        "source": source,
        "provenance": source,
        "observed_at": observed_at,
        "scope": scope,
        "windows": windows,
    }


def _cli_rows(value: object) -> list[dict]:
    if not isinstance(value, list):
        return []
    return [row for row in value if isinstance(row, dict)]


def _cli_text(value: object) -> str:
    return (_text(value) or "").strip()


def _cli_ratio(value: float) -> float:
    return min(1.0, max(0.0, value))


def parse_tokscale_usage_payload(
    payload: object, *, now: float | None = None
) -> dict[str, dict]:
    pools = {
        "claude": "anthropic",
        "codex": "openai",
        "copilot": "github",
        "grok": "xai",
    }
    now_s = datetime.now(UTC).timestamp() if now is None else now
    observations = {}
    priority_seen: dict[str, int] = {}
    for entry in _cli_rows(payload):
        agent = _cli_text(entry.get("provider")).lower()
        if agent not in pools:
            continue
        account = entry.get("account")
        explicit_active = (
            (isinstance(account, dict) and account.get("is_active") is True)
            or entry.get("is_active") is True
            or entry.get("active") is True
        )
        explicit_inactive = (
            (isinstance(account, dict) and account.get("is_active") is False)
            or entry.get("is_active") is False
            or entry.get("active") is False
        )
        priority = 2 if explicit_active else 0 if explicit_inactive else 1
        if priority < priority_seen.get(agent, -1):
            continue
        freshness = entry.get("freshness")
        explicit_stale = isinstance(freshness, dict) and freshness.get("stale") is True
        fetched = (
            _number(freshness.get("fetched_at"))
            if isinstance(freshness, dict)
            else None
        )
        stamp = fetched if fetched is not None and fetched <= now_s + 60 else now_s
        try:
            observed_at = datetime.fromtimestamp(stamp, UTC).isoformat()
        except (OverflowError, OSError, ValueError):
            observed_at = datetime.fromtimestamp(now_s, UTC).isoformat()
        scope = {"pool": pools[agent]}
        identity = _cli_text(entry.get("email"))
        if not identity and isinstance(account, dict):
            identity = _cli_text(account.get("id"))
        if identity:
            scope["account"] = identity
        if plan := _cli_text(entry.get("plan")):
            scope["plan_type"] = plan

        windows = []
        for metric in _cli_rows(entry.get("metrics")):
            used = _number(metric.get("used_percent"))
            remaining = _number(metric.get("remaining_percent"))
            if used is None:
                if remaining is None:
                    continue
                used = 100 - remaining
            if remaining is None:
                remaining = 100 - used
            label = _cli_text(metric.get("label")) or "quota"
            key = label.lower()
            minutes = _window_minutes_from_label(None, key)
            if not minutes:
                for hint, duration in (
                    ("five hour", 300),
                    ("week", 10080),
                    ("day", 1440),
                ):
                    if hint in key:
                        minutes = duration
                        break
            windows.append(
                {
                    "id": re.sub(r"[^a-z0-9]+", "-", key).strip("-") or "quota",
                    "label": label,
                    "used_ratio": _cli_ratio(used / 100),
                    "remaining_ratio": _cli_ratio(remaining / 100),
                    "window_minutes": minutes or None,
                    "resets_at": _cli_reset(metric.get("resets_at")),
                }
            )
        if windows:
            observation = _cli_observation(
                TOKSCALE_USAGE_SOURCE, observed_at, scope, windows
            )
            if explicit_stale:
                observation["status"] = "stale"
                for window in windows:
                    window["stale"] = True
            priority_seen[agent] = priority
            observations[agent] = observation
    return observations


def parse_agy_usage_payload(
    payload: object, *, now: float | None = None
) -> dict | None:
    command = payload.get("command") if isinstance(payload, dict) else None
    data = command.get("data") if isinstance(command, dict) else None
    if not isinstance(data, dict):
        return None
    windows = []
    for group in _cli_rows(data.get("groups")):
        prefix = _cli_text(group.get("name"))
        name = prefix.lower()
        if "gemini" in name:
            prefix = "Gemini"
        elif "claude" in name or "gpt" in name:
            prefix = "Claude/GPT"
        for bucket in _cli_rows(group.get("buckets")):
            bucket_id = _cli_text(bucket.get("id"))
            remaining = _number(bucket.get("remaining_fraction"))
            if not bucket_id or remaining is None:
                continue
            window = _cli_text(bucket.get("window")).lower()
            suffix = {"5h": "5h", "weekly": "Weekly"}.get(window)
            suffix = suffix or _cli_text(bucket.get("name")) or bucket_id
            windows.append(
                {
                    "id": bucket_id,
                    "label": f"{prefix} {suffix}".strip(),
                    "used_ratio": _cli_ratio(1 - remaining),
                    "remaining_ratio": _cli_ratio(remaining),
                    "window_minutes": {"5h": 300, "weekly": 10080}.get(window),
                    "resets_at": _cli_reset(bucket.get("reset_time")),
                }
            )
    if not windows:
        return None
    observed = datetime.now(UTC) if now is None else datetime.fromtimestamp(now, UTC)
    return _cli_observation(
        AGY_USAGE_SOURCE, observed.isoformat(), {"pool": "google"}, windows
    )


def _usage_json(name: str, timeout: float) -> object:
    try:
        exe = os.environ.get(f"VIBECRAFTED_{name.upper()}_BIN") or shutil.which(name)
        if not exe:
            search = os.pathsep.join(
                (str(Path.home() / ".local/bin"), "/opt/homebrew/bin")
            )
            exe = shutil.which(name, path=search)
        if not exe:
            return None
        result = subprocess.run(
            [exe, "usage", "--json"],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        return json.loads(result.stdout) if result.returncode == 0 else None
    except (
        OSError,
        ValueError,
        OverflowError,
        RuntimeError,
        subprocess.SubprocessError,
    ):
        return None


def collect_tokscale_usage_cli(
    *, now: float | None = None, timeout: float = 15.0
) -> dict[str, dict]:
    return parse_tokscale_usage_payload(_usage_json("tokscale", timeout), now=now)


def collect_agy_usage_cli(
    *, now: float | None = None, timeout: float = 15.0
) -> dict | None:
    return parse_agy_usage_payload(_usage_json("agy", timeout), now=now)


def is_window_stale(window: dict, *, now: float | None = None) -> bool:
    if window.get("stale"):
        return True
    reset = _window_epoch(window.get("resets_at"))
    now_s = datetime.now(UTC).timestamp() if now is None else now
    if reset is not None and reset <= now_s:
        return True
    source = window.get("source")
    max_age = STALE_SECONDS
    if source in LIVE_CLI_SOURCES:
        max_age = LIVE_CLI_QUOTA_STALE_SECONDS
    elif source == OMP_HISTORY_SOURCE:
        max_age = OMP_HISTORY_STALE_SECONDS
    observed = _window_epoch(window.get("observed_at"))
    return observed is not None and now_s - observed > max_age


def _primary_windows(windows: Sequence[dict], now_s: float) -> list[dict]:
    """Normalize measured subscriptions without mutating cached observations."""
    primary = []
    for window in windows:
        if not isinstance(window, dict) or _is_auxiliary_credit_window(window):
            continue
        remaining = window_remaining_ratio(window)
        if remaining is not None:
            primary.append(
                {
                    **window,
                    "remaining_ratio": remaining,
                    "stale": is_window_stale(window, now=now_s),
                }
            )
    return primary


def _future_reset_epoch(window: dict, now_s: float) -> float:
    epoch = _window_epoch(window.get("resets_at"))
    return float(epoch) if epoch is not None and epoch > now_s else -1.0


def _window_limit_key(window: dict, now_s: float) -> tuple[bool, float, float]:
    return (
        window["stale"],
        window["remaining_ratio"],
        -_future_reset_epoch(window, now_s),
    )


def _pool_winners(agent: str, primary: list[dict], now_s: float) -> dict[str, dict]:
    pools: dict[str, list[dict]] = {}
    for window in primary:
        pools.setdefault(window_pool_key(agent, window), []).append(window)
    return {
        pool: min(members, key=lambda w: _window_limit_key(w, now_s))
        for pool, members in pools.items()
    }


def select_governing_window(
    agent: str, windows: Sequence[dict], *, now: float | None = None
) -> dict | None:
    """Choose the limiting window for the best available independent pool."""
    now_s = datetime.now(UTC).timestamp() if now is None else now
    primary = _primary_windows(windows, now_s)
    if not primary:
        return None
    aid = (agent or "").strip().lower()
    if aid not in {"claude", "agy"}:
        return min(primary, key=lambda w: _window_limit_key(w, now_s))

    winners = _pool_winners(aid, primary, now_s)
    account = winners.get("default")
    # A model pool cannot speak for an unmeasured sibling or account.
    if aid == "claude" or not {"gemini", "claude_gpt"}.issubset(winners):
        return account
    best = max(
        (winners["gemini"], winners["claude_gpt"]),
        key=lambda w: (
            not w["stale"],
            w["remaining_ratio"],
            -_future_reset_epoch(w, now_s),
        ),
    )
    if account is None:
        return best
    return min((account, best), key=lambda w: _window_limit_key(w, now_s))


def _has_unparseable_governing_window(agent: str, windows: Sequence[dict]) -> bool:
    aid = (agent or "").strip().lower()
    invalid = {
        window_pool_key(aid, window)
        for window in windows
        if isinstance(window, dict)
        and not _is_auxiliary_credit_window(window)
        and any(
            window.get(k) is not None
            for k in ("remaining_ratio", "used_ratio", "ratio")
        )
        and window_remaining_ratio(window) is None
    }
    return "default" in invalid or (
        aid == "agy" and {"gemini", "claude_gpt"}.issubset(invalid)
    )


def summarize_agent_pools(
    agent: str, windows: Sequence[dict], *, now: float | None = None
) -> list[dict]:
    """Expose the tightest fresh reading per pool, retaining stale-only pools."""
    now_s = datetime.now(UTC).timestamp() if now is None else now
    winners = _pool_winners(agent, _primary_windows(windows, now_s), now_s)

    summaries = []
    for pool, win in sorted(winners.items()):
        rem = win["remaining_ratio"]
        if win["stale"]:
            state = "stale"
        elif rem <= 0.01:
            state = "exhausted"
        elif rem <= 0.10:
            state = "critical"
        elif rem <= 0.25:
            state = "draining"
        elif rem <= 0.70:
            state = "steady"
        else:
            state = "idle"
        summaries.append(
            {
                "pool": pool,
                "window_id": win.get("id"),
                "label": win.get("label"),
                "remaining_ratio": rem,
                "used_percent": round((1.0 - rem) * 100.0, 1),
                "resets_at": win.get("resets_at"),
                "stale": win["stale"],
                "drain_state": state,
                "source": win.get("source"),
            }
        )
    return summaries


def compute_drain_metrics(
    agent: str,
    windows: list[dict],
    *,
    tokens_recent_24h: int = 0,
    now: float | None = None,
) -> dict:
    """Compute standardized drain state, burn velocity, and routing score for an agent."""
    now_s = datetime.now(UTC).timestamp() if now is None else now
    tightest = select_governing_window(agent, windows, now=now_s)
    remaining = window_remaining_ratio(tightest) if tightest is not None else None
    burn_tokens_per_hour = round(max(0, tokens_recent_24h) / 24.0, 1)

    if tightest is None or remaining is None:
        if _has_unparseable_governing_window(agent, windows):
            state, score, action = "stale", 45, "verify_or_use"
            reason = "Unparseable provider quota window (treated as stale)"
        elif tokens_recent_24h >= 100_000_000:
            state, score, action = "elevated", 62, "prefer_cheap"
            reason = f"{tokens_recent_24h:,} tokens in 24h (no provider quota window)"
        elif tokens_recent_24h > 0:
            state, score, action = "steady", 72, "use"
            reason = f"{tokens_recent_24h:,} tokens in 24h (local counter only)"
        else:
            state, score, action = "idle", 75, "use"
            reason = "No active drain detected (unmeasured provider window)"
        return {
            "state": state,
            "burn_rate_tokens_per_hour": burn_tokens_per_hour,
            "burn_rate_pct_per_hour": None,
            "eta_exhaustion_seconds": None,
            "routable": True,
            "routing_score": score,
            "recommended_action": action,
            "reason": reason,
        }

    all_stale = is_window_stale(tightest, now=now_s)
    used_pct = round((1.0 - remaining) * 100.0, 1)
    burn_pct_h = _number(tightest.get("burn_rate_pct_per_hour"))
    eta_s = tightest.get("eta_exhaustion_seconds")
    resets_at = _window_epoch(tightest.get("resets_at"))
    hours_to_reset = (
        max(0.0, (float(resets_at) - now_s) / 3600.0)
        if resets_at is not None and resets_at > now_s
        else None
    )

    # Hold stale exhaustion only while the reported reset is still in the future.
    if all_stale:
        drain_state = "stale"
        if remaining <= 0.01 and hours_to_reset is not None:
            routable = False
            score = 0
            action = "hold_until_reset"
        else:
            routable = True
            base_score = max(55, min(85, int(remaining * 85)))
            score = max(45, base_score - 10)
            action = "verify_or_use" if remaining <= 0.10 else "use"
    elif remaining <= 0.01:
        drain_state = "exhausted"
        routable = False
        score = 0
        action = "hold_until_reset"
    elif remaining <= 0.10 or (
        isinstance(eta_s, (int, float))
        and hours_to_reset is not None
        and (eta_s / 3600.0) < max(1.0, hours_to_reset * 0.25)
        and remaining <= 0.25
    ):
        drain_state = "critical"
        routable = True
        score = max(5, int(remaining * 100))
        action = "reroute"
    elif remaining <= 0.25 or (
        burn_pct_h is not None and burn_pct_h >= 5.0 and remaining <= 0.50
    ):
        drain_state = "draining"
        routable = True
        score = max(15, int(remaining * 100) + 10)
        action = "throttle"
    elif remaining <= 0.50:
        drain_state = "elevated"
        routable = True
        score = max(45, int(remaining * 100) + 15)
        action = "prefer_cheap"
    elif remaining < 0.95:
        drain_state = "steady"
        routable = True
        score = min(95, int(remaining * 100))
        action = "use"
    else:
        drain_state = "idle"
        routable = True
        score = 98
        action = "use"

    parts = [f"{used_pct:.0f}% used"]
    if hours_to_reset is not None:
        parts.append(f"resets in {hours_to_reset:.1f}h")
    if burn_pct_h is not None and burn_pct_h > 0:
        parts.append(f"burn {burn_pct_h:.2f}%/h")
    if isinstance(eta_s, (int, float)) and eta_s > 0:
        parts.append(f"ETA {eta_s / 3600.0:.1f}h")
    if all_stale:
        parts.append("stale window")

    return {
        "state": drain_state,
        "burn_rate_tokens_per_hour": burn_tokens_per_hour,
        "burn_rate_pct_per_hour": burn_pct_h,
        "eta_exhaustion_seconds": int(eta_s)
        if isinstance(eta_s, (int, float))
        else None,
        "routable": routable,
        "routing_score": max(0, min(100, score)),
        "recommended_action": action,
        "reason": " · ".join(parts),
    }


def collect_agent_quota(
    agent: str,
    paths: list[Path],
    file_cache: dict,
    *,
    db_path: Path | None = None,
    now: float | None = None,
) -> dict:
    """Unified local native quota collector across all agents."""
    if agent == "codex":
        native_obs = collect_codex(paths, file_cache, now=now)
        omp_obs = collect_omp_usage_history("codex", db_path=db_path, now=now)
        native_ts = _timestamp(native_obs.get("observed_at")) or 0.0
        omp_ts = _timestamp(omp_obs.get("observed_at")) or 0.0
        if omp_obs.get("windows") and omp_ts > native_ts:
            return omp_obs
        # Enrich Codex native windows with burn-rate from OMP history if available.
        if native_obs.get("windows") and omp_obs.get("windows"):
            omp_burn = omp_obs["windows"][0].get("burn_rate_pct_per_hour")
            if omp_burn is not None:
                for win in native_obs["windows"]:
                    if win.get("burn_rate_pct_per_hour") is None:
                        win["burn_rate_pct_per_hour"] = omp_burn
                        rem = float(win.get("remaining_ratio", 0.0))
                        if omp_burn > 0 and rem > 0:
                            win["eta_exhaustion_seconds"] = int(
                                (rem * 100.0 / omp_burn) * 3600.0
                            )
        return native_obs
    return collect_omp_usage_history(agent, db_path=db_path, now=now)
