# x9eval — Classic 9-Model Wave & Blind Evaluation Skill

`x9eval` provides two focused surfaces:

1. **Classic 9-Model Divergent Coding Wave (`3× Claude + 3× Codex + 3× AGY`)** with one Designated Integrator under `COMPILE_EMBARGO`, using the classic pre-27.11 CLI flags (`--only`, `--claude-only`, `--codex-only`, `--agy-only`, `--c1..--c3`, `--o1..--o3`, `--g1..--g3`, env overrides `C/O/G/C1..G3`).
2. **Blind Domain / Multi-Tier Routing Eval** with zero-leakage hygiene and offline interactive HTML Grading Sheets via the shared `atlas_gen.py render-eval` engine (Centrala Editable Canvas with `[data-editable]` field controls, OS light/dark auto-theme, offline LaTeX→HTML, zero CDN, `<5/5` filter, `Kopiuj werdykt`).

For TOML-configured multi-tier fleets (`student`, `absolwent`, `magister`, `doktor`, `profesor`, `x12`, `xai`) and Phase 0.5 HTML Decision Atlases, use `/x9run` (`x9run wave` / `x9run atlas`).

## Classic 3×3 Quick Start

```bash
# 1. Telemetry route & preflight check before launching a wave
x9eval route x9 --repo /path/to/repo
uv run ~/.agents/skills/x9eval/scripts/x9eval_ops.py preflight \
  --repo /path/to/repo \
  --plans /path/to/plans/band-1/briefs/w1-01.md \
  --selection claude,codex,agy --strict-telemetry \
  --output /tmp/x9eval-preflight.json

# 2. Launch a classic 9-model wave (telemetry-gated; --auto-reroute swaps blocked/demoted slots)
x9eval --auto-reroute --file /path/to/plans/band-1/briefs/w1-01.md \
  --repo /path/to/repo \
  --manifest /tmp/wave1_manifest.json

# 3. Subset or model override (classic flags)
x9eval --only claude,codex --c1 claude-opus-5-5 --prompt "Audit module" --dry-run

# 4. Render an offline Blind Eval Grading Sheet
uv run ~/.agents/skills/x9eval/scripts/atlas_gen.py render-eval \
  --input /path/to/eval-results.json \
  --output /path/to/GRADING_SHEET.html \
  --markdown /path/to/GRADING_SHEET.md

# 5. W2 embargo & quorum audit
uv run ~/.agents/skills/x9eval/scripts/x9eval_ops.py audit-wave \
  --manifest /tmp/wave1_manifest.json \
  --output /tmp/w2_audit.json \
  --markdown /tmp/w2_audit.md
```

## Components

- `SKILL.md` — Concise operational contract (<12 KB) for `/x9eval`.
- `scripts/x9eval` — Classic 3×3 wave launcher (stdlib Python 3.11+, cross-platform, full classic CLI/env surface).
- `scripts/x9eval_ops.py` — Stdlib-only Python 3.11+ CLI helper (`route`, `preflight`, `watch-inbox`, `warn-worker`, `audit-wave`, `cleanup-wave`).
- `scripts/atlas_gen.py` — Thin shim to the shared `x9run/scripts/atlas_gen.py` offline HTML engine (`render-eval`, `validate`, `deliver`).
- `references/` — Protocols for `COMPILE_EMBARGO`, cold-eyes `vc-scaffold`, megaphone steering / adaptive quorum, outsourced integration, and blind eval grading sheets.
- `examples/` & `tests/` — Worked examples and test coverage.

_𝚅𝚒𝚋𝚎𝚌𝚛𝚊𝚏𝚝𝚎𝚍. with AI Agents by Vetcoders (c)2024-2026 LibraxisAI_
