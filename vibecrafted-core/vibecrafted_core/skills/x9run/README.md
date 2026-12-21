# x9run — Config-Driven Multi-Wave & HTML-Gated Pipeline Skill

`x9run` orchestrates TOML-configured divergent fleet waves (`x9run wave`), an offline Centrala Editable Canvas Decision Atlas & Eval Grading Sheet engine (`x9run atlas`), and W0–W4 wave operations (`scripts/x9run_ops.py`) with one Designated Integrator under `COMPILE_EMBARGO`.

For the classic fixed 3×3 (`3x Claude + 3x Codex + 3x AGY`) wave launcher and Blind Domain / Multi-Tier Routing Evals, use `/x9eval`.

## Launch a configured wave

```text
x9run wave [SELECTION] (--prompt TEXT | --file PATH ... | --plan-dir DIR) [options]
```

| Selection                       | Resolved slots with shipped `config.default.toml` |
| ------------------------------- | ------------------------------------------------- |
| Omitted or `claude,codex,agy`   | Nine slots                                        |
| `claude`                        | Three configured Claude models                    |
| `xai`                           | One Grok and two Cursor slots                     |
| `claude,codex,agy,xai` or `x12` | Twelve slots                                      |
| `grok:grok-4.7:xhigh`           | One Grok slot with an effort pin                  |

Config priority (first existing standalone file wins, no merging):

1. `--config PATH`
2. `X9RUN_CONFIG`
3. `X9EVAL_CONFIG`
4. `x9run.toml` inside `--plan-dir` (the run's own file)
5. `~/.config/x9run/config.toml`
6. `~/.config/x9run/x9eval.toml` (backward-compatible user fleet file)
7. Shipped [config.default.toml](config.default.toml)

The files under `~/.config/x9run/` are the user's default fleets, shared by every
run on the machine. An agent that needs other settings never edits them: it copies
what it needs into `x9run.toml` beside its plans (or passes `--config PATH`), so two
runs with different settings cannot overwrite each other. With `--manifest`, the
wave records the path and SHA-256 of the config it used and the resolved slots.

Define custom tiers (`student`, `absolwent`, `magister`, `doktor`, `profesor`, `frontier`, etc.) under `[fleets.<name>].slots` without changing code. **Routing policy follows telemetry, not static model dogma:** inspect live + historical slot scores with `x9run route --tier <tier>`, use `--dry-run` to inspect telemetry verification, and pass `--auto-reroute` to substitute blocked or demoted slots automatically before launch.

## Offline HTML Decision Atlas & Eval Grading Engine

```bash
# Starter JSON
x9run atlas init-atlas --output /path/to/atlas.json

# Render Phase 0.5 Decision Atlas (Centrala light/dark, 0 CDN, node --check)
x9run atlas render-atlas --input /path/to/atlas.json \
  --output /path/to/EXTRACTION_ATLAS.html --markdown /path/to/EXTRACTION_ATLAS.md

# Render Blind Eval Grading Sheet (offline LaTeX->HTML, <5/5 filter)
x9run atlas render-eval --input /path/to/eval.json \
  --output /path/to/GRADING_SHEET.html --markdown /path/to/GRADING_SHEET.md

# Validate offline HTML
x9run atlas validate --html /path/to/EXTRACTION_ATLAS.html

# Deliver per HTML Delivery Contract (browser focus + x9say + delivery inbox ch 10)
x9run atlas deliver --html /path/to/EXTRACTION_ATLAS.html --markdown /path/to/EXTRACTION_ATLAS.md \
  --summary "Atlas decyzji gotowy" --open --say --pin-founder --provider <P> --session <S>
```

## Wave Operations (`scripts/x9run_ops.py`)

```bash
uv run ~/.agents/skills/x9run/scripts/x9run_ops.py route --tier profesor --repo <repo> --json
uv run ~/.agents/skills/x9run/scripts/x9run_ops.py preflight --repo <repo> --plans <dir> --selection magister --strict-telemetry --output /tmp/preflight.json
uv run ~/.agents/skills/x9run/scripts/x9run_ops.py watch-inbox --run-id "$VIBECRAFTED_RUN_ID" --until-event --timeout 1800 </dev/null
uv run ~/.agents/skills/x9run/scripts/x9run_ops.py warn-worker --run-id <RUN_ID> --reason "<reason>" --output /tmp/warn.json --apply
uv run ~/.agents/skills/x9run/scripts/x9run_ops.py audit-wave --manifest /tmp/wave.json --output /tmp/audit.json --markdown /tmp/audit.md
uv run ~/.agents/skills/x9run/scripts/x9run_ops.py cleanup-wave --repo <repo> --manifest /tmp/wave.json --output /tmp/cleanup.json
```

## Components

- `SKILL.md` — Concise operational contract (<12 KB) for `/x9run`.
- `config.default.toml` — Shipped default TOML fleet catalog.
- `scripts/x9run_wave.py` — TOML wave launcher (`x9run wave`).
- `scripts/x9run_ops.py` — Integrator & worker ops CLI (`route`, `preflight`, `watch-inbox`, `warn-worker`, `audit-wave`, `cleanup-wave`).
- `scripts/atlas_gen.py` — Shared stdlib-only offline HTML engine (`x9run atlas`, also backing `/x9eval` `render-eval`).
- `templates/` — Centrala Editable Canvas HTML base template (`atlas-centrala.base.html`) and JSON schemas.
- `references/` — Deep protocols for Phase 0.5 HTML Gate, Conceptual Specs & Warm Professor Resume, 2-Wave Atomic Cuts, Blind Eval Grading, `COMPILE_EMBARGO`, Megaphone Steering, and Outsourced Integration.
- `examples/` & `tests/` — Worked examples and full test coverage.

_𝚅𝚒𝚋𝚎𝚌𝚛𝚊𝚏𝚝𝚎𝚍. with AI Agents by Vetcoders (c)2024-2026 LibraxisAI_
