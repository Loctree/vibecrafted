---
name: x9run
description: >
  Orchestrates config-driven multi-tier divergent engineering waves (TOML fleets:
  student..profesor, x3/x6/x9/x12, xai, custom pins) with a mandatory Phase 0.5
  Visual Offline HTML Decision Atlas approval gate, high-level conceptual specs,
  warm-session resumed cold-eyes Professors, coarse atomic cuts (zero winner-takes-all
  W2), deliberate 2-wave scheduling, COMPILE_EMBARGO, and one-way megaphone steering.
  Use for "/x9run", "x9run wave", "extraction atlas", "atlas ekstrakcji", "html gate",
  "configurable fleet wave", "2-wave atomic cuts", or multi-band architecture delivery.
metadata:
  version: "1.0.0"
  family: "x9run"
  loctree_value: "primary repo map for structural/literal repository work"
  aicx_value: "intent, session, and decision-context retrieval"
  dogfooding: "required for repo-impacting work"
---

<!-- fleet-imperative: v3 -->

> **Invocation for `x9run` (Meta / Multi-Stage Fleet Orchestration skill)**
>
> | Path            | Literal                                                                      | Notes                                                                                                          |
> | --------------- | ---------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------- |
> | Interactive     | `/x9run` (load `~/.agents/skills/x9run/SKILL.md`)                            | Current agent acts as Conductor / Integrator. Never invent a fake `vibecrafted x9run <agent>` worker.          |
> | Wave Launcher   | `x9run wave [SELECTION] [--auto-reroute] --file <plan.md> --manifest <json>` | TOML fleets gated by live + historical telemetry (`x3`/`x6`/`x9`/`x12`/`xai`/tiers).                           |
> | Telemetry Route | `x9run route --tier <tier> [--json]`                                         | Also `uv run ~/.agents/skills/x9run/scripts/x9run_ops.py route <selection>` (telemetry rank & gate).           |
> | HTML Engine     | `x9run atlas <init-atlas\|render-atlas\|render-eval\|validate\|deliver>`     | Also `uv run ~/.agents/skills/x9run/scripts/atlas_gen.py ...`. 0 CDN; Centrala Editable Canvas (Atlas + Eval). |
> | Wave Ops        | `uv run ~/.agents/skills/x9run/scripts/x9run_ops.py <subcommand>`            | `route`, `preflight`, `watch-inbox`, `warn-worker`, `audit-wave`, `cleanup-wave`.                              |
>
> Classic fixed 3×3 9-model waves & Blind Domain Evals live in `/x9eval`. Reference: [Delegation Matrix](../DELEGATION_MATRIX.md).

<!-- /fleet-imperative -->

# x9run — Config-Driven Multi-Wave & HTML-Gated Pipeline

Turns large legacy ports, multi-band rewrites, and complex product cuts into **approval-gated, zero-winner-takes-all, atomic-cut deliveries** on one verified integration branch.

## Gate 0 — Scope & Orientation (MANDATORY)

- **Decline waves for small tasks:** If the change touches ~1–3 files with no contested seams and finishes inline in **<= 10 min**, skip `x9run` and route to direct delivery, `vc-justdo`, or `vc-delegate`.
- **Fresh orientation:** Load `vc-init` evidence (`vc-git`, `loctree-mcp`/`loct`, `aicx intents`/`search`) before writing specs. Keep any legacy donor repo strictly **READ-ONLY** and check Upstream Freshness.
- **Select the global integration tip:** Run `vc-git worktrees triage <repo> --target <local-trunk> --json` per repo, identify the active integration branch from triage, Git ancestry, and ownership evidence (or verified trunk if it is the tip), record branch + full SHA in the atlas and W0, and resolve conflicts before dispatch.

## Telemetry-First Model Routing & TOML Config

**Routing follows telemetry — never static model dogma.** Never hardcode pet models or retired aliases; TOML tiers (`student`, `absolwent`, `magister`, `doktor`, `profesor`, `x3`, `x6`, `x9`, `x12`, `xai`) are candidate catalogs gated by live quota windows, `runtime_runs` completion, `audit-wave` W2 survival, and Blind Eval scores:

```bash
x9run route --tier profesor --repo /path/to/repo
x9run wave [SELECTION] [--auto-reroute] (--prompt TEXT | --file PATH ... | --plan-dir DIR) [options]
```

