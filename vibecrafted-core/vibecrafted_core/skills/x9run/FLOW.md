---
title: x9run Flow
kind: workflow_flowchart
skill: x9run
version: 1.0.0
description: "Mermaid flowchart, CLI routes, escalation edges, and session artifact paths for x9run."
---

# `x9run` Flow

## Flow

```mermaid
flowchart TD
    A[Operator: /x9run or x9run wave] --> B[Phase 0: Extraction Scouts with loctree-mcp]
    B --> C[Phase 0.5: Visual Offline HTML Decision Atlas Founder Gate]
    C --> D{Founder sign-off?}
    D -->|revisions| C
    D -->|approved| E[Phase 1 & 1.5: Conceptual Specs + 3 All-Bands Professors]
    E --> F[Phase 2: 2-Wave Atomic Cuts under COMPILE_EMBARGO]
    F --> G[Phase 3: Designated Integrator Composition + Gates]
    G --> H[Signed Verification & One-Step Founder Handoff]
```

## Routes

| Entry                                  | Args                                            | Produces                                        | Exit            |
| -------------------------------------- | ----------------------------------------------- | ----------------------------------------------- | --------------- |
| `x9run route --tier <tier>`            | `--repo`, `--config`, `--json`                  | telemetry-scored slot ranking & replacements    | `0` when ready  |
| `x9run wave <fleet-or-tier>`           | `--auto-reroute`, `--skill`, `--file`, `--repo` | wave manifest, candidate worktrees, atomic cuts | `0` on dispatch |
| `x9run atlas render-atlas <spec.json>` | `--out <dir>`                                   | offline HTML Decision Atlas + markdown mirror   | `0` on render   |
| `x9run atlas render-eval <spec.json>`  | `--out <dir>`                                   | offline HTML blind grading sheet + markdown     | `0` on render   |

### Escalation edges

- Classic 3x3 fixed 9-model wave or Blind Domain / Routing Eval -> `x9eval`
- Post-composition falsification of the landed plan -> `vibecrafted audit <agent>`
- Visual polish / system coherence pass -> `vibecrafted decorate <agent>`

### Session artifacts

- Artifact root: `$VIBECRAFTED_HOME/artifacts/<org>/<repo>/<YYYY_MMDD>/<wave>/`
- Atlas & specs: `EXTRACTION_ATLAS.html`, `specs/concept-band-<N>.md`, `scaffolds/professor_sessions.json`
- Manifests & reports: `wave_manifest.json`, `briefs/`, and per-run transcripts/meta under `$VIBECRAFTED_HOME/control_plane/runtime_runs/`
