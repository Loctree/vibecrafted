#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Resolve and launch a config-driven x9run wave."""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import math
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from itertools import pairwise
from pathlib import Path

DEFAULT_CONFIG = Path(__file__).resolve().parents[1] / "config.default.toml"
RUN_CONFIG_NAME = "x9run.toml"
RUN_ID = re.compile(r"\b[a-z]{3,8}-\d{6}-\d{6}-\d{5}\b")
INVALID_AGY_HELIUM_RE = re.compile(r"^gemini-4-helium", re.IGNORECASE)


def _invalid_agy_helium_error(model: str) -> str | None:
    stripped = model.strip()
    if not INVALID_AGY_HELIUM_RE.match(stripped):
        return None
    suffix = stripped[len("gemini-4-helium") :]
    if suffix.startswith("-") and len(suffix) > 1:
        suggested = f"gemini-helium{suffix}"
    elif clean_suffix := suffix.lstrip("-._:/"):
        suggested = f"gemini-helium-{clean_suffix}"
    else:
        suggested = "gemini-helium-<tier>"
    return (
        f"Invalid AGY model '{stripped}': AGY CLI uses '{suggested}' "
        f"(without '-4-'). Check 'agy models'."
    )


NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*")
RETIRED_FLAGS = {
    "--only",
    "--fleets",
    "--claude-only",
    "--codex-only",
    "--agy-only",
    "--c",
    "--o",
    "--g",
    "--claude-agent",
    "--codex-agent",
    "--agy-agent",
    *(f"--{agent}{n}" for agent in "cogx" for n in range(1, 4)),
}


class WaveError(ValueError):
    """The wave cannot proceed."""


@dataclass(frozen=True)
class Slot:
    agent: str
    model: str
    effort: str
    source: str


@dataclass(frozen=True)
class Config:
    path: Path
    sha256: str
    selection: str | None
    skill: str
    embargo: bool
    max_slots: int
    agents: dict[str, list[str]]
    fleets: dict[str, list[str]]


def config_path(explicit: str | None, plan_dir: str | None = None) -> Path:
    """Pick one standalone config file; a run's own file outranks the user's."""
    if explicit is not None and not explicit.strip():
        raise WaveError("--config requires a file path")
    override = (
        explicit
        if explicit is not None
        else (os.environ.get("X9RUN_CONFIG") or os.environ.get("X9EVAL_CONFIG"))
    )
    if override:
        return Path(override).expanduser().resolve()
    if plan_dir:
        run_config = Path(plan_dir).expanduser().resolve() / RUN_CONFIG_NAME
        if run_config.is_file():
            return run_config
    for candidate in (
        Path.home() / ".config/x9run/config.toml",
        Path.home() / ".config/x9run/x9eval.toml",
    ):
        if candidate.exists() or candidate.is_symlink():
            return candidate
    return DEFAULT_CONFIG


def read_table(data: dict, section: str) -> dict:
    table = data.get(section, {})
    if not isinstance(table, dict):
        raise WaveError(f"[{section}] must be a TOML table")
    return table


def read_catalog(data: dict, section: str, key: str) -> dict[str, list[str]]:
    catalog = {}
    for name in read_table(data, section):
        if not NAME.fullmatch(name):
            raise WaveError(f"Invalid name in [{section}]: {name!r}")
        table = read_table(data[section], name)
        entries = table.get(key)
        if (
            not isinstance(entries, list)
            or not entries
            or not all(isinstance(entry, str) and entry.strip() for entry in entries)
        ):
            raise WaveError(
                f"[{section}.{name}].{key} must be a non-empty array of strings"
            )
        catalog[name] = entries
    return catalog


