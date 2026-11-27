# x9eval — Divergent Fleet & Integrator Skill

`x9eval` runs a configurable fleet wave with one Designated Integrator under
`COMPILE_EMBARGO`. The default wave has three Claude, three Codex and three AGY
slots. The x9run (Vibecrafted) installer projects the skill into agent-native
skill directories and publishes `x9eval` via its standard PATH launcher.

## Select a wave

```text
x9eval [SELECTION] (--prompt TEXT | --file PATH ... | --plan-dir DIR) [options]
```

| Selection                       | Resolved slots with the shipped config |
| ------------------------------- | -------------------------------------- |
| Omitted or `claude,codex,agy`   | Nine slots                             |
| `claude`                        | Three configured Claude models         |
| `xai`                           | One Grok and two Cursor slots          |
| `claude,codex,agy,xai` or `x12` | Twelve slots                           |
| `grok:grok-4.7:xhigh`           | One Grok slot with an effort pin       |

The first argument can be a comma-separated mix of these forms. Multiple plans
or prompts each receive the selected slots. Use `--dry-run` to print the config
path, resolved table and runner commands without starting slots. The runtime
checks that every selected agent is available before starting the wave. Models
and efforts are marked `unverified` in the preview. The runner validates them
when each slot starts.

## Configure fleets

The first configured source wins. Use `--config PATH`, `X9EVAL_CONFIG`,
`~/.config/x9run/x9eval.toml` or the shipped
[config.default.toml](config.default.toml), in that order. Explicit paths must
be readable. Files stand alone. Copy the default to your user config to retain
its fleets plus your additions. The installer owns the skill directory.

- `[defaults]` sets the default `fleets` selection, runner `skill`, boolean
  `embargo` and positive `max_slots`. `--force-slots` overrides the slot limit.
- `[agents.NAME].models` is a list of `model[:effort]` strings. A bare agent
  name expands every model in order.
- `[fleets.NAME].slots` is a list of fleet names, configured agent names or
  `agent:model[:effort]` pins. Compositions expand in order. Repeated slots,
  cycles, unknown names and names declared in both tables fail before launch.

For example, add this to your user config and select `frontier` on the CLI:

```toml
[fleets.frontier]
slots = ["claude:claude-fable-5-3", "cursor:grok-4.8:xhigh", "omp:muse-wonder-2:high"]
```

Existing scripts using `--only` can move their selection to the first
argument. Move model overrides into TOML or explicit selection pins. The
runner is `X9_RUNNER`, then `x9run`, then `vc-workflow` for workflow, then
`vibecrafted`. Use `--` before runner options that overlap with the launcher.

`--manifest PATH` publishes an atomic snapshot after each slot outcome.
`audit-wave` can read the snapshots even when the wave stops early. Use a
distinct manifest path for each wave. Dry-run manifests contain planned slots
with empty run IDs. Use `--sleep`, `--retries` and `--retry-sleep` to pace
launches, and `--no-embargo` to mark an authorized non-embargo wave.

## Quick Start

```bash
# 1. Preflight check before launching a wave
uv run ~/.agents/skills/x9eval/scripts/x9eval_ops.py preflight \
  --repo /path/to/repo \
  --plans /path/to/plans/band-1/briefs/w1-01.md \
  --output /tmp/x9eval-preflight.json

# 2. Launch a 9-model wave pinned to HEAD with structured manifest output
x9eval --file /path/to/plans/band-1/briefs/w1-01.md \
  --repo /path/to/repo \
  --manifest /tmp/wave1_manifest.json

# 3. Worker turn-0 one-way megaphone watcher (background task inside worker)
uv run ~/.agents/skills/x9eval/scripts/x9eval_ops.py watch-inbox \
  --run-id "$VIBECRAFTED_RUN_ID" --until-event

# 4. Integrator 1-strike fair warning ("upomnienie") over control-plane megaphone
uv run ~/.agents/skills/x9eval/scripts/x9eval_ops.py warn-worker \
  --run-id <RUN_ID> \
  --reason "Minor embargo slip: avoid compiler probes." \
  --output /tmp/warn.json --apply

# 5. W2 embargo & quorum audit (writes JSON + Markdown table)
uv run ~/.agents/skills/x9eval/scripts/x9eval_ops.py audit-wave \
  --manifest /tmp/wave1_manifest.json \
  --output /tmp/w2_audit.json \
  --markdown /tmp/w2_audit.md

# 6. Post-handoff cleanup preview (dry-run by default; --apply only on Founder button)
uv run ~/.agents/skills/x9eval/scripts/x9eval_ops.py cleanup-wave \
  --repo /path/to/repo \
  --manifest /tmp/wave1_manifest.json \
  --output /tmp/cleanup.json
```

## Components

- `SKILL.md` — Concise operational contract (<12 KB) for interactive `/x9eval` sessions.
- `scripts/x9eval` — Canonical Python launcher. Run it directly with `uv run --script scripts/x9eval` from the skill directory.
- `scripts/x9eval_ops.py` — Stdlib-only Python 3.11+ CLI helper (`preflight`, `watch-inbox`, `warn-worker`, `audit-wave`, `cleanup-wave`).
- `references/` — Deep protocols for `COMPILE_EMBARGO`, cold-eyes `vc-scaffold`, and megaphone steering / adaptive quorum.
- `examples/screenscribe-3x9-wave.md` — Real production receipt from the 27-worktree `screenscribe` integration wave.
- `tests/` — Pytest coverage for the ops helper and launcher, with fixture capabilities and a stub runner.

_𝚅𝚒𝚋𝚎𝚌𝚛𝚊𝚏𝚝𝚎𝚍. with AI Agents by Vetcoders (c)2024-2026 LibraxisAI_
