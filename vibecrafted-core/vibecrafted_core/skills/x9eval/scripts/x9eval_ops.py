#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""x9eval_ops.py — Integrator & Worker CLI helper for the x9eval skill.

Subcommands:
  preflight     Verify repo baseline, plan frontmatter, band disjointness, and
                COMPILE_EMBARGO grade (Grade A vs Grade B) before launching.
  watch-inbox   One-way megaphone waiter for workers: watches the run's durable
                control-plane inbox (`vibecrafted message` / `x9run message`)
                until an unacknowledged message arrives, then prints it and exits.
  warn-worker   Enforce the 1-strike fair warning ("upomnienie") policy: sends
                a one-way megaphone message to a live run (or emits a resume
                fallback for a stopped run) and refuses a 2nd warning on the
                same run_id.
  audit-wave    Inspect settled runs (meta.json + transcript.log + worktree git
                state), detect COMPILE_EMBARGO violations and build/test litter,
                compute adaptive quorum (>=3 clean across >=2 model families),
                and write JSON + Markdown reports to files.
  cleanup-wave  Dry-run by default: inspect wave worktrees & cut/* branches for
                patch-equivalent integration before optional removal (--apply).

Stdlib-only Python 3.11+ executed via `uv run`.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

# ---------------------------------------------------------------------------
# Paths & Runtime Resolution (x9run-first with vibecrafted fallback)
# ---------------------------------------------------------------------------


def resolve_state_home(override: str | None = None) -> Path:
    if override:
        return Path(override).expanduser().resolve()
    for env_key in ("X9RUN_HOME", "VIBECRAFTED_HOME"):
        val = os.environ.get(env_key, "").strip()
        if val:
            return Path(val).expanduser().resolve()
    return (Path.home() / ".vibecrafted").resolve()


def resolve_control_plane(state_home: Path) -> Path:
    return state_home / "control_plane"


def resolve_runs_dir(state_home: Path, override: str | None = None) -> Path:
    if override:
        return Path(override).expanduser().resolve()
    return resolve_control_plane(state_home) / "runtime_runs"


def resolve_messages_dir(state_home: Path, override: str | None = None) -> Path:
    if override:
        return Path(override).expanduser().resolve()
    return resolve_control_plane(state_home) / "messages"


def resolve_runner_cli() -> str:
    for candidate in ("x9run", "vibecrafted"):
        if shutil.which(candidate):
            return candidate
    return "vibecrafted"


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )


def _read_json(path: Path) -> dict[str, Any]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _run_cmd(
    cmd: list[str], *, cwd: Path | None = None, timeout: int = 30
) -> tuple[int, str, str]:
    try:
        cp = subprocess.run(
            cmd,
            cwd=str(cwd) if cwd else None,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        return cp.returncode, cp.stdout, cp.stderr
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 127, "", str(exc)


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


# ---------------------------------------------------------------------------
# COMPILE_EMBARGO Detectors (Executed Commands vs Prompt Text)
# ---------------------------------------------------------------------------

# Minor commands that deserve 1 fair warning ("upomnienie") rather than instant
# execution when no build/test artifacts were generated.
_MINOR_EMBARGO_RE = re.compile(
    r"(?:^|[;&|]\s*|\s)(?:"
    r"swift\s+(?:--version|package\s+--version)"
    r"|cargo\s+--version"
    r"|rustc\s+--version"
    r"|pytest\s+--version"
    r"|mypy\s+--version"
    r"|ruff\s+--version"
    r")(?:\s|$|\"|')"
)

# Full forbidden compilation / typechecking / testing / execution commands.
_MAJOR_EMBARGO_RE = re.compile(
    r"(?:^|[;&|]\s*)(?:env\s+[^\s=]+=\S+\s+)*(?:"
    r"swift\s+(?:build|test|run)\b"
    r"|swiftc\b"
    r"|xcodebuild\b"
    r"|cargo\s+(?:build|check|test|clippy|run|bench|doc)\b"
    r"|rustc\b"
    r"|uv\s+(?:run|sync)\b"
    r"|pytest\b"
    r"|mypy\b"
    r"|ruff\s+(?:check|format)\b"
    r"|bandit\b"
    r"|make\s+(?:verify|test|check|lint|typecheck|security|build|install)\b"
    r"|docker\s+(?:build|compose)\b"
    r"|npm\s+(?:test|run\s+(?:build|test|lint|check))\b"
    r"|pnpm\s+(?:test|build|check|lint)\b"
    r"|python3?\s+-m\s+(?:pytest|mypy|unittest|py_compile|compileall)\b"
    r")"
)

_FORBIDDEN_BUILD_DIRS = (
    ".venv",
    "macos/.build",
    ".build",
    "target",
    "htmlcov",
    "dist",
    "build",
    "__pycache__",
)

_TEST_FILE_RE = re.compile(
    r"(?:^|/)(?:tests?/.*|.*Tests?\.swift|test_[^/]+\.py|[^/]+_test\.py|[^/]+\.(?:test|spec)\.[jt]sx?)$"
)


@dataclass(frozen=True)
class CommandMatch:
    severity: str  # "minor" | "major"
    command: str
    line_no: int


def _extract_executed_commands(transcript_path: Path) -> list[tuple[int, str]]:
    """Extract shell commands actually executed by the worker from transcript.log.

    Handles Claude stream-json (`tool_use` with `input.command`), Codex JSONL
    (`exec_command` / `shell` / `function_call` arguments with `cmd`/`command`),
    and AGY JSONL (`run_command` with `CommandLine`). Deliberately ignores
    plain prompt/assistant prose so mentioning a forbidden command in the brief
    or report never triggers a false positive.
    """
    commands: list[tuple[int, str]] = []
    if not transcript_path.is_file():
        return commands

    def _walk(obj: Any, line_no: int) -> None:
        if isinstance(obj, dict):
            # Claude / Anthropic tool_use
            if obj.get("type") == "tool_use" and str(obj.get("name") or "").lower() in {
                "bash",
                "run_command",
                "exec_command",
                "shell",
            }:
                inp = obj.get("input")
                if isinstance(inp, dict):
                    for key in ("command", "CommandLine", "cmd"):
                        val = inp.get(key)
                        if isinstance(val, str) and val.strip():
                            commands.append((line_no, val.strip()))
            # OpenAI Codex / Responses function_call or item.command_execution
            if obj.get("type") in {"command_execution", "local_shell_call"}:
                val = obj.get("command")
                if isinstance(val, str) and val.strip():
                    commands.append((line_no, val.strip()))
                elif isinstance(val, list):
                    commands.append((line_no, " ".join(str(x) for x in val)))
            if obj.get("type") == "function_call" and str(
                obj.get("name") or ""
            ).lower() in {
                "shell",
                "exec_command",
                "run_command",
                "bash",
            }:
                raw_args = obj.get("arguments")
                if isinstance(raw_args, str):
                    try:
                        parsed_args = json.loads(raw_args)
                        if isinstance(parsed_args, dict):
                            for key in ("command", "cmd", "CommandLine"):
                                val = parsed_args.get(key)
                                if isinstance(val, str) and val.strip():
                                    commands.append((line_no, val.strip()))
                                elif isinstance(val, list):
                                    commands.append(
                                        (line_no, " ".join(str(x) for x in val))
                                    )
                    except json.JSONDecodeError:
                        pass
            # AGY tool_calls array entries
            if "CommandLine" in obj and isinstance(obj["CommandLine"], str):
                cmd_text = obj["CommandLine"].strip()
                if cmd_text:
                    commands.append((line_no, cmd_text))
            for val in obj.values():
                _walk(val, line_no)
        elif isinstance(obj, list):
            for item in obj:
                _walk(item, line_no)

    try:
        with transcript_path.open("r", encoding="utf-8", errors="replace") as fh:
            for idx, line in enumerate(fh, start=1):
                stripped = line.strip()
                if not stripped:
                    continue
                if stripped.startswith("{"):
                    try:
                        parsed = json.loads(stripped)
                    except json.JSONDecodeError:
                        continue
                    _walk(parsed, idx)
                elif stripped.startswith(("$ ", "+ ")):
                    commands.append((idx, stripped[2:].strip()))
    except OSError:
        return commands

    # Deduplicate adjacent identical entries on the same line
    seen: set[tuple[int, str]] = set()
    unique: list[tuple[int, str]] = []
    for pair in commands:
        if pair not in seen:
            seen.add(pair)
            unique.append(pair)
    return unique


def scan_embargo_commands(transcript_path: Path) -> list[CommandMatch]:
    hits: list[CommandMatch] = []
    for line_no, cmd in _extract_executed_commands(transcript_path):
        # Allow the worker's own megaphone inbox watcher and ACK commands!
        if ("x9eval_ops.py" in cmd or "x9run_ops.py" in cmd) and "watch-inbox" in cmd:
            continue
        if "message" in cmd and ("--receive" in cmd or "--ack" in cmd):
            continue
        if _MAJOR_EMBARGO_RE.search(cmd):
            hits.append(CommandMatch("major", cmd[:240], line_no))
        elif _MINOR_EMBARGO_RE.search(cmd):
            hits.append(CommandMatch("minor", cmd[:240], line_no))
    return hits


def _provider_family(agent: str) -> str:
    lower = agent.strip().lower()
    if lower in {"claude", "claude-code"}:
        return "claude"
    if lower in {"codex", "openai"}:
        return "codex"
    if lower in {"agy", "gemini"}:
        return "agy"
    return lower or "unknown"


# ---------------------------------------------------------------------------
# Subcommand 1: preflight
# ---------------------------------------------------------------------------


def _parse_frontmatter(text: str) -> dict[str, str]:
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}
    result: dict[str, str] = {}
    for line in lines[1:]:
        if line.strip() == "---":
            break
        if ":" in line and not line.startswith(" "):
            key, _, val = line.partition(":")
            result[key.strip().lower()] = val.strip().strip("'\"")
    return result


def _extract_owned_paths(text: str) -> list[str]:
    """Extract explicit file/dir ownership lines from a plan brief if declared."""
    paths: list[str] = []
    in_section = False
    for line in text.splitlines():
        low = line.strip().lower()
        if re.match(r"^#{1,4}\s+.*(owned|file ownership|allowed paths|scope)", low):
            in_section = True
            continue
        if in_section and line.strip().startswith("#"):
            in_section = False
            continue
        if in_section:
            for match in re.findall(r"`([A-Za-z0-9_./*-]+)`", line):
                if "/" in match or "." in match:
                    paths.append(match.rstrip("/"))
    return sorted(set(paths))


def cmd_preflight(args: argparse.Namespace) -> int:
    repo = Path(args.repo).expanduser().resolve()
    errors: list[str] = []
    warnings: list[str] = []

    if not repo.is_dir():
        errors.append(f"repo_not_found:{repo}")
        base_sha = ""
        branch = ""
        dirty_files: list[str] = []
    else:
        rc_sha, out_sha, _ = _run_cmd(["git", "rev-parse", "HEAD"], cwd=repo)
        base_sha = out_sha.strip() if rc_sha == 0 else ""
        if not base_sha:
            errors.append("git_head_unresolved")
        rc_br, out_br, _ = _run_cmd(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=repo
        )
        branch = out_br.strip() if rc_br == 0 else ""
        rc_st, out_st, _ = _run_cmd(["git", "status", "--porcelain"], cwd=repo)
        dirty_files = (
            [ln for ln in out_st.splitlines() if ln.strip()] if rc_st == 0 else []
        )
        if dirty_files:
            warnings.append(
                f"working_tree_dirty:{len(dirty_files)} item(s) — pin explicit --base SHA and document ownership"
            )

    guard_script = repo / "scripts" / "git-hooks" / "embargo-guard.sh"
    embargo_grade = (
        "A (repository-enforced)"
        if guard_script.is_file()
        else "B (dispatcher-enforced operational)"
    )

    plan_files: list[Path] = []
    for raw in args.plans or []:
        p = Path(raw).expanduser().resolve()
        if p.is_dir():
            plan_files.extend(sorted(p.glob("cut-*.md")))
            plan_files.extend(sorted(p.glob("w1-*.md")))
            briefs_dir = p / "briefs"
            if briefs_dir.is_dir():
                plan_files.extend(sorted(briefs_dir.glob("*.md")))
        elif p.is_file():
            plan_files.append(p)
        else:
            errors.append(f"plan_not_found:{raw}")

    plan_reports: list[dict[str, Any]] = []
    ownership_map: dict[str, list[str]] = {}
    for pf in sorted(set(plan_files)):
        text = pf.read_text(encoding="utf-8", errors="replace")
        fm = _parse_frontmatter(text)
        has_agent_pin = bool(fm.get("agent"))
        if has_agent_pin:
            errors.append(
                f"plan_pins_agent:{pf.name} (remove 'agent:' from YAML frontmatter for multi-provider x9eval)"
            )
        owned = _extract_owned_paths(text)
        for own in owned:
            ownership_map.setdefault(own, []).append(pf.name)
        mentions_embargo = (
            "compile_embargo" in text.lower() or "compile embargo" in text.lower()
        )
        if not args.no_embargo and not mentions_embargo:
            warnings.append(f"plan_missing_embargo_clause:{pf.name}")
        plan_reports.append(
            {
                "path": str(pf),
                "name": pf.name,
                "agent_pinned": has_agent_pin,
                "mentions_embargo": mentions_embargo,
                "owned_paths": owned,
            }
        )

    overlaps = {
        path: sorted(set(owners))
        for path, owners in ownership_map.items()
        if len(set(owners)) > 1
    }
    if overlaps:
        for path, owners in overlaps.items():
            errors.append(f"band_ownership_overlap:{path} -> {', '.join(owners)}")

    payload: dict[str, Any] = {
        "schema": "x9eval.preflight.v1",
        "checked_at": _now_iso(),
        "repo": str(repo),
        "branch": branch,
        "base_sha": base_sha,
        "dirty_count": len(dirty_files),
        "embargo_enabled": not args.no_embargo,
        "embargo_grade": embargo_grade
        if not args.no_embargo
        else "OFF (explicit opt-out)",
        "runner_cli": resolve_runner_cli(),
        "plans": plan_reports,
        "ownership_overlaps": overlaps,
        "errors": errors,
        "warnings": warnings,
        "ready": len(errors) == 0,
    }
    out = Path(args.output).expanduser().resolve()
    _write_json(out, payload)
    status_label = "READY" if payload["ready"] else "BLOCKED"
    print(
        f"[x9eval preflight] {status_label} | base={base_sha[:12] or 'none'} | "
        f"grade={payload['embargo_grade']} | errors={len(errors)} warnings={len(warnings)} | "
        f"report={out}"
    )
    return 0 if payload["ready"] else 1


# ---------------------------------------------------------------------------
# Subcommand 2: watch-inbox (1-way megaphone waiter for workers)
# ---------------------------------------------------------------------------


def _unacked_messages_for_run(messages_dir: Path, run_id: str) -> list[dict[str, Any]]:
    if not messages_dir.is_dir():
        return []
    found: list[dict[str, Any]] = []
    for path in sorted(messages_dir.glob("msg-*.json")):
        rec = _read_json(path)
        if rec.get("run_id") != run_id:
            continue
        state = str(rec.get("delivery_state") or "")
        if state in {"agent_acknowledged", "context_injected"}:
            continue
        found.append(rec)
    return sorted(
        found,
        key=lambda r: (str(r.get("created_at") or ""), str(r.get("message_id") or "")),
    )


def cmd_watch_inbox(args: argparse.Namespace) -> int:
    run_id = (
        args.run_id
        or os.environ.get("VIBECRAFTED_RUN_ID")
        or os.environ.get("X9RUN_RUN_ID")
        or ""
    ).strip()
    if not run_id:
        print(
            "[x9eval watch-inbox] error: --run-id (or VIBECRAFTED_RUN_ID / X9RUN_RUN_ID) is required",
            file=sys.stderr,
        )
        return 1

    state_home = resolve_state_home(args.state_home)
    messages_dir = resolve_messages_dir(state_home, args.messages_dir)
    runner = resolve_runner_cli()
    interval = max(0.1, float(args.interval))
    deadline = (
        time.monotonic() + float(args.timeout)
        if args.timeout and args.timeout > 0
        else None
    )

    while True:
        msgs = _unacked_messages_for_run(messages_dir, run_id)
        if msgs:
            payload: dict[str, Any] = {
                "schema": "x9eval.megaphone-event.v1",
                "event": "message",
                "run_id": run_id,
                "received_at": _now_iso(),
                "count": len(msgs),
                "messages": [
                    {
                        "message_id": str(m.get("message_id") or ""),
                        "delivery_state": str(m.get("delivery_state") or ""),
                        "created_at": str(m.get("created_at") or ""),
                        "text": str(m.get("text") or ""),
                        "ack_command": f"{runner} message --run-id {run_id} --ack {m.get('message_id', '')}",
                    }
                    for m in msgs
                ],
            }
            if args.output:
                _write_json(Path(args.output).expanduser().resolve(), payload)
            print(json.dumps(payload, indent=2, ensure_ascii=False))
            return 0

        if not args.until_event:
            empty_payload: dict[str, Any] = {
                "schema": "x9eval.megaphone-event.v1",
                "event": "empty",
                "run_id": run_id,
                "checked_at": _now_iso(),
                "count": 0,
                "messages": [],
            }
            if args.output:
                _write_json(Path(args.output).expanduser().resolve(), empty_payload)
            print(json.dumps(empty_payload, indent=2, ensure_ascii=False))
            return 0

        if args.host_pid and not _pid_alive(int(args.host_pid)):
            return 0

        if deadline is not None and time.monotonic() >= deadline:
            timeout_payload: dict[str, Any] = {
                "schema": "x9eval.megaphone-event.v1",
                "event": "timeout",
                "run_id": run_id,
                "checked_at": _now_iso(),
                "count": 0,
                "messages": [],
            }
            if args.output:
                _write_json(Path(args.output).expanduser().resolve(), timeout_payload)
            print(json.dumps(timeout_payload, indent=2, ensure_ascii=False))
            return 0

        time.sleep(interval)


# ---------------------------------------------------------------------------
# Subcommand 3: warn-worker (1-strike fair warning / "upomnienie")
# ---------------------------------------------------------------------------


def _existing_warnings_for_run(messages_dir: Path, run_id: str) -> list[dict[str, Any]]:
    if not messages_dir.is_dir():
        return []
    hits: list[dict[str, Any]] = []
    prefix = "x9eval:warn:"
    for path in sorted(messages_dir.glob("msg-*.json")):
        rec = _read_json(path)
        if rec.get("run_id") != run_id:
            continue
        idem = str(rec.get("idempotency_key") or "")
        if idem.startswith(prefix):
            hits.append(rec)
    return hits


def cmd_warn_worker(args: argparse.Namespace) -> int:
    run_id = args.run_id.strip()
    reason = args.reason.strip()
    if not run_id or not reason:
        print(
            "[x9eval warn-worker] error: --run-id and --reason are required",
            file=sys.stderr,
        )
        return 1

    state_home = resolve_state_home(args.state_home)
    runs_dir = resolve_runs_dir(state_home, args.runs_dir)
    messages_dir = resolve_messages_dir(state_home, args.messages_dir)
    runner = resolve_runner_cli()

    meta_path = runs_dir / run_id / "meta.json"
    meta = _read_json(meta_path)
    agent = str(meta.get("agent") or args.agent or "unknown")
    status = str(meta.get("status") or "unknown")
    worker_pid = int(meta.get("worker_pid") or 0)
    is_live = status not in {"completed", "failed", "cancelled", "timed_out"} and (
        worker_pid == 0 or _pid_alive(worker_pid)
    )

    prior_warnings = _existing_warnings_for_run(messages_dir, run_id)
    out_path = Path(args.output).expanduser().resolve()

    # Enforce strict 1-strike policy: a 2nd violation after warning = disqualify!
    if prior_warnings:
        payload: dict[str, Any] = {
            "schema": "x9eval.warning.v1",
            "run_id": run_id,
            "agent": agent,
            "verdict": "disqualified_repeat_violation",
            "prior_warnings": [str(w.get("message_id") or "") for w in prior_warnings],
            "reason": reason,
            "action_taken": "refused_second_warning",
            "checked_at": _now_iso(),
        }
        _write_json(out_path, payload)
        print(
            f"[x9eval warn-worker] DISQUALIFIED (repeat violation after warning "
            f"{payload['prior_warnings'][0]}) | run_id={run_id} | report={out_path}"
        )
        return 2

    idem_key = f"x9eval:warn:1:{run_id}"
    warning_text = (
        f"[X9EVAL INTEGRATOR MEGAPHONE — WARNING 1/1]\n"
        f"run_id: {run_id}\n"
        f"reason: {reason}\n\n"
        f"This is your single fair warning (upomnienie). Stop any forbidden compiler/test/lint "
        f"commands immediately, stay strictly inside your declared source domain, acknowledge "
        f'this notice via `{runner} message --run-id "{run_id}" --ack <MESSAGE_ID>`, and '
        f"finish cleanly with a checkpoint commit (`git commit --no-verify`). A second violation "
        f"disqualifies this run in W2.\n"
    )

    transport = "megaphone_message" if is_live else "stopped_resume_fallback"
    send_cmd = [
        runner,
        "message",
        "--run-id",
        run_id,
        "--file",
        "<warning_file>",
        "--idempotency-key",
        idem_key,
        "--json",
    ]
    resume_cmd = (
        [runner, "resume", agent, "--run-id", run_id] if agent != "unknown" else []
    )

    action_taken = "dry_run"
    delivery_receipt: dict[str, Any] | None = None
    rc = 0

    if args.apply:
        if is_live or not args.allow_resume:
            with tempfile.NamedTemporaryFile(
                "w", encoding="utf-8", suffix=".txt", delete=False
            ) as tf:
                tf.write(warning_text)
                tmp_file = Path(tf.name)
            try:
                real_cmd = [
                    runner,
                    "message",
                    "--run-id",
                    run_id,
                    "--file",
                    str(tmp_file),
                    "--idempotency-key",
                    idem_key,
                    "--json",
                ]
                rc, stdout, stderr = _run_cmd(real_cmd, timeout=30)
                if rc == 0:
                    action_taken = "sent_via_megaphone_message"
                    try:
                        delivery_receipt = json.loads(stdout)
                    except json.JSONDecodeError:
                        delivery_receipt = {"raw_stdout": stdout.strip()}
                else:
                    action_taken = "megaphone_send_failed"
                    delivery_receipt = {
                        "rc": rc,
                        "stdout": stdout.strip(),
                        "stderr": stderr.strip(),
                    }
            finally:
                tmp_file.unlink(missing_ok=True)
        elif args.allow_resume and resume_cmd:
            rc, stdout, stderr = _run_cmd(
                [*resume_cmd, "--prompt", warning_text],
                timeout=30,
            )
            action_taken = "resumed_with_warning" if rc == 0 else "resume_failed"
            delivery_receipt = {
                "rc": rc,
                "stdout": stdout.strip(),
                "stderr": stderr.strip(),
            }

    payload = {
        "schema": "x9eval.warning.v1",
        "run_id": run_id,
        "agent": agent,
        "run_status": status,
        "is_live": is_live,
        "verdict": "warning_1_of_1",
        "idempotency_key": idem_key,
        "transport": transport,
        "reason": reason,
        "warning_text": warning_text,
        "suggested_message_command": send_cmd,
        "suggested_resume_command": resume_cmd,
        "action_taken": action_taken,
        "delivery_receipt": delivery_receipt,
        "checked_at": _now_iso(),
    }
    _write_json(out_path, payload)
    print(
        f"[x9eval warn-worker] {action_taken} ({transport}) | run_id={run_id} | "
        f"agent={agent} | report={out_path}"
    )
    return 0 if rc == 0 else 1


# ---------------------------------------------------------------------------
# Subcommand 4: audit-wave (W2 embargo audit + adaptive quorum)
# ---------------------------------------------------------------------------


def _load_wave_runs(args: argparse.Namespace) -> tuple[list[dict[str, Any]], str, bool]:
    runs: list[dict[str, Any]] = []
    base_sha = str(getattr(args, "base_sha", "") or "")
    no_embargo = bool(getattr(args, "no_embargo", False))
    embargo = not no_embargo

    if getattr(args, "manifest", ""):
        mpath = Path(args.manifest).expanduser().resolve()
        mdata = _read_json(mpath)
        if not base_sha:
            base_sha = str(mdata.get("base_sha") or "")
        if "embargo" in mdata and not no_embargo:
            embargo = bool(mdata["embargo"])
        for entry in mdata.get("runs") or []:
            if isinstance(entry, dict) and entry.get("run_id"):
                runs.append(entry)

    for rid in args.run_ids or []:
        rid = rid.strip()
        if rid and not any(r.get("run_id") == rid for r in runs):
            runs.append({"run_id": rid})

    return runs, base_sha, embargo


def _inspect_worktree(worktree: Path, base_sha: str) -> dict[str, Any]:
    if not worktree.is_dir():
        return {
            "exists": False,
            "head_sha": "",
            "commits_ahead": 0,
            "changed_files": [],
            "untracked_files": [],
            "test_files_touched": [],
            "forbidden_dirs_present": [],
        }

    rc_h, out_h, _ = _run_cmd(["git", "rev-parse", "HEAD"], cwd=worktree)
    head_sha = out_h.strip() if rc_h == 0 else ""

    commits_ahead = 0
    changed_files: list[str] = []
    if base_sha and head_sha:
        rc_c, out_c, _ = _run_cmd(
            ["git", "rev-list", "--count", f"{base_sha}..HEAD"], cwd=worktree
        )
        if rc_c == 0 and out_c.strip().isdigit():
            commits_ahead = int(out_c.strip())
        rc_f, out_f, _ = _run_cmd(
            ["git", "diff", "--name-only", f"{base_sha}..HEAD"], cwd=worktree
        )
        if rc_f == 0:
            changed_files = [ln.strip() for ln in out_f.splitlines() if ln.strip()]

    rc_s, out_s, _ = _run_cmd(["git", "status", "--porcelain"], cwd=worktree)
    untracked: list[str] = []
    if rc_s == 0:
        for ln in out_s.splitlines():
            if ln.startswith("?? "):
                untracked.append(ln[3:].strip())

    all_touched = sorted(set(changed_files + untracked))
    test_files = [f for f in all_touched if _TEST_FILE_RE.search(f)]
    forbidden_dirs: list[str] = []
    for d in _FORBIDDEN_BUILD_DIRS:
        candidate = worktree / d
        if not candidate.exists():
            continue
        # vibecrafted/x9run places an empty `target/.vc-build-lease` lock marker
        # in every managed worktree; only real build output counts as a breach.
        if d == "target" and candidate.is_dir():
            entries = {child.name for child in candidate.iterdir()}
            if entries <= {".vc-build-lease"}:
                continue
        forbidden_dirs.append(d)

    return {
        "exists": True,
        "head_sha": head_sha,
        "commits_ahead": commits_ahead,
        "changed_files": changed_files,
        "untracked_files": untracked,
        "test_files_touched": test_files,
        "forbidden_dirs_present": forbidden_dirs,
    }


def _render_audit_markdown(report: dict[str, Any]) -> str:
    lines = [
        "# x9eval Wave Audit (W2)",
        "",
        f"- **Audited At:** `{report['audited_at']}`",
        f"- **Embargo Active:** `{report['embargo_enabled']}`",
        (
            f"- **Quorum:** `{report['quorum']['status']}` "
            f"(`{report['quorum']['eligible_count']}` eligible across "
            f"`{len(report['quorum']['eligible_families'])}` families: "
            f"{', '.join(report['quorum']['eligible_families']) or 'none'})"
        ),
        "",
        "| Run ID | Agent | Model | Status | Commits | Files | Cost USD | Warnings | Embargo Verdict | Notes |",
        "|---|---|---|---|---:|---:|---:|---:|---|---|",
    ]
    for row in report["runs"]:
        raw_notes = "; ".join(row["notes"][:3]) if row["notes"] else "—"
        notes = " ".join(raw_notes.replace("|", "/").split())[:140]
        cost = (
            f"{row['cost_usd']:.2f}"
            if isinstance(row["cost_usd"], (int, float))
            else "—"
        )
        lines.append(
            f"| `{row['run_id']}` | `{row['agent']}` | `{row['model']}` | `{row['status']}` | "
            f"{row['worktree']['commits_ahead']} | {len(row['worktree']['changed_files'])} | "
            f"{cost} | {row['warnings_issued']} | `{row['embargo_verdict']}` | {notes} |"
        )
    lines.append("")
    return "\n".join(lines)


def cmd_audit_wave(args: argparse.Namespace) -> int:
    state_home = resolve_state_home(args.state_home)
    runs_dir = resolve_runs_dir(state_home, args.runs_dir)
    messages_dir = resolve_messages_dir(state_home, args.messages_dir)

    wave_runs, default_base, embargo = _load_wave_runs(args)
    if not wave_runs:
        print(
            "[x9eval audit-wave] error: supply --manifest <file> or --run-ids <id...>",
            file=sys.stderr,
        )
        return 1

    audited_rows: list[dict[str, Any]] = []
    for entry in wave_runs:
        run_id = str(entry.get("run_id") or "").strip()
        meta = _read_json(runs_dir / run_id / "meta.json")
        agent = str(meta.get("agent") or entry.get("agent") or "unknown")
        model = str(
            meta.get("model_effective")
            or meta.get("model_requested")
            or entry.get("model")
            or "unknown"
        )
        status = str(
            meta.get("status")
            or ("launch_failed" if entry.get("launch_rc", 0) != 0 else "unknown")
        )
        base_sha = str(meta.get("baseline_sha") or default_base or "")
        wt_raw = str(
            meta.get("worktree_path") or meta.get("root") or entry.get("worktree") or ""
        )
        transcript_raw = str(
            meta.get("transcript")
            or entry.get("transcript")
            or (runs_dir / run_id / "transcript.log")
        )
        report_raw = str(meta.get("report") or entry.get("report") or "")
        cost_usd = meta.get("cost_usd")

        wt_info = (
            _inspect_worktree(Path(wt_raw), base_sha)
            if wt_raw
            else _inspect_worktree(Path("/nonexistent"), "")
        )
        cmd_hits = scan_embargo_commands(Path(transcript_raw)) if embargo else []
        warnings_issued = len(_existing_warnings_for_run(messages_dir, run_id))

        notes: list[str] = []
        major_hits = [h for h in cmd_hits if h.severity == "major"]
        minor_hits = [h for h in cmd_hits if h.severity == "minor"]

        if not embargo:
            verdict = "not_assessed_no_embargo"
        elif (
            major_hits
            or wt_info["test_files_touched"]
            or wt_info["forbidden_dirs_present"]
        ):
            verdict = "disqualified_embargo"
            if major_hits:
                notes.append(f"major_cmd(x{len(major_hits)}): {major_hits[0].command}")
            if wt_info["test_files_touched"]:
                notes.append(
                    f"worker_authored_tests: {', '.join(wt_info['test_files_touched'][:3])}"
                )
            if wt_info["forbidden_dirs_present"]:
                notes.append(
                    f"build_artifacts: {', '.join(wt_info['forbidden_dirs_present'])}"
                )
        elif minor_hits:
            if warnings_issued >= 1 and len(minor_hits) > 1:
                verdict = "disqualified_repeat_violation"
                notes.append(f"repeat_minor_after_warning: {minor_hits[-1].command}")
            else:
                verdict = "warn_eligible_minor"
                notes.append(f"minor_cmd(x{len(minor_hits)}): {minor_hits[0].command}")
        else:
            verdict = "clean"

        if status not in {"completed", "settled"}:
            notes.append(f"non_completed_status:{status}")
        elif wt_info["commits_ahead"] == 0:
            notes.append("zero_commits_ahead")

        eligible = (
            status in {"completed", "settled"}
            and wt_info["commits_ahead"] > 0
            and verdict in {"clean", "not_assessed_no_embargo"}
        )

        audited_rows.append(
            {
                "run_id": run_id,
                "agent": agent,
                "family": _provider_family(agent),
                "model": model,
                "status": status,
                "baseline_sha": base_sha,
                "worktree_path": wt_raw,
                "worktree_branch": str(meta.get("worktree_branch") or ""),
                "report_path": report_raw,
                "transcript_path": transcript_raw,
                "cost_usd": cost_usd,
                "warnings_issued": warnings_issued,
                "embargo_hits": [
                    {"severity": h.severity, "line_no": h.line_no, "command": h.command}
                    for h in cmd_hits
                ],
                "embargo_verdict": verdict,
                "eligible_for_selection": eligible,
                "worktree": wt_info,
                "notes": notes,
            }
        )

    eligible_rows = [r for r in audited_rows if r["eligible_for_selection"]]
    eligible_families = sorted({r["family"] for r in eligible_rows})
    min_eligible = int(args.min_quorum)
    min_families = int(args.min_families)
    quorum_ok = (
        len(eligible_rows) >= min_eligible and len(eligible_families) >= min_families
    )

    payload: dict[str, Any] = {
        "schema": "x9eval.wave-audit.v1",
        "audited_at": _now_iso(),
        "embargo_enabled": embargo,
        "total_runs": len(audited_rows),
        "quorum": {
            "status": "PASS" if quorum_ok else "BELOW_QUORUM",
            "eligible_count": len(eligible_rows),
            "min_eligible": min_eligible,
            "eligible_families": eligible_families,
            "min_families": min_families,
        },
        "summary": {
            "clean": sum(1 for r in audited_rows if r["embargo_verdict"] == "clean"),
            "warn_eligible_minor": sum(
                1 for r in audited_rows if r["embargo_verdict"] == "warn_eligible_minor"
            ),
            "disqualified": sum(
                1
                for r in audited_rows
                if str(r["embargo_verdict"]).startswith("disqualified")
            ),
            "non_completed": sum(
                1 for r in audited_rows if r["status"] not in {"completed", "settled"}
            ),
        },
        "runs": audited_rows,
    }

    out_path = Path(args.output).expanduser().resolve()
    _write_json(out_path, payload)
    if args.markdown:
        md_path = Path(args.markdown).expanduser().resolve()
        md_path.parent.mkdir(parents=True, exist_ok=True)
        md_path.write_text(_render_audit_markdown(payload), encoding="utf-8")

    print(
        f"[x9eval audit-wave] {payload['quorum']['status']} | "
        f"eligible={len(eligible_rows)}/{len(audited_rows)} "
        f"families={','.join(eligible_families) or 'none'} | "
        f"disqualified={payload['summary']['disqualified']} "
        f"warn_minor={payload['summary']['warn_eligible_minor']} | report={out_path}"
    )
    return 0 if quorum_ok else 1


# ---------------------------------------------------------------------------
# Subcommand 5: cleanup-wave (Founder-button gated worktree pruning)
# ---------------------------------------------------------------------------


def cmd_cleanup_wave(args: argparse.Namespace) -> int:
    repo = Path(args.repo).expanduser().resolve()
    state_home = resolve_state_home(args.state_home)
    runs_dir = resolve_runs_dir(state_home, args.runs_dir)
    wave_runs, _, _ = _load_wave_runs(args)
    if not wave_runs:
        print(
            "[x9eval cleanup-wave] error: supply --manifest <file> or --run-ids <id...>",
            file=sys.stderr,
        )
        return 1

    actions: list[dict[str, Any]] = []
    for entry in wave_runs:
        run_id = str(entry.get("run_id") or "").strip()
        meta = _read_json(runs_dir / run_id / "meta.json")
        wt_raw = str(meta.get("worktree_path") or entry.get("worktree") or "")
        branch = str(meta.get("worktree_branch") or "")
        wt_path = Path(wt_raw) if wt_raw else None

        exists = bool(wt_path and wt_path.exists())
        unintegrated_commits = 0
        if branch and repo.is_dir():
            rc_ch, out_ch, _ = _run_cmd(["git", "cherry", "HEAD", branch], cwd=repo)
            if rc_ch == 0:
                unintegrated_commits = sum(
                    1 for ln in out_ch.splitlines() if ln.startswith("+ ")
                )

        blocked = unintegrated_commits > 0 and not args.force
        removed_wt = False
        removed_branch = False
        reclaimed_build_dirs: list[str] = []
        note = "dry_run"

        if blocked:
            note = f"protected_unintegrated_commits:{unintegrated_commits} (pass --force after Founder confirmation)"
        elif args.apply:
            if exists and wt_path is not None:
                for rel_build in (
                    "target",
                    "src-tauri/target",
                    "macos/.build",
                    ".build",
                    "dist",
                ):
                    bdir = wt_path / rel_build
                    if bdir.is_dir() and not bdir.is_symlink():
                        shutil.rmtree(bdir, ignore_errors=True)
                        reclaimed_build_dirs.append(rel_build)
                rm_cmd = ["git", "worktree", "remove"]
                if args.force:
                    rm_cmd.append("--force")
                rm_cmd.append(str(wt_path))
                rc_wt, _, err_wt = _run_cmd(rm_cmd, cwd=repo)
                removed_wt = rc_wt == 0
                if not removed_wt:
                    note = f"worktree_remove_failed:{err_wt.strip()}"
            if branch:
                br_flag = "-D" if args.force else "-d"
                rc_br, _, err_br = _run_cmd(
                    ["git", "branch", br_flag, branch], cwd=repo
                )
                removed_branch = rc_br == 0
                if not removed_branch and note == "dry_run":
                    note = f"branch_delete_failed:{err_br.strip()}"
            if note == "dry_run":
                note = "cleaned"

        actions.append(
            {
                "run_id": run_id,
                "worktree_path": wt_raw,
                "worktree_exists": exists,
                "worktree_branch": branch,
                "unintegrated_commits": unintegrated_commits,
                "blocked": blocked,
                "reclaimed_build_dirs": reclaimed_build_dirs,
                "removed_worktree": removed_wt,
                "removed_branch": removed_branch,
                "note": note,
            }
        )

    payload: dict[str, Any] = {
        "schema": "x9eval.cleanup.v1",
        "checked_at": _now_iso(),
        "repo": str(repo),
        "apply": bool(args.apply),
        "force": bool(args.force),
        "actions": actions,
    }
    out_path = Path(args.output).expanduser().resolve()
    _write_json(out_path, payload)
    print(
        f"[x9eval cleanup-wave] mode={'APPLY' if args.apply else 'DRY-RUN'} | "
        f"targets={len(actions)} | blocked={sum(1 for a in actions if a['blocked'])} | "
        f"report={out_path}"
    )
    return 0


# ---------------------------------------------------------------------------
# Argument Parser
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="x9eval_ops.py",
        description="x9eval Integrator & Worker Operations CLI (stdlib Python via uv run)",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    # preflight
    p_pre = sub.add_parser(
        "preflight", help="Verify baseline SHA, plans, disjointness, and embargo grade"
    )
    p_pre.add_argument("--repo", required=True, help="Target repository root")
    p_pre.add_argument(
        "--plans", nargs="*", default=[], help="Plan files or plan directories"
    )
    p_pre.add_argument(
        "--no-embargo",
        action="store_true",
        help="Explicitly opt out of COMPILE_EMBARGO",
    )
    p_pre.add_argument("--output", required=True, help="Output JSON report path")
    p_pre.set_defaults(func=cmd_preflight)

    # watch-inbox
    p_watch = sub.add_parser(
        "watch-inbox", help="One-way megaphone waiter for a worker's run inbox"
    )
    p_watch.add_argument(
        "--run-id", default="", help="Tracked run id (defaults to $VIBECRAFTED_RUN_ID)"
    )
    p_watch.add_argument(
        "--until-event",
        action="store_true",
        help="Block until an unacknowledged message lands",
    )
    p_watch.add_argument(
        "--interval",
        type=float,
        default=0.5,
        help="Poll interval seconds (default: 0.5)",
    )
    p_watch.add_argument(
        "--timeout",
        type=float,
        default=0.0,
        help="Optional timeout seconds (0 = unlimited)",
    )
    p_watch.add_argument(
        "--host-pid", type=int, default=0, help="Exit silently if this PID terminates"
    )
    p_watch.add_argument(
        "--state-home", default=None, help="Override ~/.vibecrafted state home"
    )
    p_watch.add_argument(
        "--messages-dir", default=None, help="Override control_plane/messages directory"
    )
    p_watch.add_argument("--output", default="", help="Optional output JSON path")
    p_watch.set_defaults(func=cmd_watch_inbox)

    # warn-worker
    p_warn = sub.add_parser(
        "warn-worker", help="Send 1-strike fair warning (upomnienie) via megaphone"
    )
    p_warn.add_argument("--run-id", required=True, help="Target tracked run id")
    p_warn.add_argument(
        "--reason", required=True, help="Concrete violation or steering reason"
    )
    p_warn.add_argument(
        "--agent", default="", help="Fallback agent name if meta.json is absent"
    )
    p_warn.add_argument(
        "--apply",
        action="store_true",
        help="Actually deliver the warning (default: dry-run)",
    )
    p_warn.add_argument(
        "--allow-resume",
        action="store_true",
        help="Allow resume fallback when worker already exited",
    )
    p_warn.add_argument(
        "--state-home", default=None, help="Override ~/.vibecrafted state home"
    )
    p_warn.add_argument(
        "--runs-dir", default=None, help="Override control_plane/runtime_runs directory"
    )
    p_warn.add_argument(
        "--messages-dir", default=None, help="Override control_plane/messages directory"
    )
    p_warn.add_argument("--output", required=True, help="Output JSON receipt path")
    p_warn.set_defaults(func=cmd_warn_worker)

    # audit-wave
    p_aud = sub.add_parser(
        "audit-wave", help="Audit settled x9eval runs for COMPILE_EMBARGO and quorum"
    )
    p_aud.add_argument(
        "--manifest",
        default="",
        help="Wave manifest JSON produced by x9eval --manifest",
    )
    p_aud.add_argument(
        "--run-ids", nargs="*", default=[], help="Explicit list of run IDs to audit"
    )
    p_aud.add_argument(
        "--base-sha", default="", help="Fallback baseline SHA if not in meta.json"
    )
    p_aud.add_argument(
        "--no-embargo",
        action="store_true",
        help="Skip COMPILE_EMBARGO command scanning",
    )
    p_aud.add_argument(
        "--min-quorum",
        type=int,
        default=3,
        help="Minimum eligible candidates (default: 3)",
    )
    p_aud.add_argument(
        "--min-families",
        type=int,
        default=2,
        help="Minimum distinct model families (default: 2)",
    )
    p_aud.add_argument(
        "--state-home", default=None, help="Override ~/.vibecrafted state home"
    )
    p_aud.add_argument(
        "--runs-dir", default=None, help="Override control_plane/runtime_runs directory"
    )
    p_aud.add_argument(
        "--messages-dir", default=None, help="Override control_plane/messages directory"
    )
    p_aud.add_argument("--output", required=True, help="Output JSON report path")
    p_aud.add_argument(
        "--markdown", default="", help="Optional Markdown summary table output path"
    )
    p_aud.set_defaults(func=cmd_audit_wave)

    # cleanup-wave
    p_cln = sub.add_parser(
        "cleanup-wave",
        help="Inspect or remove settled wave worktrees (dry-run default)",
    )
    p_cln.add_argument("--repo", required=True, help="Parent repository root")
    p_cln.add_argument("--manifest", default="", help="Wave manifest JSON")
    p_cln.add_argument(
        "--run-ids", nargs="*", default=[], help="Explicit list of run IDs"
    )
    p_cln.add_argument(
        "--apply",
        action="store_true",
        help="Execute removals (only after Founder button)",
    )
    p_cln.add_argument(
        "--force",
        action="store_true",
        help="Allow deleting unintegrated wave worktrees/branches",
    )
    p_cln.add_argument(
        "--state-home", default=None, help="Override ~/.vibecrafted state home"
    )
    p_cln.add_argument(
        "--runs-dir", default=None, help="Override control_plane/runtime_runs directory"
    )
    p_cln.add_argument(
        "--output", required=True, help="Output JSON cleanup report path"
    )
    p_cln.set_defaults(func=cmd_cleanup_wave)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