def load_config(path: Path) -> Config:
    try:
        raw = path.read_bytes()
        data = tomllib.loads(raw.decode("utf-8"))
        defaults = read_table(data, "defaults")
        selection = defaults.get("fleets")
        skill = defaults.get("skill", "workflow")
        embargo = defaults.get("embargo", True)
        max_slots = defaults.get("max_slots", 12)
        if "fleets" in defaults and (
            not isinstance(selection, str) or not selection.strip()
        ):
            raise WaveError("[defaults].fleets must be a non-empty comma list")
        if not isinstance(skill, str) or not NAME.fullmatch(skill):
            raise WaveError("[defaults].skill must be a skill name")
        if type(embargo) is not bool:
            raise WaveError("[defaults].embargo must be a boolean")
        if type(max_slots) is not int or max_slots < 1:
            raise WaveError("[defaults].max_slots must be a positive integer")
        agents = read_catalog(data, "agents", "models")
        fleets = read_catalog(data, "fleets", "slots")
        if collisions := agents.keys() & fleets.keys():
            raise WaveError(
                f"Names defined in both [fleets] and [agents]: {', '.join(sorted(collisions))}"
            )
    except (OSError, ValueError) as exc:
        raise WaveError(f"Config {path}: {exc}") from exc
    return Config(
        path,
        hashlib.sha256(raw).hexdigest(),
        selection,
        skill,
        embargo,
        max_slots,
        agents,
        fleets,
    )


def parse_slot(entry: str, source: str) -> Slot:
    parts = [part.strip() for part in entry.split(":")]
    if (
        len(parts) not in (2, 3)
        or not NAME.fullmatch(parts[0])
        or any(
            not part or part.startswith("-") or any(c.isspace() for c in part)
            for part in parts[1:]
        )
    ):
        raise WaveError(f"Expected agent:model[:effort] at {source}")
    if parts[0].lower() == "agy" and (err := _invalid_agy_helium_error(parts[1])):
        raise WaveError(err)
    return Slot(parts[0], parts[1], parts[2] if len(parts) == 3 else "", source)


def resolve_groups(
    config: Config, selection: str, *, force_slots: bool
) -> list[list[Slot]]:
    seen: dict[tuple[str, str, str], str] = {}

    def register(slot: Slot) -> Slot:
        key = (slot.agent, slot.model, slot.effort)
        if key in seen:
            raise WaveError(
                f"Duplicate slot {':'.join(filter(None, key))}: {seen[key]} and {slot.source}"
            )
        seen[key] = slot.source
        if not force_slots and len(seen) > config.max_slots:
            raise WaveError(
                f"Selection exceeds max_slots={config.max_slots}; use --force-slots to override"
            )
        return slot

    def expand(
        entry: str, source: str, ancestors: tuple[str, ...] = ()
    ) -> Iterator[list[Slot]]:
        entry = entry.strip()
        if not entry:
            raise WaveError(f"Empty selection entry at {source}")
        if ":" in entry:
            yield [register(parse_slot(entry, source))]
        elif entry in config.fleets:
            if entry in ancestors:
                raise WaveError(f"Fleet cycle: {' -> '.join((*ancestors, entry))}")
            for index, member in enumerate(config.fleets[entry], 1):
                yield from expand(
                    member,
                    f"{source} -> {entry}.slots[{index}]={member}",
                    (*ancestors, entry),
                )
        elif entry in config.agents:
            yield [
                register(
                    parse_slot(
                        f"{entry}:{model}",
                        f"{source} -> {entry}.models[{index}]={model}",
                    )
                )
                for index, model in enumerate(config.agents[entry], 1)
            ]
        else:
            known = (
                ", ".join(sorted(config.fleets.keys() | config.agents.keys()))
                or "(none)"
            )
            raise WaveError(
                f"Unknown fleet or agent {entry!r} at {source}; known names: {known}"
            )

    return [
        group
        for index, entry in enumerate(selection.split(","), 1)
        for group in expand(entry, f"selection[{index}]={entry.strip()}")
    ]


