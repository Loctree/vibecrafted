# Pipeline Architecture: 6 Stages, Atomic-Cut Composition & 2-Wave Scheduling

## Why This Pipeline Exists

Running `x9eval` directly from a raw idea or legacy monolith produces two failure modes:

1. **Doctrine drift before coding:** Scouts or workers silently invent product posture (e.g., turning an active clinical assistant into a passive scribe) unless the Founder visually reviews and signs off on extracted scope first.
2. **Winner-takes-all waste:** When a worker lands one monolithic commit per band, W2 Integrator is forced to pick one model wholesale and throw away better subsystems authored by sibling models.

This pipeline closes both gaps while reusing the Vibecrafted runtime (`vc-init`, `vc-scaffold`, `x9eval`, `vc-dispatch`, `vc-audit`, `vc-polarize`) without duplicating any orchestration engine.

## Stage-by-Stage Contracts

| Stage                          | Actor                                                                                          | Substrate                                 | Output Artifact                                                                                  | Hard Gate to Advance                                                                                          |
| ------------------------------ | ---------------------------------------------------------------------------------------------- | ----------------------------------------- | ------------------------------------------------------------------------------------------------ | ------------------------------------------------------------------------------------------------------------- |
| **1. Extraction Scouts**       | Parallel read-only scouts (`loctree-mcp` first)                                                | Read-only (0 repo edits)                  | `extraction/band-<N>-*.md` (inventory, `file:line` smoking guns, `KEEP/REDESIGN/DROP`)           | All bands reported; zero unverified claims                                                                    |
| **1.5. Visual HTML Atlas**     | Conductor + `atlas_gen.py render-atlas`                                                        | Artifact dir (0 repo edits)               | `EXTRACTION_ATLAS.html` + `.md` opened in browser & pinned on `x9bus`                            | **FOUNDER SIGN-OFF** (explicit scope & doctrine verdicts)                                                     |
| **2. Conceptual Specs**        | Conductor                                                                                      | Artifact dir (0 repo edits)               | `specs/concept-band-<N>.md` (outcomes, invariants, donor/target pointers — NO pre-coded structs) | Every Founder decision reflected verbatim                                                                     |
| **3. Cold-Eyes Professors**    | 3 Professors across families (`claude`, `codex`, `agy` — each analyzes **ALL** bands in full!) | Read-only worktrees                       | `scaffolds/prof-{claude,codex,agy}/` → synthesized `briefs/w1-*.md` + `professor_sessions.json`  | All 3 families converged; coarse atomic cuts defined; `agent:` omitted; `COMPILE_EMBARGO` + megaphone present |
| **4. Classic `x9eval`**        | `x9eval` launcher (`x3` / `x6` / `x9` per band)                                                | Launcher worktrees (`COMPILE_EMBARGO` ON) | `wave_manifest.json`, candidate branches with atomic-cut commits                                 | `x9eval_ops.py preflight` (`errors: 0`) before launch; adaptive quorum (`>=3` clean across `>=2` families)    |
| **5. Multi-Model Composition** | Designated Integrator                                                                          | Single integration branch                 | Selective cross-model cherry-picks, W2→W3→W4 receipts, `vc-audit` / `vc-polarize`, signed build  | Fresh full gates + live runtime smoke + one-step Founder handoff                                              |

## Anti-Winner-Takes-All: Coarse Atomic-Cut Doctrine

Every Stage 3 Professor MUST partition its band into **3–4 coarse-grained commits** aligned on natural architectural seams:

1. **Cut N.1 — Core Engine / Contract / IPC (Backend):** Pure logic, transport/security boundaries, storage format, command handlers.
2. **Cut N.2 — Data / Store / Migration (when distinct):** Persistent vault/index/store layer and schema migrations.
3. **Cut N.3 — User Interface (Frontend):** Thin editorial views wired cleanly to the Cut N.1 contract.
4. **Cut N.4 — Verification Tests:** Unit, integration, and cold-start tests proving every invariant.

**Why coarse (3–4 commits) instead of micro-puzzles (10+ commits):**

- 10 tiny commits couple internal helper names across commits and break `git cherry-pick`.
- 3–4 contract-boundary commits let W2 Integrator cleanly compose e.g. Codex's Rust engine (`Cut N.1`) + Claude's editorial UI (`Cut N.3`) + AGY's test suite (`Cut N.4`), preserving each worker's truthful `Authored-By:` trailer.

## 2-Wave Scheduling & Deliberate Slot Sizing

Never fire 6×9 = 54 concurrent workers blindly when bands share foundational contracts:

- **Wave A (Foundation + Independent Bands):** Land foundational contracts (auth, routing, settings, shared stores) and self-contained modules first.
- **Wave B (Dependent Flagship Bands):** Rebase/branch from the verified Wave A SHA so every worker builds against the real merged foundation instead of mocked stubs.
- **Slot sizing rule:**
  - **`x9` (3 Claude + 3 Codex + 3 AGY):** Foundational contracts, high-stakes architecture, flagship daily UX surfaces.
  - **`x6` (2×3):** Significant clinical/business flows with moderate ambiguity.
  - **`x3` (1 Claude + 1 Codex + 1 AGY):** Clean, well-bounded standalone modules (analytics dashboards, calendars, isolated utilities).

## Anti-Sycophancy Rule

At Stage 1.5, the Conductor MUST surface genuine engineering trade-offs (wave split, slot cost, single-home deduplication, deferred scope) with an explicit, opinionated recommendation. Agreement without analysis is a process defect.
