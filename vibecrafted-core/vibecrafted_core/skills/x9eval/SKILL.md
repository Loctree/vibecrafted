---
name: x9eval
description: >
  Classic 9-model divergent engineering wave (3x Claude + 3x Codex + 3x AGY) with one
  designated Integrator under COMPILE_EMBARGO, plus the official Blind Domain and
  Multi-Tier Routing Eval lane with offline HTML Grading Sheets (atlas_gen.py render-eval).
  Use when the user asks for "/x9eval", "x9eval", "9-model wave", "fala 9 modeli",
  "puść na x9eval", "blind eval", "routing eval", "grading sheet", or "compile embargo wave".
metadata:
  version: "0.3.0"
  family: "x9run"
  loctree_value: "primary repo map for structural/literal repository work"
  aicx_value: "intent, session, and decision-context retrieval"
  dogfooding: "required for repo-impacting work"
---

<!-- fleet-imperative: v3 -->

> **Invocation for `x9eval` (Classic 9-Model Wave & Blind Eval skill)**
>
> | Path             | Literal                                                                                                     | Notes                                                                                                                                       |
> | ---------------- | ----------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------- |
> | Interactive      | `/x9eval` (load `~/.agents/skills/x9eval/SKILL.md`)                                                         | Current agent becomes the sole **Designated Integrator** or **Blind Eval Grader**. Never invent a fake `vibecrafted x9eval <agent>` worker. |
> | Classic Launcher | `x9eval [--auto-reroute] --file <plan.md> --repo <path> --base <SHA> --manifest <json>`                     | Classic 3×3 matrix gated by live + historical telemetry (`--only`, `--claude-only`, `--c1..--g3`).                                          |
> | Telemetry Route  | `x9eval route [x9] [--json]`                                                                                | Also `uv run ~/.agents/skills/x9eval/scripts/x9eval_ops.py route ...`. Ranks & gates slots from telemetry.                                  |
> | Integrator Ops   | `uv run ~/.agents/skills/x9eval/scripts/x9eval_ops.py <subcommand>`                                         | `route`, `preflight`, `watch-inbox`, `warn-worker`, `audit-wave`, `cleanup-wave`.                                                           |
> | Grading Sheet    | `uv run ~/.agents/skills/x9eval/scripts/atlas_gen.py render-eval --input <eval.json> --output <sheet.html>` | Shared offline HTML engine (4 mineral shades, LaTeX→HTML, 0 CDN).                                                                           |
>
> For TOML multi-tier fleets (`student..profesor`, `x3`/`x6`/`x12`, `xai`) and Phase 0.5 HTML Decision Atlases, use `/x9run` (`x9run wave`). Reference: [Delegation Matrix](../DELEGATION_MATRIX.md).

<!-- /fleet-imperative -->

# x9eval — Classic 9-Model Wave & Blind Evaluation Protocol

## Purpose & Two Official Lanes

1. **Classic 9-Model Divergent Coding Wave (`3× Claude + 3× Codex + 3× AGY`):** Turn an architecturally substantial task into verified, single-axis code on an integration branch under `COMPILE_EMBARGO` with one **Designated Integrator**.
2. **Blind Domain / Multi-Tier Routing Eval:** Benchmark models cold against rubric-bearing suites (clinical, domain, routing calibration) with strict zero-leakage hygiene and offline interactive HTML grading sheets.

## Gate 0 — Scope & Orientation (MANDATORY)

**Quota-Before-Dispatch** (2026-12-29). Before every wave or worker, run live `tokscale usage` + `agy usage` or `vibecrafted drain --refresh`. Never trust stale cache or `stale_quota_unconfirmed`.

- `<=1%` HARD STOP.
- `<=10%` Critical. Reserve for the live bus operator only.
- `10-25%` Winding down. No small/medium delegations or subagents.
- `>75%` Dispatch workers first to the qualifying pool with the earliest reset.