def capability_providers() -> dict:
    """Read the runtime's provider catalog, or an explicit test fixture."""
    fixture = os.environ.get("X9RUN_CAPABILITIES_FILE") or os.environ.get(
        "X9EVAL_CAPABILITIES_FILE"
    )
    try:
        if fixture:
            payload = json.loads(Path(fixture).expanduser().read_bytes())
        else:
            result = subprocess.run(
                ["vibecrafted", "capabilities", "--json"],
                capture_output=True,
                text=True,
                timeout=30,
                check=True,
            )
            payload = json.loads(result.stdout)
    except subprocess.CalledProcessError as exc:
        raise WaveError(
            f"vibecrafted capabilities --json failed (exit {exc.returncode}): {exc.stderr.strip()}"
        ) from exc
    except (OSError, subprocess.TimeoutExpired, ValueError) as exc:
        raise WaveError(f"Could not read provider capabilities: {exc}") from exc
    providers = payload.get("providers") if isinstance(payload, dict) else None
    if not isinstance(providers, dict):
        raise WaveError("Provider capabilities must contain a providers object")
    return providers


def verify_agents(groups: list[list[Slot]]) -> None:
    providers = capability_providers()
    for agent in dict.fromkeys(slot.agent for group in groups for slot in group):
        if agent not in providers:
            raise WaveError(
                f"Unknown agent {agent!r}; known agents: {', '.join(sorted(providers)) or '(none)'}"
            )
        provider = providers[agent]
        if not isinstance(provider, dict) or provider.get("available") is not True:
            reason = provider.get("reason") if isinstance(provider, dict) else ""
            raise WaveError(
                f"Agent {agent!r} is unavailable" + (f": {reason}" if reason else "")
            )


def nonnegative_seconds(value: str) -> float:
    seconds = float(value)
    if not math.isfinite(seconds) or seconds < 0:
        raise argparse.ArgumentTypeError("expected finite non-negative seconds")
    return seconds


def positive_int(value: str) -> int:
    count = int(value)
    if count < 1:
        raise argparse.ArgumentTypeError("expected a positive integer")
    return count


