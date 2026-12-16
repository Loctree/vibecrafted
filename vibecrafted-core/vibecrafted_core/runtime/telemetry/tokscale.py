"""Optional Tokscale CLI adapter for routing telemetry.

This module never runs on import. It never calls tokscale login, submit,
config, --full, or --workspace. It never writes native quota.json files.

Default reads are cache or a raw Tokscale JSON import. A live CLI spawn
happens only on an explicit refresh (`VIBECRAFTED_TOKSCALE_REFRESH=1` or
`refresh=True`) against the operator-selected source
(`VIBECRAFTED_TOKSCALE_HOME`, else Path.home()). Tests isolate fixtures;
production refresh may use the real home. Provider `usage --json` is not
issued automatically: it can write settings.json and is an account call.

Costs are copied only when tokscale reports a positive figure without an
unpriced/stale-pricing warning. Zero and missing costs stay
`pricing: unknown`. This module never invents rates from the vc price table.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

SCHEMA = "vibecrafted.tokscale-usage.v1"
SOURCE = "tokscale.cli"
CACHE_RELATIVE = Path("telemetry") / "tokscale" / "models.json"
DEFAULT_TIMEOUT_S = 2.0
MAX_TIMEOUT_S = 5.0
STALE_SECONDS = 24 * 3600

CLIENT_TO_AGENT: dict[str, str] = {
    "claude": "claude",
    "codex": "codex",
    "openai": "codex",
    "chatgpt": "codex",
    "grok": "grok",
    "xai": "grok",
    "cursor": "cursor",
    "copilot": "copilot",
    "kimi": "kimi",
    "junie": "junie",
    "omp": "omp",
    "antigravity": "agy",
    "antigravity-cli": "agy",
    "antigravity-extension": "agy",
    "gemini": "agy",
    "agy": "agy",
    "google": "agy",
}

FORBIDDEN_TOKENS = frozenset(
    {
        "login",
        "logout",
        "submit",
        "autosubmit",
        "config",
        "qr",
        "delete-submitted-data",
        "wrapped",
        "headless",
        "--full",
        "--workspace",
        "--test-data",
        "--write-cache",
        "--set",
        "--api-key",
    }
)

UNPRICED_MARKERS = (
    "unpriced",
    "stale pricing",
    "cost totals may be incomplete",
    "model not found",
)

Runner = Callable[..., tuple[int, str, str, bool]]


def _now_iso(now: float | None = None) -> str:
    stamp = datetime.fromtimestamp(now, UTC) if now is not None else datetime.now(UTC)
    return stamp.isoformat(timespec="seconds").replace("+00:00", "Z")


def _truthy(value: object) -> bool:
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


def _timeout_s(env: Mapping[str, str]) -> float:
    raw = str(env.get("VIBECRAFTED_TOKSCALE_TIMEOUT_S") or "").strip()
    if not raw:
        return DEFAULT_TIMEOUT_S
    try:
        value = float(raw)
    except ValueError:
        return DEFAULT_TIMEOUT_S
    if value <= 0:
        return DEFAULT_TIMEOUT_S
    return min(value, MAX_TIMEOUT_S)


def _state_home(env: Mapping[str, str], state_home: Path | str | None = None) -> Path:
    if state_home is not None:
        return Path(state_home).expanduser().resolve()
    for key in ("VIBECRAFTED_HOME", "X9RUN_HOME", "X9EVAL_HOME"):
        raw = str(env.get(key) or "").strip()
        if raw:
            return Path(raw).expanduser().resolve()
    return (Path.home() / ".vibecrafted").resolve()


def cache_path(
    env: Mapping[str, str] | None = None, state_home: Path | str | None = None
) -> Path:
    environ = env if env is not None else os.environ
    return _state_home(environ, state_home) / CACHE_RELATIVE


def _source_home(env: Mapping[str, str]) -> Path | None:
    raw = str(env.get("VIBECRAFTED_TOKSCALE_HOME") or "").strip()
    if raw:
        try:
            return Path(raw).expanduser().resolve()
        except OSError:
            return None
    try:
        return Path.home().resolve()
    except OSError:
        return None


def _is_operator_home(home: Path) -> bool:
    try:
        return home.resolve() == Path.home().resolve()
    except OSError:
        return False


def _binary(env: Mapping[str, str]) -> str | None:
    override = str(env.get("VIBECRAFTED_TOKSCALE_BIN") or "").strip()
    if override:
        candidate = Path(override).expanduser()
        if candidate.exists():
            return str(candidate)
        found = shutil.which(override, path=env.get("PATH"))
        return found or override
    return shutil.which("tokscale", path=env.get("PATH"))


def _text(value: object) -> str:
    if value is None:
        return ""
    text = value if isinstance(value, str) else str(value)
    return text.strip().replace("\x00", "")


def _int_field(value: object) -> tuple[int, bool]:
    if value is None or value == "":
        return 0, False
    if isinstance(value, bool):
        return 0, True
    if isinstance(value, int):
        return (value, False) if value >= 0 else (0, True)
    if isinstance(value, float):
        if value != value:  # noqa: PLR0124 - NaN
            return 0, True
        return (int(value), False) if value >= 0 else (0, True)
    try:
        number = int(str(value).strip())
    except (TypeError, ValueError):
        return 0, True
    return (number, False) if number >= 0 else (0, True)


def _extract_json(text: str) -> Any | None:
    blob = text.strip()
    if not blob:
        return None
    try:
        return json.loads(blob)
    except json.JSONDecodeError:
        pass
    for opener, closer in (("{", "}"), ("[", "]")):
        start = blob.find(opener)
        end = blob.rfind(closer)
        if start < 0 or end <= start:
            continue
        try:
            return json.loads(blob[start : end + 1])
        except json.JSONDecodeError:
            continue
    return None


def _unpriced(stderr: str) -> bool:
    low = stderr.lower()
    return any(marker in low for marker in UNPRICED_MARKERS)


def _pricing(cost: object, *, unpriced: bool) -> tuple[str, float | None, bool]:
    if unpriced:
        return "unknown", None, False
    if cost is None or cost == "":
        return "unknown", None, False
    if isinstance(cost, bool):
        return "unknown", None, True
    if isinstance(cost, (int, float)):
        value = float(cost)
        if value != value:  # noqa: PLR0124 - NaN
            return "unknown", None, True
        if value <= 0:
            return "unknown", None, False
        return "known", value, False
    try:
        value = float(str(cost).strip())
    except (TypeError, ValueError):
        return "unknown", None, True
    if value != value or value <= 0:  # noqa: PLR0124
        return "unknown", None, True
    return "known", value, False


def _argv_for_provenance(cmd: list[str], home: Path | None) -> list[str]:
    out: list[str] = []
    hide_next = False
    for idx, token in enumerate(cmd):
        if idx == 0:
            out.append(Path(token).name)
            continue
        if hide_next:
            out.append("<source-home>")
            hide_next = False
            continue
        if token == "--home":
            out.append(token)
            hide_next = True
            continue
        if home is not None and token == str(home):
            out.append("<source-home>")
            continue
        out.append(token)
    return out


def _empty_reading(
    *,
    status: str,
    reason: str,
    generated_at: str,
    binary: str | None = None,
    commands: list[list[str]] | None = None,
    diagnostics: list[str] | None = None,
    source: str = SOURCE,
) -> dict[str, Any]:
    return {
        "schema": SCHEMA,
        "status": status,
        "reason": reason,
        "generated_at": generated_at,
        "source": source,
        "provenance": {
            "binary": Path(binary).name if binary else None,
            "home": "<source-home>" if commands else None,
            "commands": commands or [],
            "offline_models": True,
            "usage_opt_in": False,
            "refresh": False,
        },
        "freshness": {
            "collected_at": generated_at,
            "age_seconds": 0,
            "stale": False,
        },
        "models": [],
        "totals": _zero_totals(),
        "usage": [],
        "diagnostics": list(diagnostics or []),
    }


def _zero_totals() -> dict[str, Any]:
    return {
        "input": 0,
        "output": 0,
        "cache_read": 0,
        "cache_write": 0,
        "messages": 0,
        "cost": None,
        "pricing": "unknown",
        "group_by": "",
    }


def parse_models_payload(
    payload: Any, *, unpriced: bool = False
) -> tuple[list[dict[str, Any]], dict[str, Any], list[str]]:
    diagnostics: list[str] = []
    if not isinstance(payload, dict):
        return [], _zero_totals(), ["models_payload_not_object"]
    entries = payload.get("entries")
    if not isinstance(entries, list):
        return [], _zero_totals(), ["models_entries_missing"]
    models: list[dict[str, Any]] = []
    for index, raw in enumerate(entries):
        if not isinstance(raw, dict):
            diagnostics.append(f"models_entry_skipped:{index}")
            continue
        client = _text(raw.get("client")).lower()
        model = _text(raw.get("model"))
        if not model:
            diagnostics.append(f"models_entry_missing_model:{index}")
            continue
        agent = CLIENT_TO_AGENT.get(client)
        pricing, cost, cost_bad = _pricing(raw.get("cost"), unpriced=unpriced)
        if cost_bad:
            diagnostics.append(f"malformed_optional:cost:{model}")
        input_tokens, input_bad = _int_field(raw.get("input"))
        output_tokens, output_bad = _int_field(raw.get("output"))
        cache_read, cache_read_bad = _int_field(
            raw.get("cacheRead") if "cacheRead" in raw else raw.get("cache_read")
        )
        cache_write, cache_write_bad = _int_field(
            raw.get("cacheWrite") if "cacheWrite" in raw else raw.get("cache_write")
        )
        reasoning, reasoning_bad = _int_field(raw.get("reasoning"))
        messages, messages_bad = _int_field(
            raw.get("messageCount") if "messageCount" in raw else raw.get("messages")
        )
        for flag, field in (
            (input_bad, "input"),
            (output_bad, "output"),
            (cache_read_bad, "cache_read"),
            (cache_write_bad, "cache_write"),
            (reasoning_bad, "reasoning"),
            (messages_bad, "messages"),
        ):
            if flag:
                diagnostics.append(f"malformed_optional:{field}:{model}")
        models.append(
            {
                "client": client or "unknown",
                "agent": agent,
                "provider": _text(raw.get("provider")).lower() or None,
                "model": model,
                "input": input_tokens,
                "output": output_tokens,
                "cache_read": cache_read,
                "cache_write": cache_write,
                "reasoning": reasoning,
                "messages": messages,
                "pricing": pricing,
                "cost": cost,
                "familiar_client": agent is not None,
            }
        )
        if agent is None:
            diagnostics.append(f"unfamiliar_client:{client or 'unknown'}")
    totals_pricing, totals_cost, totals_cost_bad = _pricing(
        payload.get("totalCost"), unpriced=unpriced
    )
    if totals_cost_bad:
        diagnostics.append("malformed_optional:totalCost")
    totals = {
        "input": _int_field(payload.get("totalInput"))[0],
        "output": _int_field(payload.get("totalOutput"))[0],
        "cache_read": _int_field(payload.get("totalCacheRead"))[0],
        "cache_write": _int_field(payload.get("totalCacheWrite"))[0],
        "messages": _int_field(payload.get("totalMessages"))[0],
        "cost": totals_cost,
        "pricing": totals_pricing,
        "group_by": _text(payload.get("groupBy")),
    }
    return models, totals, diagnostics


def _optional_float(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if number != number:  # noqa: PLR0124 - NaN
        return None
    return number


def parse_usage_payload(payload: Any) -> tuple[list[dict[str, Any]], list[str]]:
    diagnostics: list[str] = []
    if payload in (None, []):
        return [], []
    items: list[Any]
    if isinstance(payload, list):
        items = payload
    elif isinstance(payload, dict):
        for key in ("providers", "usage", "accounts", "entries"):
            block = payload.get(key)
            if isinstance(block, list):
                items = block
                break
        else:
            items = [payload]
    else:
        return [], ["usage_payload_not_list"]
    rows: list[dict[str, Any]] = []
    for index, raw in enumerate(items):
        if not isinstance(raw, dict):
            diagnostics.append(f"usage_entry_skipped:{index}")
            continue
        provider = _text(
            raw.get("provider") or raw.get("id") or raw.get("name") or raw.get("client")
        )
        remaining = raw.get("remaining")
        limit = raw.get("limit")
        used = raw.get("used")
        remaining_ratio = (
            raw.get("remaining_ratio")
            if raw.get("remaining_ratio") is not None
            else raw.get("remainingPercent")
            if raw.get("remainingPercent") is not None
            else raw.get("remaining_percent")
        )
        used_ratio = (
            raw.get("used_ratio")
            if raw.get("used_ratio") is not None
            else raw.get("usedPercent")
            if raw.get("usedPercent") is not None
            else raw.get("used_percent")
        )
        try:
            if (
                remaining_ratio is None
                and remaining is not None
                and limit
                not in (
                    None,
                    0,
                    0.0,
                )
            ):
                remaining_ratio = float(remaining) / float(limit)
            elif (
                remaining_ratio is None
                and used is not None
                and limit
                not in (
                    None,
                    0,
                    0.0,
                )
            ):
                remaining_ratio = 1.0 - (float(used) / float(limit))
        except (TypeError, ValueError, ZeroDivisionError):
            remaining_ratio = None
            diagnostics.append(f"malformed_optional:usage_ratio:{index}")
        rows.append(
            {
                "provider": provider.lower() or None,
                "plan": _text(
                    raw.get("plan") or raw.get("plan_type") or raw.get("planType")
                )
                or None,
                "used": _optional_float(used),
                "remaining": _optional_float(remaining),
                "limit": _optional_float(limit),
                "used_ratio": _optional_float(used_ratio),
                "remaining_ratio": _optional_float(remaining_ratio),
                "window": _text(raw.get("window") or raw.get("period")) or None,
                "resets_at": raw.get("resets_at")
                if isinstance(raw.get("resets_at"), (int, float, str))
                else raw.get("resetsAt")
                if isinstance(raw.get("resetsAt"), (int, float, str))
                else None,
                "raw_keys": sorted(str(key) for key in raw),
            }
        )
    return rows, diagnostics


def match_slot(
    reading: Mapping[str, Any] | None, agent: str, model: str
) -> dict[str, Any] | None:
    """Return the tokscale model row for an x9run slot, or None."""
    if not isinstance(reading, Mapping):
        return None
    models = reading.get("models")
    if not isinstance(models, list):
        return None
    agent_l = agent.strip().lower()
    model_l = model.strip().lower()
    if not agent_l or not model_l:
        return None
    exact: dict[str, Any] | None = None
    prefix: list[dict[str, Any]] = []
    for raw in models:
        if not isinstance(raw, dict):
            continue
        row_agent = str(raw.get("agent") or "").strip().lower()
        row_model = str(raw.get("model") or "").strip().lower()
        if row_agent != agent_l or not row_model:
            continue
        if row_model == model_l:
            exact = raw
            break
        if model_l.startswith(row_model) or row_model.startswith(model_l):
            prefix.append(raw)
    if exact is not None:
        return exact
    if len(prefix) == 1:
        return prefix[0]
    return None


def _apply_freshness(
    reading: dict[str, Any], *, now: float | None = None
) -> dict[str, Any]:
    generated_at = _text(reading.get("generated_at")) or _now_iso(now)
    age = 0
    stale = False
    try:
        collected = datetime.fromisoformat(generated_at)
        now_dt = (
            datetime.fromtimestamp(now, UTC) if now is not None else datetime.now(UTC)
        )
        age = max(0, int(now_dt.timestamp() - collected.timestamp()))
        stale = age > STALE_SECONDS
    except (TypeError, ValueError, OSError):
        stale = False
    status = _text(reading.get("status")).lower() or "observed"
    if stale and status in {"observed", "partial"}:
        status = "stale"
    reading["status"] = status
    reading["generated_at"] = generated_at
    reading["freshness"] = {
        "collected_at": generated_at,
        "age_seconds": age,
        "stale": stale,
    }
    return reading


def coerce_payload(
    raw: Any,
    *,
    now: float | None = None,
    source: str = "snapshot:tokscale",
    unpriced: bool = False,
) -> dict[str, Any] | None:
    """Accept wrapped vc readings or raw Tokscale models/usage JSON."""
    if not isinstance(raw, dict) and not isinstance(raw, list):
        return None
    if isinstance(raw, list):
        usage, usage_diag = parse_usage_payload(raw)
        generated_at = _now_iso(now)
        reading = _empty_reading(
            status="observed" if not usage_diag else "partial",
            reason="imported_usage_json",
            generated_at=generated_at,
            diagnostics=usage_diag,
            source=source,
        )
        reading["usage"] = usage
        return _apply_freshness(reading, now=now)
    if str(raw.get("schema") or "") == SCHEMA:
        return reading_from_dict(raw, now=now, source=source)
    if isinstance(raw.get("entries"), list) or "totalInput" in raw or "groupBy" in raw:
        models, totals, diagnostics = parse_models_payload(raw, unpriced=unpriced)
        if "usage" in raw:
            usage, usage_diag = parse_usage_payload(raw.get("usage"))
            diagnostics.extend(usage_diag)
        else:
            usage = []
        generated_at = _text(raw.get("generated_at")) or _now_iso(now)
        status = "observed"
        reason = "imported_models_json"
        if unpriced:
            status = "partial"
            reason = "unpriced_or_stale_pricing"
        elif diagnostics:
            status = "partial"
            reason = "partial_parse"
        reading = _empty_reading(
            status=status,
            reason=reason,
            generated_at=generated_at,
            diagnostics=diagnostics,
            source=source,
        )
        reading["models"] = models
        reading["totals"] = totals
        reading["usage"] = usage
        return _apply_freshness(reading, now=now)
    if str(raw.get("schema") or ""):
        return None
    return None


def reading_from_dict(
    raw: Any, *, now: float | None = None, source: str = "snapshot:tokscale"
) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    if str(raw.get("schema") or "") != SCHEMA:
        return coerce_payload(raw, now=now, source=source)
    generated_at = _text(raw.get("generated_at")) or _now_iso(now)
    models_in = raw.get("models") if isinstance(raw.get("models"), list) else []
    models: list[dict[str, Any]] = []
    diagnostics = [
        _text(item) for item in (raw.get("diagnostics") or []) if _text(item)
    ]
    for index, item in enumerate(models_in):
        if not isinstance(item, dict):
            diagnostics.append(f"models_entry_skipped:{index}")
            continue
        client = _text(item.get("client")).lower()
        agent = _text(item.get("agent")).lower() or CLIENT_TO_AGENT.get(client)
        model = _text(item.get("model"))
        if not model:
            diagnostics.append(f"models_entry_missing_model:{index}")
            continue
        pricing = _text(item.get("pricing")).lower() or "unknown"
        if pricing not in {"known", "unknown"}:
            diagnostics.append(f"malformed_optional:pricing:{model}")
            pricing = "unknown"
        cost = item.get("cost") if pricing == "known" else None
        if not isinstance(cost, (int, float)) or isinstance(cost, bool):
            if cost is not None and pricing == "known":
                diagnostics.append(f"malformed_optional:cost:{model}")
            cost = None
            pricing = "unknown"
        input_tokens, input_bad = _int_field(item.get("input"))
        output_tokens, output_bad = _int_field(item.get("output"))
        cache_read, cache_read_bad = _int_field(
            item.get("cache_read") if "cache_read" in item else item.get("cacheRead")
        )
        cache_write, cache_write_bad = _int_field(
            item.get("cache_write") if "cache_write" in item else item.get("cacheWrite")
        )
        for flag, field in (
            (input_bad, "input"),
            (output_bad, "output"),
            (cache_read_bad, "cache_read"),
            (cache_write_bad, "cache_write"),
        ):
            if flag:
                diagnostics.append(f"malformed_optional:{field}:{model}")
        models.append(
            {
                "client": client or "unknown",
                "agent": agent or None,
                "provider": _text(item.get("provider")).lower() or None,
                "model": model,
                "input": input_tokens,
                "output": output_tokens,
                "cache_read": cache_read,
                "cache_write": cache_write,
                "reasoning": _int_field(item.get("reasoning"))[0],
                "messages": _int_field(
                    item.get("messages")
                    if "messages" in item
                    else item.get("messageCount")
                )[0],
                "pricing": pricing,
                "cost": float(cost) if cost is not None else None,
                "familiar_client": agent in CLIENT_TO_AGENT.values(),
            }
        )
    totals_raw = raw.get("totals") if isinstance(raw.get("totals"), dict) else {}
    totals_pricing = _text(totals_raw.get("pricing")).lower() or "unknown"
    if totals_pricing not in {"known", "unknown"}:
        diagnostics.append("malformed_optional:totals.pricing")
        totals_pricing = "unknown"
    totals_cost = totals_raw.get("cost") if totals_pricing == "known" else None
    if not isinstance(totals_cost, (int, float)) or isinstance(totals_cost, bool):
        if totals_raw.get("cost") not in (None, "") and totals_pricing == "known":
            diagnostics.append("malformed_optional:totals.cost")
        totals_cost = None
        totals_pricing = "unknown"
    usage, usage_diag = parse_usage_payload(raw.get("usage"))
    diagnostics.extend(usage_diag)
    status = _text(raw.get("status")).lower() or "observed"
    reading = {
        "schema": SCHEMA,
        "status": status,
        "reason": _text(raw.get("reason")) or status,
        "generated_at": generated_at,
        "source": _text(raw.get("source")) or source,
        "provenance": raw.get("provenance")
        if isinstance(raw.get("provenance"), dict)
        else {
            "binary": None,
            "home": None,
            "commands": [],
            "offline_models": True,
        },
        "freshness": {},
        "models": models,
        "totals": {
            "input": _int_field(totals_raw.get("input"))[0],
            "output": _int_field(totals_raw.get("output"))[0],
            "cache_read": _int_field(totals_raw.get("cache_read"))[0],
            "cache_write": _int_field(totals_raw.get("cache_write"))[0],
            "messages": _int_field(totals_raw.get("messages"))[0],
            "cost": float(totals_cost) if totals_cost is not None else None,
            "pricing": totals_pricing,
            "group_by": _text(totals_raw.get("group_by") or totals_raw.get("groupBy")),
        },
        "usage": usage,
        "diagnostics": diagnostics,
    }
    return _apply_freshness(reading, now=now)


def _write_cache(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    encoded = json.dumps(payload, ensure_ascii=False, indent=2)
    fd, tmp_name = tempfile.mkstemp(
        prefix="tokscale-", suffix=".json", dir=str(path.parent)
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        Path(tmp_name).replace(path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def load_cached_reading(
    *,
    env: Mapping[str, str] | None = None,
    state_home: Path | str | None = None,
    now: float | None = None,
) -> dict[str, Any] | None:
    environ = env if env is not None else os.environ
    path = cache_path(environ, state_home)
    if not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return _empty_reading(
            status="error",
            reason="cache_malformed",
            generated_at=_now_iso(now),
            diagnostics=[f"cache_malformed:{exc}"],
            source="cache:tokscale",
        )
    reading = coerce_payload(raw, now=now, source="cache:tokscale")
    if reading is None:
        return _empty_reading(
            status="error",
            reason="cache_unrecognized",
            generated_at=_now_iso(now),
            diagnostics=["cache_unrecognized"],
            source="cache:tokscale",
        )
    return reading


def load_import_reading(
    path: Path, *, now: float | None = None
) -> dict[str, Any] | None:
    if not path.is_file():
        return _empty_reading(
            status="error",
            reason="import_missing",
            generated_at=_now_iso(now),
            diagnostics=[f"import_missing:{path.name}"],
            source="import:tokscale-json",
        )
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return _empty_reading(
            status="error",
            reason="import_malformed_json",
            generated_at=_now_iso(now),
            diagnostics=[f"import_malformed_json:{exc}"],
            source="import:tokscale-json",
        )
    reading = coerce_payload(raw, now=now, source="import:tokscale-json")
    if reading is None:
        return _empty_reading(
            status="error",
            reason="import_unrecognized",
            generated_at=_now_iso(now),
            diagnostics=["import_unrecognized"],
            source="import:tokscale-json",
        )
    return reading


def _default_runner(
    cmd: list[str], *, timeout: float, env: Mapping[str, str]
) -> tuple[int, str, str, bool]:
    for token in cmd[1:]:
        if token in FORBIDDEN_TOKENS or token.split("=")[0] in FORBIDDEN_TOKENS:
            return 2, "", f"refused forbidden tokscale token:{token}", False
    try:
        completed = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=dict(env),
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        stdout = (
            exc.stdout.decode("utf-8", "replace")
            if isinstance(exc.stdout, bytes)
            else (exc.stdout or "")
        )
        stderr = (
            exc.stderr.decode("utf-8", "replace")
            if isinstance(exc.stderr, bytes)
            else (exc.stderr or "")
        )
        return 124, stdout, stderr or "timeout", True
    except OSError as exc:
        return 127, "", str(exc), False
    return completed.returncode, completed.stdout or "", completed.stderr or "", False


def _subprocess_env(env: Mapping[str, str], home: Path) -> dict[str, str]:
    out = {str(k): str(v) for k, v in env.items()}
    if _is_operator_home(home):
        return out
    out["HOME"] = str(home)
    out["XDG_CONFIG_HOME"] = str(home / ".config")
    out["XDG_CACHE_HOME"] = str(home / ".cache")
    out["XDG_DATA_HOME"] = str(home / ".local" / "share")
    out["TOKSCALE_HOME"] = str(home)
    return out


def _merge_kept_cache(cached: dict[str, Any], *, diagnostic: str) -> dict[str, Any]:
    kept = dict(cached)
    diagnostics = list(kept.get("diagnostics") or [])
    diagnostics.append(diagnostic)
    kept["diagnostics"] = diagnostics
    return kept


def format_preview_lines(reading: Mapping[str, Any] | None) -> list[str]:
    if not isinstance(reading, Mapping):
        return []
    totals = reading.get("totals") if isinstance(reading.get("totals"), dict) else {}
    models = reading.get("models") if isinstance(reading.get("models"), list) else []
    lines = [
        "tokscale status={status} reason={reason} source={source} "
        "models={count} pricing={pricing}".format(
            status=reading.get("status"),
            reason=reading.get("reason"),
            source=reading.get("source"),
            count=len(models),
            pricing=totals.get("pricing") or "unknown",
        )
    ]
    if reading.get("diagnostics"):
        lines.append(
            "tokscale diagnostics: "
            + "; ".join(str(item) for item in reading["diagnostics"])
        )
    for row in models:
        if not isinstance(row, dict):
            continue
        slot = f"{row.get('agent') or row.get('client')}:{row.get('model')}"
        extra = ""
        if row.get("pricing") == "known" and row.get("cost") is not None:
            extra = f" cost={row.get('cost')}"
        lines.append(
            f"  tokscale  {slot}  in={row.get('input')} out={row.get('output')} "
            f"cache={row.get('cache_read')} pricing={row.get('pricing')}{extra}"
        )
    return lines


def collect_tokscale_usage(
    *,
    env: Mapping[str, str] | None = None,
    runner: Runner | None = None,
    now: float | None = None,
    refresh: bool | None = None,
    state_home: Path | str | None = None,
) -> dict[str, Any]:
    """Collect optional tokscale readings. Never raises. Spawns CLI only on refresh."""
    environ = env if env is not None else os.environ
    generated_at = _now_iso(now)
    run = runner or _default_runner
    timeout = _timeout_s(environ)
    do_refresh = (
        _truthy(environ.get("VIBECRAFTED_TOKSCALE_REFRESH"))
        if refresh is None
        else bool(refresh)
    )

    if _truthy(environ.get("VIBECRAFTED_TOKSCALE_DISABLE")):
        return _empty_reading(
            status="unavailable",
            reason="disabled",
            generated_at=generated_at,
            diagnostics=["VIBECRAFTED_TOKSCALE_DISABLE"],
        )

    import_raw = str(environ.get("VIBECRAFTED_TOKSCALE_JSON") or "").strip()
    if import_raw:
        imported = load_import_reading(Path(import_raw).expanduser(), now=now)
        if imported is not None and imported.get("status") not in {"error"}:
            try:
                _write_cache(cache_path(environ, state_home), imported)
            except OSError as exc:
                imported["diagnostics"] = list(imported.get("diagnostics") or []) + [
                    f"cache_write_failed:{exc}"
                ]
        return (
            imported
            if imported is not None
            else _empty_reading(
                status="error",
                reason="import_failed",
                generated_at=generated_at,
                source="import:tokscale-json",
            )
        )

    if not do_refresh:
        cached = load_cached_reading(env=environ, state_home=state_home, now=now)
        if cached is not None:
            return cached
        return _empty_reading(
            status="unavailable",
            reason="cache_absent",
            generated_at=generated_at,
            diagnostics=[
                (
                    "startup reads $VIBECRAFTED_HOME/telemetry/tokscale/models.json; "
                    "set VIBECRAFTED_TOKSCALE_REFRESH=1 or VIBECRAFTED_TOKSCALE_JSON"
                )
            ],
            source="cache:tokscale",
        )

    binary = _binary(environ)
    cached = load_cached_reading(env=environ, state_home=state_home, now=now)
    if not binary:
        if cached and cached.get("models"):
            return _merge_kept_cache(cached, diagnostic="refresh_cli_absent_kept_cache")
        return _empty_reading(
            status="absent",
            reason="cli_absent",
            generated_at=generated_at,
        )

    home = _source_home(environ)
    if home is None:
        if cached and cached.get("models"):
            return _merge_kept_cache(
                cached, diagnostic="refresh_home_unresolvable_kept_cache"
            )
        return _empty_reading(
            status="unavailable",
            reason="home_unresolvable",
            generated_at=generated_at,
            binary=binary,
            diagnostics=["source home could not be resolved"],
        )

    usage_opt_in = _truthy(environ.get("VIBECRAFTED_TOKSCALE_USAGE"))
    commands: list[list[str]] = []
    diagnostics: list[str] = []
    models: list[dict[str, Any]] = []
    totals = _zero_totals()
    usage_rows: list[dict[str, Any]] = []
    statuses: list[str] = []
    reasons: list[str] = []
    unpriced = False
    child_env = _subprocess_env(environ, home)

    models_cmd = [
        binary,
        "--offline",
        "--home",
        str(home),
        "--no-spinner",
        "models",
        "--json",
    ]
    commands.append(_argv_for_provenance(models_cmd, home))
    rc, stdout, stderr, timed_out = run(models_cmd, timeout=timeout, env=child_env)
    unpriced = unpriced or _unpriced(stderr)
    payload = _extract_json(stdout) if stdout.strip() else None
    if timed_out and payload is None:
        statuses.append("timeout")
        reasons.append("models_timeout")
        diagnostics.append("models_timeout")
        if stderr:
            diagnostics.append(stderr)
    elif rc != 0 and payload is None:
        statuses.append("error")
        reasons.append("models_failed")
        diagnostics.append(f"models_exit:{rc}")
        if stderr:
            diagnostics.append(stderr)
        if stdout:
            diagnostics.append(stdout)
    elif payload is None:
        statuses.append("error")
        reasons.append("models_malformed_json")
        diagnostics.append("models_malformed_json")
        if stdout:
            diagnostics.append(stdout)
        if stderr:
            diagnostics.append(stderr)
    else:
        models, totals, model_diag = parse_models_payload(payload, unpriced=unpriced)
        diagnostics.extend(model_diag)
        if timed_out:
            statuses.append("partial")
            reasons.append("models_timeout_partial")
            diagnostics.append("models_timeout_partial")
        elif unpriced:
            statuses.append("partial")
            reasons.append("unpriced_or_stale_pricing")
        else:
            statuses.append("observed")
            reasons.append("models_ok")

    if usage_opt_in:
        if _is_operator_home(home):
            diagnostics.append("usage_skipped_operator_home_writes_settings")
        else:
            usage_cmd = [binary, "--no-spinner", "usage", "--json"]
            commands.append(_argv_for_provenance(usage_cmd, home))
            u_rc, u_out, u_err, u_to = run(usage_cmd, timeout=timeout, env=child_env)
            if u_to:
                statuses.append("timeout")
                reasons.append("usage_timeout")
                diagnostics.append("usage_timeout")
                if u_err:
                    diagnostics.append(u_err)
            elif u_rc != 0 and not (u_out or "").strip():
                statuses.append("error")
                reasons.append("usage_failed")
                diagnostics.append(f"usage_exit:{u_rc}")
                if u_err:
                    diagnostics.append(u_err)
            else:
                u_payload = _extract_json(u_out)
                if u_payload is None:
                    statuses.append("error")
                    reasons.append("usage_malformed_json")
                    diagnostics.append("usage_malformed_json")
                    if u_out:
                        diagnostics.append(u_out)
                else:
                    usage_rows, usage_diag = parse_usage_payload(u_payload)
                    diagnostics.extend(usage_diag)
                    statuses.append("observed")
                    reasons.append("usage_ok")

    status = "unavailable"
    if (
        "timeout" in statuses
        and "observed" not in statuses
        and "partial" not in statuses
    ):
        status = "timeout"
    elif (
        "error" in statuses and "observed" not in statuses and "partial" not in statuses
    ):
        status = "error"
    elif "partial" in statuses:
        status = "partial"
    elif "observed" in statuses:
        status = "observed"
    elif statuses:
        status = statuses[-1]

    reason = reasons[0] if reasons else "unavailable"
    if unpriced and "unpriced_or_stale_pricing" not in diagnostics:
        diagnostics.append("unpriced_or_stale_pricing")

    if (
        status in {"timeout", "error", "unavailable"}
        and not models
        and cached
        and cached.get("models")
    ):
        return _merge_kept_cache(
            cached, diagnostic=f"refresh_failed_kept_cache:{reason}"
        )

    reading = {
        "schema": SCHEMA,
        "status": status,
        "reason": reason,
        "generated_at": generated_at,
        "source": SOURCE,
        "provenance": {
            "binary": Path(binary).name,
            "home": "<source-home>",
            "commands": commands,
            "offline_models": True,
            "usage_opt_in": usage_opt_in,
            "refresh": True,
        },
        "freshness": {
            "collected_at": generated_at,
            "age_seconds": 0,
            "stale": False,
        },
        "models": models,
        "totals": totals,
        "usage": usage_rows,
        "diagnostics": diagnostics,
    }
    if models or status in {"observed", "partial"}:
        try:
            _write_cache(cache_path(environ, state_home), reading)
        except OSError as exc:
            reading["diagnostics"] = list(reading.get("diagnostics") or []) + [
                f"cache_write_failed:{exc}"
            ]
    return reading