The Operator investigates and writes failing contract or regression tests before dispatch. Under `COMPILE_EMBARGO`, workers write production code only, with zero compiler, test or lint runs. The Operator integrates, compiles, verifies GREEN and delivers.

- **Decline 9× for small tasks:** If a coding change touches ~1–3 files with no contested seams and finishes inline in **<= 10 min**, do not run `x9eval` — route to direct delivery, `vc-justdo`, or `vc-delegate`.
- **Fast-path:** If verified, disjoint plan briefs already exist on disk, enter directly at **W0 Preflight**.
- **Orientation:** Consume fresh `vc-init` evidence (`vc-git`, `loctree-mcp`/`loct`, `aicx intents`/`search`) before drafting contracts or integrating.

---

## Lane A — Classic 9-Model Coding Wave (`3×3`)

### Phase 0–1 — Grill, Wire Contract & Cold-Eyes Scaffold

1. Resolve open architectural branches with `vc-grill` and write **`SHARED_WIRE_CONTRACT.md`** + disjoint per-band seed specs ([Cold Scaffold Contract](references/cold-scaffold-contract.md)).
2. Dispatch independent `vc-scaffold` scouts across families; every brief must **omit `agent:`** in YAML frontmatter, declare `COMPILE_EMBARGO`, and include the turn-0 `watch-inbox` megaphone block.
3. **Telemetry-first preflight (`errors: 0`):** Policy follows telemetry, never static pet-model dogma (`claude-fable-*`, retired aliases). Gate candidate slots against live quota/drain windows, `runtime_runs` completion rates, W2 wave-audit survival, and Blind Eval scorecards before launching:
   ```bash
   x9eval route x9 --repo /path/to/repo
   uv run ~/.agents/skills/x9eval/scripts/x9eval_ops.py preflight \
     --repo /path/to/repo --plans /path/to/plans/band-1 \
     --selection claude,codex,agy --strict-telemetry --output /tmp/x9eval-preflight.json
   ```

### Phase 2 — W0 Preregistration & Classic 3×3 Launch (`COMPILE_EMBARGO` ON)

`COMPILE_EMBARGO` is **ON by default** for architectural purity and host survival (opt out via `--no-embargo` only on explicit Founder instruction or pure `READ-only` waves; see [COMPILE_EMBARGO](references/compile-embargo.md)).

1. Pin `BASE_SHA`, create recovery ref `embargo/<wave-slug>`, log W0 in `.vibecrafted/THE_JOURNAL.md`.
2. Launch with classic flags (`--only claude,codex,agy`, `--claude-only`, `--codex-only`, `--agy-only`, `--c1..--c3`, `--o1..--o3`, `--g1..--g3`, `--auto-reroute`, or env overrides `C/O/G/C1..G3`). Quota-blocked slots refuse launch upfront unless `--auto-reroute` substitutes telemetry-verified peers:
   ```bash
   x9eval --auto-reroute --file /path/to/briefs/w1-01.md \
     --repo /path/to/repo --base <BASE_SHA> --manifest /path/to/artifacts/wave1_manifest.json
   ```

### Phase 3 — One-Way Megaphone Steering & 1-Strike Fair Warning

Headless workers use `$VIBECRAFTED_RUN_ID` control-plane inbox (`vibecrafted message` / `x9run message`), never `x9bus` channels 1–9 ([Worker Steering & Quorum](references/worker-steering-and-quorum.md)):

- Worker turn-0 background watcher (bounded timeout + closed stdin; auto-exits when the worker terminates so stdout pipes never wedge): `uv run ~/.agents/skills/x9eval/scripts/x9eval_ops.py watch-inbox --run-id "$VIBECRAFTED_RUN_ID" --until-event --timeout 1800 </dev/null`
- Minor embargo slip → **1 fair warning** via `warn-worker --run-id <ID> --reason "<reason>" --output /tmp/warn.json --apply`; 2nd violation disqualifies (`exit 2`).

### Phase 4 — Integrator W2 (Audit & Tests) → W3 (First Compile) → W4 (Gates & Handoff)