def parse_args(argv: list[str]) -> tuple[argparse.Namespace, str | None, list[str]]:
    parser = argparse.ArgumentParser(
        prog="x9run wave",
        allow_abbrev=False,
        usage="x9run wave [SELECTION] (--prompt TEXT | --file PATH ... | --plan-dir DIR) [options]",
        description="Launch a configured wave. SELECTION is a comma list of fleet names, agent names, or agent:model[:effort] pins.",
        epilog=(
            "Selections: claude (3), xai (3 mixed), claude,codex,agy (9), "
            "claude,codex,agy,xai or x12 (12), grok:grok-4.7:xhigh (1). "
            "Omit SELECTION to use [defaults].fleets. Unknown runner flags pass "
            "through. Use -- to pass options that overlap with x9run wave."
        ),
    )
    parser.add_argument(
        "-p", "--prompt", action="append", default=[], help="inline task (repeatable)"
    )
    parser.add_argument(
        "-f",
        "--file",
        "--plan",
        action="extend",
        nargs="+",
        default=[],
        help="one or more plan paths",
    )
    parser.add_argument(
        "-d",
        "--plan-dir",
        default=os.environ.get("PLAN_DIR"),
        help="directory of cut-*.md and w1-*.md plans",
    )
    parser.add_argument(
        "-r",
        "-C",
        "--repo",
        "--root",
        default=os.environ.get("REPO"),
        help="target repository path or slug",
    )
    parser.add_argument(
        "-b",
        "--base",
        default=os.environ.get("BASE_SHA"),
        help="baseline ref or SHA (default: target HEAD)",
    )
    parser.add_argument(
        "--skill", help="runner skill (default: SKILL or [defaults].skill)"
    )
    parser.add_argument(
        "--worktree",
        nargs="?",
        const="true",
        default=os.environ.get("WORKTREE", "true"),
        help="isolated worktrees (true/false)",
    )
    parser.add_argument(
        "--manifest",
        default=os.environ.get("MANIFEST_PATH"),
        help="persist wave receipts atomically",
    )
    parser.add_argument(
        "--embargo",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="mark whether the wave uses compile embargo",
    )
    parser.add_argument(
        "--config",
        help="TOML file for this run, ahead of X9RUN_CONFIG, X9EVAL_CONFIG, PLAN_DIR/x9run.toml and the user files in ~/.config/x9run",
    )
    parser.add_argument(
        "--force-slots", action="store_true", help="override the configured max_slots"
    )
    parser.add_argument(
        "--sleep",
        "--delay",
        type=nonnegative_seconds,
        default=os.environ.get("SLEEP_SEC", "3"),
        help="seconds between slots (default: 3)",
    )
    parser.add_argument(
        "--retries",
        type=positive_int,
        default=os.environ.get("RETRIES", "3"),
        help="maximum attempts per slot (default: 3)",
    )
    parser.add_argument(
        "--retry-sleep",
        type=nonnegative_seconds,
        default=os.environ.get("RETRY_SLEEP_SEC", "4"),
        help="seconds between attempts (default: 4)",
    )
    parser.add_argument(
        "-n",
        "--dry-run",
        action="store_true",
        help="show the resolved slot table and runner commands",
    )
    parser.add_argument(
        "--auto-reroute",
        action="store_true",
        help="automatically substitute telemetry-blocked or demoted slots with top-ranked eligible peers",
    )
    parser.add_argument(
        "--ignore-telemetry-blocks",
        action="store_true",
        help="launch even when live/historical telemetry marks a slot blocked",
    )
    parser.add_argument(
        "--telemetry-snapshot",
        default="",
        help="optional telemetry snapshot JSON path (or set X9RUN_TELEMETRY_FILE)",
    )
    args = list(argv)
    selection = args.pop(0) if args and not args[0].startswith("-") else None
    separator = args.index("--") if "--" in args else len(args)
    options, extra = parser.parse_known_args(args[:separator])
    extra.extend(args[separator + 1 :])
    for token in extra:
        flag = token.split("=", 1)[0]
        if flag in RETIRED_FLAGS:
            parser.error(f"{flag} was removed; use SELECTION or --config")
        if (
            flag.startswith("--")
            and len(flag) > 2
            and any(pin.startswith(flag) for pin in ("--model", "--effort"))
        ):
            parser.error(
                f"{flag} is reserved; use agent:model[:effort] in SELECTION or config"
            )
    if not (options.prompt or options.file or options.plan_dir):
        parser.error("provide --prompt, --file, or --plan-dir")
    if any(not prompt for prompt in options.prompt):
        parser.error("--prompt requires non-empty text")
    return options, selection, extra


def resolve_runner(skill: str) -> list[str]:
    if override := os.environ.get("X9_RUNNER"):
        if not (binary := shutil.which(override)):
            raise WaveError(f"X9_RUNNER executable not found: {override}")
        return [binary, skill]
    for name in ("x9run", "vc-workflow", "vibecrafted"):
        if name == "vc-workflow" and skill != "workflow":
            continue
        if binary := shutil.which(name):
            return [binary] if name == "vc-workflow" else [binary, skill]
    raise WaveError(
        "Runner not found: set X9_RUNNER or install x9run, vc-workflow, or vibecrafted"
    )


def resolve_tasks(args: argparse.Namespace) -> list[tuple[str, list[str]]]:
    plan_dir = Path(args.plan_dir).expanduser().resolve() if args.plan_dir else None
    plans = [Path(plan).expanduser() for plan in args.file]
    if plan_dir is not None and not plans:
        plans = [
            path
            for pattern in ("cut-*.md", "w1-*.md")
            for path in sorted(plan_dir.glob(pattern))
        ]
        if not plans and not args.prompt:
            raise WaveError(f"No cut-*.md or w1-*.md plans found in {plan_dir}")
    prompts = [["--prompt", prompt] for prompt in args.prompt]
    if not plans:
        return [("", prompt) for prompt in prompts]
    tasks = []
    for plan in plans:
        if not plan.is_file() and plan_dir is not None:
            plan = plan_dir / plan
        if not plan.is_file():
            raise WaveError(f"Plan file not found: {plan}")
        path = str(plan.resolve())
        tasks.append(
            (path, ["--file", path, *[item for prompt in prompts for item in prompt]])
        )
    return tasks