Quota-exhausted or locked slots are **blocked** before spawning worktrees (`--auto-reroute` substitutes the highest-ranked eligible peer); low-completion or chronic embargo-violating models are **demoted**. Config priority (standalone file, no merging): `--config PATH` → `X9RUN_CONFIG` → `X9EVAL_CONFIG` → `x9run.toml` in `--plan-dir` → `~/.config/x9run/config.toml` → `~/.config/x9run/x9eval.toml` → [config.default.toml](config.default.toml). Never edit `~/.config/x9run/`: per-run overrides belong in `x9run.toml` beside the plans. Use `--dry-run` to inspect telemetry status/scores before launch. See [README](README.md).

## The 6-Stage Pipeline

```text
Phase 0:   Read-Only Extraction Scouts + Grill (donor/target ground truth, smoking guns)
             │
Phase 0.5: Visual Offline HTML Decision Atlas ──► HARD APPROVAL GATE (browser + x9bus)
             │                                     (ZERO Professors / W1 before sign-off!)
Phase 1:   High-Level Conceptual Specs (doctrine + outcomes + pointers; NO structs/filenames)
             │
Phase 1.5: Cold-Eyes Professors (`vibecrafted scaffold`, warm `--session` resume, atomic cuts)
             │
Phase 2–3: 2-Wave `x9run wave` (Wave A foundations → Wave B dependents; x3/x6/x9/x12; COMPILE_EMBARGO)
             │
Phase 4:   Cross-Model W2 Cherry-Pick (zero winner-takes-all) → W3 First-Compile Telemetry → W4 Gates
```

Deep references:

- [Pipeline Architecture & 2-Wave Scheduling](references/pipeline-architecture.md)
- [HTML Gate, 4 Mineral Shades & Delivery Contract](references/html-gate-and-delivery.md)
- [Conceptual Specs & Professor Warm-Session Resume](references/professor-warm-resume.md)
- [Cold Scaffold Contract](references/cold-scaffold-contract.md) · [COMPILE_EMBARGO](references/compile-embargo.md)
- [Worker Steering & Quorum](references/worker-steering-and-quorum.md) · [Outsourced Integrator](references/outsourced-integrator.md)

### Phase 0.5 — Visual Offline HTML Decision Atlas (HARD APPROVAL GATE)

**Never spawn Stage 3 Professors or wave worktrees before the required Phase 0.5 approval is recorded.**

1. Apply the **Simplification Law**: **0–3** genuine product or Class-1 decisions (`D1..DN`), 3–6 concise band cards (~25–35 product outcomes), binding cross-cutting contracts (routing/engine audits), and `<details>` folds for forensic `file:line` bugs. Never ship a 100-checkbox wall.
2. Render and validate 100% offline Centrala Atlas HTML (persisted light/dark mode, zero CDN, zero raw LaTeX, `node --check` exit 0):
   ```bash
   x9run atlas render-atlas --input atlas.json --output EXTRACTION_ATLAS.html --markdown EXTRACTION_ATLAS.md
   ```
3. Enforce the **HTML Delivery Contract** (`open` browser focus + `x9say` clickable absolute path + `x9bus --send --to 10` delivery inbox pin; `shell=False`, never shell-quote backticks):
   ```bash
   x9run atlas deliver --html /abs/EXTRACTION_ATLAS.html --markdown /abs/EXTRACTION_ATLAS.md \
     --summary "Atlas decyzji gotowy" --open --say --pin-founder --provider <P> --session <S>
   ```

#### Product-Only Gate (Zero Engineering-Trivia Padding) — NON-NEGOTIABLE

- Decision Cards in Phase 0.5 / Decision Atlases are **strictly reserved** for genuine **product, business, user-facing, or Class-1 approval** choices (target **0–3 cards**).
- Engineering choices (bug fixes, CI repair, PR rebase order, refactors, model/slot routing, hygiene, test/skill sync) belong to the **Principal Engineer**: decide autonomously, run Class-0 execution immediately, and summarize in a read-only **Execution Plan** table—never pad with fake votes.
- With **0 genuine product decisions**, emit a concise **Execution Brief / Status view** instead of filler cards.

### Phase 1 & 1.5 — Conceptual Specs & Warm-Resumed Cold-Eyes Professors