1. Run `x9eval_ops.py audit-wave --manifest ... --output ... --markdown ...` (adaptive quorum: `>= 3` eligible clean runs across `>= 2` model families; below quorum → **HARD STOP**).
2. Prefer [Outsourced Integrator](references/outsourced-integrator.md) (one tracked Integrator per entire Wire Package).
3. **W2 (zero compiles/tests):** Cherry-pick strongest clean cuts (preserving truthful `Authored-By:`), reconcile seams, review coverage, run static checks (`git diff --check`, `loct follow cycles`), record `attestation = W2_STRUCTURALLY_CLOSED`.
4. **W3 Raw First-Compile Telemetry:** Run exact compiler/typecheck/lint commands unedited and log diagnostics in `.vibecrafted/THE_JOURNAL.md`.
5. **W4 Repairs & Handoff:** Fix defects cleanly (zero silencers), commit with hooks enabled, run full gates + live runtime smoke, deliver NO-HYPE one-step Founder handoff. Never run `cleanup-wave --apply`, merge to trunk, or force-push without the Founder's button.

---

## Lane B — Blind Domain & Multi-Tier Routing Eval (`render-eval`)

Full protocol: [Blind Eval Sharding & Offline Grading Sheets](references/eval-grading-sheet.md).

1. **Strict Blindness & Zero Leakage:** Strip ALL rubric fields (`name`, `expected_focus`, `required_warnings`, `judge_notes`) before sending — transmit ONLY `{id, query}`.
2. **Zero Tool Calls & Verbatim Extraction:** Forbid all tools and verify `0` tool calls directly in raw `transcript_full.jsonl`; extract 100% untruncated responses from `transcript_full.jsonl` (never truncated previews).
3. **Unprimed Default + Honest Sharding Caveats:** Prefer 1-by-1 isolated single-turn runs with ONE uniform neutral production system prompt. If sharded into batches for speed, record exact prompts in `prompts_used.md` and display an explicit **Methodology & Priming Caveat Banner** at the top of the sheet.
4. **Skeptical Rubric Grading & Cross-Family Judge:** Grade `PASS` (4–5/5) / `CAVEAT` (3/5) / `FAIL` (0–2/5) with independent arithmetic verification and an explicit **ER verbosity / UX usability** flag. Pair automated grading with an independent cross-family judge.
5. **Offline HTML Grading Sheet (`atlas_gen.py render-eval`):**
   ```bash
   uv run ~/.agents/skills/x9eval/scripts/atlas_gen.py render-eval \
     --input /path/to/eval-results.json \
     --output /path/to/GRADING_SHEET.html \
     --markdown /path/to/GRADING_SHEET.md
   ```
   Delivers 4 mineral shades, 100% offline LaTeX→HTML math (zero MathJax/KaTeX CDN), `<5/5` filter, and `Kopiuj werdykt` button. Validate with `atlas_gen.py validate --html ...` (`node --check` exit 0, zero raw LaTeX leaks).

## Common Mistakes

- Manual `git worktree add` (always use launcher-managed `--worktree true`).
- Pinning `agent:` in multi-provider plan YAML frontmatter (`preflight` rejects it).
- Compiling during W2 before `W2_STRUCTURALLY_CLOSED`.
- Leaking rubric hints or hiding batch priming in blind evals.

## Verify Before Handoff

Apply [VERIFICATION_RULE.md](../VERIFICATION_RULE.md) and [LIVING_TREE_RULE.md](../LIVING_TREE_RULE.md): fresh gate receipts on final HEAD SHA, clean `vc-git`, W0–W4 journal receipts or verified `atlas_gen.py validate` receipt. Worked reference: [Screenscribe 3×9 Wave](examples/screenscribe-3x9-wave.md).

_𝚅𝚒𝚋𝚎𝚌𝚛𝚊𝚏𝚝𝚎𝚍. with AI Agents by Vetcoders (c)2024-2026 LibraxisAI_