def git_value(*args: str) -> str:
    result = subprocess.run(["git", *args], capture_output=True, text=True, check=False)
    return result.stdout.strip() if result.returncode == 0 else ""


def resolve_target(args: argparse.Namespace) -> tuple[str, str]:
    repo = args.repo or git_value("rev-parse", "--show-toplevel") or str(Path.cwd())
    base = args.base or ""
    path = Path(repo).expanduser()
    if path.is_dir():
        repo = str(path.resolve())
        if not base:
            base = git_value("-C", repo, "rev-parse", "HEAD")
    return repo, base


def write_manifest(path: Path, payload: dict) -> None:
    """Publish a complete manifest with the last observed slot before continuing."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, delete=False
        ) as handle:
            temp_path = Path(handle.name)
            json.dump(payload, handle, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, path)
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)


def launch_receipt(slot: Slot, plan: str, output: str, rc: int) -> dict:
    entry = {
        "run_id": "",
        "worktree": "",
        "report": "",
        "transcript": "",
        "agent": slot.agent,
        "model": slot.model,
        "effort": slot.effort,
        "plan_file": plan,
        "launch_rc": rc,
        "launched_at": datetime.now(UTC).isoformat(),
    }
    decoder = json.JSONDecoder()
    for match in re.finditer(r"(?m)^\s*\{", output):
        try:
            parsed, _ = decoder.raw_decode(output, match.end() - 1)
        except ValueError:
            continue
        command = parsed.get("command") or parsed.get("dispatch_command") or []
        fields = {
            "run_id": parsed.get("run_id"),
            "worktree": parsed.get("worktree_path") or parsed.get("root"),
            "report": parsed.get("report"),
            "transcript": parsed.get("transcript"),
        }
        if isinstance(command, list):
            for flag, key in (
                ("--run-id", "run_id"),
                ("--root", "worktree"),
                ("--report", "report"),
                ("--transcript", "transcript"),
            ):
                for token, value in pairwise(command):
                    if token == flag and not fields[key]:
                        fields[key] = value
        if fields["run_id"]:
            entry.update({key: str(value or "") for key, value in fields.items()})
            break
    if not entry["run_id"] and (match := RUN_ID.search(output)):
        entry["run_id"] = match[0]
    return entry


def launch(
    command: list[str],
    args: argparse.Namespace,
    slot: Slot,
    plan: str,
    *,
    capture: bool,
) -> tuple[int, dict | None, str]:
    receipt = None
    output = ""
    for attempt in range(1, args.retries + 1):
        if capture:
            result = subprocess.run(
                command,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                errors="replace",
                check=False,
            )
            output = result.stdout
            receipt = launch_receipt(slot, plan, output, result.returncode)
        else:
            result = subprocess.run(command, check=False)
        # A run ID means the runtime already allocated a run even if it
        # returned non-zero. Keep that receipt and avoid launching it twice.
        if result.returncode == 0 or (receipt and receipt["run_id"]):
            return result.returncode, receipt, output
        if attempt < args.retries:
            print_runner_output(output)
            print(
                f"[warn] Runner exited {result.returncode} (attempt {attempt}/{args.retries}); retrying in {args.retry_sleep:g}s",
                file=sys.stderr,
            )
            time.sleep(args.retry_sleep)
    return result.returncode, receipt, output


def print_runner_output(output: str) -> None:
    if output:
        print(output, end="" if output.endswith("\n") else "\n", flush=True)


def _load_ops_engine():
    ops_path = Path(__file__).resolve().with_name("x9run_ops.py")
    spec = importlib.util.spec_from_file_location("x9run_ops_wave", ops_path)
    if spec is None or spec.loader is None:
        raise WaveError(f"Could not load telemetry engine: {ops_path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def apply_telemetry_policy(
    groups: list[list[Slot]],
    *,
    config: Config,
    selection: str,
    repo: str,
    args: argparse.Namespace,
) -> tuple[list[list[Slot]], dict, dict[tuple[str, str, str], dict]]:
    ops = _load_ops_engine()
    slot_dicts = [
        {
            "agent": slot.agent,
            "model": slot.model,
            "effort": slot.effort,
            "source": slot.source,
        }
        for group in groups
        for slot in group
    ]
    decision = ops.evaluate_model_routing(
        selection=selection,
        slots=slot_dicts,
        config_path=str(config.path),
        repo=repo,
        telemetry_snapshot=args.telemetry_snapshot or None,
    )
    by_key = {
        (r["agent"], r["model"], r["effort"]): r for r in decision.get("slots") or []
    }

    if args.auto_reroute:
        rerouted_groups: list[list[Slot]] = []
        for group in groups:
            new_group: list[Slot] = []
            for slot in group:
                row = by_key.get((slot.agent, slot.model, slot.effort))
                repl = row.get("replacement") if row else None
                if row and row["status"] in {"blocked", "demoted"} and repl:
                    if repl["agent"].strip().lower() == "agy" and (
                        err := _invalid_agy_helium_error(repl["model"])
                    ):
                        raise WaveError(err)
                    new_slot = Slot(
                        repl["agent"],
                        repl["model"],
                        repl["effort"],
                        f"{slot.source} [rerouted:{row['status']}->{repl['slot']}]",
                    )
                    print(
                        f"[telemetry] Rerouted {row['slot']} ({row['status']}: {'; '.join(row['reasons'])}) -> {repl['slot']}",
                        file=sys.stderr,
                    )
                    by_key[(new_slot.agent, new_slot.model, new_slot.effort)] = {
                        **repl,
                        "status": "eligible",
                        "telemetry_state": "verified",
                    }
                    new_group.append(new_slot)
                else:
                    new_group.append(slot)
            rerouted_groups.append(new_group)
        groups = rerouted_groups
        verify_agents(groups)

    for group in groups:
        for slot in group:
            if slot.agent.strip().lower() == "agy" and (
                err := _invalid_agy_helium_error(slot.model)
            ):
                raise WaveError(err)

    remaining_blocked: list[str] = []
    for group in groups:
        for slot in group:
            row = by_key.get((slot.agent, slot.model, slot.effort))
            if not row:
                continue
            if row["status"] == "blocked":
                repl_hint = (
                    f" -> {row['replacement']['slot']}"
                    if row.get("replacement")
                    else ""
                )
                remaining_blocked.append(
                    f"{row['slot']} ({'; '.join(row['reasons'])}{repl_hint})"
                )
            elif row["status"] == "demoted":
                repl_hint = (
                    f" (recommended: {row['replacement']['slot']})"
                    if row.get("replacement")
                    else ""
                )
                print(
                    f"[warn] Telemetry demoted {row['slot']}: {'; '.join(row['reasons'])}{repl_hint}",
                    file=sys.stderr,
                )

    if remaining_blocked:
        if args.ignore_telemetry_blocks:
            print(
                f"[warn] Launching despite telemetry-blocked slot(s): {', '.join(remaining_blocked)}",
                file=sys.stderr,
            )
        else:
            raise WaveError(
                "Telemetry policy blocked slot(s): "
                + ", ".join(remaining_blocked)
                + ". Pass --auto-reroute to substitute telemetry-verified peers, update config, or pass --ignore-telemetry-blocks."
            )

    policy_summary = {
        "schema": decision["schema"],
        "ready": len(remaining_blocked) == 0,
        "auto_reroute": bool(args.auto_reroute),
        "ignore_telemetry_blocks": bool(args.ignore_telemetry_blocks),
        "blocked_slots": decision["blocked_slots"],
        "demoted_slots": decision["demoted_slots"],
        "recommended_selection": decision["recommended_selection"],
        "evidence_sources": decision["evidence_sources"],
        "slots": decision["slots"],
    }
    return groups, policy_summary, by_key


def run_wave(args: argparse.Namespace, selection: str | None, extra: list[str]) -> int:
    config = load_config(config_path(args.config, args.plan_dir))
    selection = config.selection if selection is None else selection
    if selection is None:
        raise WaveError(
            f"Config {config.path}: set [defaults].fleets or pass SELECTION"
        )
    groups = resolve_groups(config, selection, force_slots=args.force_slots)
    skill = args.skill or os.environ.get("SKILL") or config.skill
    if not NAME.fullmatch(skill):
        raise WaveError("Expected a skill name")
    embargo = config.embargo if args.embargo is None else args.embargo
    tasks = resolve_tasks(args)
    repo, base = resolve_target(args)
    verify_agents(groups)
    groups, telemetry_policy, slot_telemetry = apply_telemetry_policy(
        groups, config=config, selection=selection, repo=repo, args=args
    )
    runner = resolve_runner(skill)
    common = ["--repo", repo]
    if base:
        common.extend(["--base", base])
    if args.worktree:
        common.extend(["--worktree", args.worktree])
    manifest = Path(args.manifest).expanduser().resolve() if args.manifest else None
    if manifest is not None and (
        manifest == config.path.resolve()
        or any(plan and manifest == Path(plan) for plan, _ in tasks)
    ):
        raise WaveError("--manifest must not overwrite the config or a plan file")
    receipts = []
    payload = {
        "schema": "x9eval.wave-manifest.v1",
        "created_at": datetime.now(UTC).isoformat(),
        "repo": repo,
        "base_sha": base,
        "skill": skill,
        "embargo": embargo,
        "config": {"path": str(config.path), "sha256": config.sha256},
        "slots": [
            {"agent": slot.agent, "model": slot.model, "effort": slot.effort}
            for group in groups
            for slot in group
        ],
        "telemetry_policy": telemetry_policy,
        "dry_run": args.dry_run,
        "finalized": False,
        "runs": receipts,
    }
    if manifest is not None:
        write_manifest(manifest, payload)
        if "--json" not in extra:
            extra = [*extra, "--json"]
    if args.dry_run:
        print(f"Config: {config.path}")
        print("AGENT\tMODEL\tEFFORT\tSOURCE ENTRY")
        for group in groups:
            for slot in group:
                row = slot_telemetry.get((slot.agent, slot.model, slot.effort))
                if not row or row.get("telemetry_state") == "unverified":
                    model_col = f"{slot.model} (unverified)"
                    effort_col = f"{slot.effort or '(default)'} (unverified)"
                else:
                    model_col = f"{slot.model} ({row['status']}:{row['score']})"
                    effort_col = slot.effort or "(default)"
                print(f"{slot.agent}\t{model_col}\t{effort_col}\t{slot.source}")

    remaining = sum(map(len, groups)) * len(tasks)
    rc = 0
    for group in groups:
        for plan, task_args in tasks:
            for slot in group:
                command = [*runner, slot.agent, "--model", slot.model]
                if slot.effort:
                    command.extend(["--effort", slot.effort])
                command.extend([*common, *task_args, *extra])
                if args.dry_run:
                    print(f"[dry-run] {shlex.join(command)}")
                    rc = 0
                    receipt = launch_receipt(slot, plan, "", rc) if manifest else None
                    output = ""
                else:
                    rc, receipt, output = launch(
                        command, args, slot, plan, capture=manifest is not None
                    )
                if manifest is not None and receipt is not None:
                    receipts.append(receipt)
                    write_manifest(manifest, payload)
                print_runner_output(output)
                if rc:
                    print(
                        f"[error] Launch failed for {slot.agent}/{slot.model} (exit {rc})",
                        file=sys.stderr,
                    )
                    return rc if rc > 0 else 128 - rc
                remaining -= 1
                if remaining and args.sleep and not args.dry_run:
                    time.sleep(args.sleep)
    if manifest is not None:
        payload["finalized"] = True
        write_manifest(manifest, payload)
        print(f"[x9eval] Wave manifest written: {manifest} ({len(receipts)} run(s))")
    return 0


def main(argv: list[str] | None = None) -> int:
    try:
        return run_wave(*parse_args(sys.argv[1:] if argv is None else list(argv)))
    except (OSError, WaveError, RecursionError) as exc:
        print(f"[error] {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