1. Write lean per-band conceptual specs: approved product direction, user outcomes, read-only donor pointers, target seams, hard invariants, explicit OUT-of-scope cuts. **Forbidden:** pre-coding Rust/TS structs, interfaces, or internal filenames.
2. Select top telemetry-verified Professor slots (`x9run route --tier profesor`) and dispatch **3+ independent `vc-scaffold` Professors across model families** (`x9run wave profesor --auto-reroute --skill scaffold --no-embargo ...`), each analyzing **ALL bands in full** into `scaffolds/prof-{claude,codex,agy,...}/`. Record every `run_id` + `provider_native_session_id` in `scaffolds/professor_sessions.json`, then synthesize the strongest cross-family seams into `briefs/`.
3. **Warm-Session Resume:** After approved corrections on the HTML gate, resume the Professor via `--session <provider_native_session_id>` (preserving prompt cache instead of cold restarts).
4. Require every brief to: define **3–4 coarse cherry-pickable Atomic Cut commits** (Core/IPC, Store, UI, Tests), **omit `agent:`** in YAML frontmatter, include `COMPILE_EMBARGO`, and include the 1-way megaphone watcher.
5. Pass `x9run_ops.py preflight --selection <tier> --strict-telemetry` (`errors: 0`) before launch.

### Phase 2–3 — 2-Wave Launch (`COMPILE_EMBARGO` ON) & Megaphone Steering

- **Deliberate 2-wave scheduling & slot sizing:** Run Wave A (foundations + independents) → verify & merge baseline → Wave B (dependents on real Wave A SHA). Size slots consciously (`x9`/`x12` flagship/foundations, `x6` moderate ambiguity, `x3` contained standalone modules, or named TOML tiers).
- Pass the verified integration tip SHA from Gate 0 as `--base`, record it in `.vibecrafted/THE_JOURNAL.md`, and launch with `--manifest`. Repeat triage after integrating Wave A before pinning Wave B:
  ```bash
  x9run wave magister --auto-reroute --file /path/to/briefs/band-1.md --repo /path/to/repo --base <SHA> --manifest /path/to/wave.json
  ```
- **1-way megaphone (`$VIBECRAFTED_RUN_ID`):** Workers start `uv run ~/.agents/skills/x9run/scripts/x9run_ops.py watch-inbox --run-id "$VIBECRAFTED_RUN_ID" --until-event --timeout 1800 </dev/null` on turn 0 (`watch-inbox` auto-exits when the worker terminates so stdout pipes never wedge) and ACK via `x9run message --run-id ... --ack <ID>`. On minor embargo slips, send **1 fair warning** via `warn-worker --apply`; a 2nd slip disqualifies (`exit 2`).

### Phase 4 — Zero-Winner-Takes-All W2 → W3 Telemetry → W4 Gates

1. Run `x9run_ops.py audit-wave --manifest ... --output ... --markdown ...` (adaptive quorum: `>= 3` clean runs across `>= 2` families).
2. **W2 (zero compiles/tests, one Integrator per Wire Package):** Cherry-pick the strongest **atomic cut per layer across model families** (`--no-verify`, preserving each worker's truthful `Authored-By:` trailer — **never winner-takes-all**), reconcile seams, author tests, run static checks (`git diff --check`, `loct follow cycles`), record `attestation = W2_STRUCTURALLY_CLOSED`.
3. **W3 Raw First-Compile Telemetry:** Run exact compiler/typecheck/lint commands unedited and log diagnostics in `.vibecrafted/THE_JOURNAL.md`.
4. **W4 Repairs & Ship Gates:** Fix defects cleanly (zero silencers), commit with hooks enabled, run full gates + live runtime smoke, deliver a NO-HYPE one-step handoff. Never run `cleanup-wave --apply`, merge to trunk, or force-push without explicit approval.

## Verify Before Handoff

Apply [VERIFICATION_RULE.md](../VERIFICATION_RULE.md) and [LIVING_TREE_RULE.md](../LIVING_TREE_RULE.md): HTML passes `x9run atlas validate`, fresh gates pass on final HEAD SHA, `vc-git` is clean, and W0–W4 receipts live in `.vibecrafted/THE_JOURNAL.md`. Worked reference: [Synthetic 3×9 Wave](examples/screenscribe-3x9-wave.md).

_𝚅𝚒𝚋𝚎𝚌𝚛𝚊𝚏𝚝𝚎𝚍. with AI Agents by Vetcoders (c)2024-2026 LibraxisAI_
