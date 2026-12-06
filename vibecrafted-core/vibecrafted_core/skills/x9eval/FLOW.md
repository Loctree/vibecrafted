---
title: x9eval Flow
kind: workflow_flowchart
skill: x9eval
version: 1.0.0
description: "Mermaid flowchart, CLI routes, escalation edges, and session artifact paths for x9eval."
---

# `x9eval` Flow

## Flow

```mermaid
flowchart TD
    A[Operator: /x9eval or x9eval] --> B[Preflight: x9eval_ops.py preflight]
    B --> C[Launch 3x3 Divergent Wave: 3x Claude + 3x Codex + 3x AGY]
    C --> D[Workers write atomic cuts under COMPILE_EMBARGO]
    D --> E[Collect quorum >=3 clean across >=2 families]
    E --> F[Designated Integrator composes candidate cuts + runs gates]
    F --> G[Optional Blind Domain / Routing Grading Sheet via atlas_gen.py]
    G --> H[Report & Founder Handoff]
```

## Routes

| Entry                                  | Args                                               | Produces                                      | Exit            |
| -------------------------------------- | -------------------------------------------------- | --------------------------------------------- | --------------- |
| `x9eval route [selection]`             | `--repo`, `--config`, `--json`                     | telemetry-scored slot ranking & replacements  | `0` when ready  |
| `x9eval <brief>`                       | `--auto-reroute`, `--only`, `--c1..--g3`, `--repo` | 9-model candidate worktrees and wave manifest | `0` on dispatch |
| `x9eval_ops.py preflight`              | manifest / brief paths                             | validation report (`errors: 0` gate)          | `0` when clean  |
| `atlas_gen.py render-eval <spec.json>` | `--out <dir>`                                      | offline HTML blind grading sheet + markdown   | `0` on render   |

### Escalation edges

- TOML-configured multi-tier fleets with Phase 0.5 HTML Decision Atlas gate -> `x9run`
- Post-wave falsification against written specs -> `vibecrafted audit <agent>`
- Single-axis convergence after divergent cuts -> `vibecrafted polarize <agent>`

### Session artifacts

- Artifact root: `$VIBECRAFTED_HOME/artifacts/<org>/<repo>/<YYYY_MMDD>/`
- Outputs: `wave_manifest.json`, per-slot reports, and optional blind HTML grading sheet
