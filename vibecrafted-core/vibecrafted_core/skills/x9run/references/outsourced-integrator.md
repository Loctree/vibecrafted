# Two-Stage Outsourced Integration (`Conductor → Wire-Package Integrator`)

## Why Outsource W2–W4 Execution

Running full W2 test authoring, W3 raw compiler telemetry, and W4 lint/test/build loops directly inside an interactive coordinator or `x9bus` voice-channel session causes three predictable failures:

1. **Context bloat & compactions:** Compiler diagnostics, Vitest/pytest output, and multi-file test diffs flood the coordinator's context window and erode whole-project awareness.
2. **Channel deafness:** Long blocking builds (`pnpm build`, `cargo clippy`, `cargo test`) stall interactive turn responsiveness.
3. **Living Tree contention:** Switching branches on the main checkout while other waves are spawning or running risks colliding with active dispatches.

Conversely, dumping 9–27 raw worker worktrees onto an unguided worker wastes tens of millions of tokens re-reading redundant diffs.

## Canonical Two-Stage Split

### Stage A — Conductor / Chief Engineer (Inline, <= 60 seconds)

1. Run `x9eval_ops.py audit-wave` on each band's manifest (`w1-*-manifest.json`) to filter strictly for `clean` embargo-compliant runs and verify adaptive quorum (`>= 3` eligible across `>= 2` families).
2. Run a fast, read-only structural scorer across eligible worktrees (verifying exact exported symbols, JSON/i18n leaf-key parity, zero forbidden tokens/any/silencers, and cross-band seam compatibility).
3. **Group by Wire Package, NEVER by isolated file-disjoint Band:**
   - File-disjoint bands inside one `SHARED_WIRE_CONTRACT.md` depend on each other at compile time (e.g., Band 2 UI imports Band 1 types/helpers; Band 3 surfaces import Band 2 components; Band 4 `mod.rs` declares Band 5 submodules). A single band cannot compile or pass E2E tests in isolation on `BASE_SHA`.
   - **Rule:** Spawn **1 Outsourced Integrator per complete Wire Package** (e.g., 1 Integrator for Bands 1+2+3 together; 1 Integrator for a standalone `vc-decorate` wave; 1 Integrator for Bands 4+5+6 together).
4. Assemble the shortlisted winning commits into a clean base ref (`integrate/<package>-<date>`) without leaving the Living Tree switched away from its baseline branch, and write a concise `integrator-w2-w4.md` brief naming the exact starting ref, required test files, W3 commands, and W4 gates.

### Stage B — Outsourced Wire-Package Integrator (`1×` Tracked Worker)

Dispatch one top telemetry-ranked model (`x9run route --tier profesor` — e.g. `claude-opus-5-5`, `gpt-6.2-astra`, or `gemini-4-neon-high`, or a native `inherit` subagent driving a tracked Vibecrafted worktree) via the runtime:

```bash
vc-workflow claude \
  --model claude-opus-5-5 \
  --repo /path/to/repo \
  --base integrate/<package>-<date> \
  --worktree true \
  --file /path/to/artifacts/integrator-w2-w4.md \
  --json
```

Inside its tracked Vibecrafted worktree, the Outsourced Integrator:

1. **W2:** Reconciles any minor cross-band wire seams, authors unit/integration/E2E tests, commits with `git commit --no-verify`, and records `attestation = W2_STRUCTURALLY_CLOSED` (UTC timestamp + HEAD SHA) before invoking any compiler or test runner.
2. **W3:** Runs the exact compiler/typecheck/lint/test commands **unedited** and records raw first-compile exit codes and diagnostic counts.
3. **W4:** Fixes all W3/W4 issues cleanly (zero `@ts-ignore` / `noqa` / `#[allow]` silencers), runs full repo gates with hooks enabled, commits cleanly, and stops at a verified `cut/*` branch ready for the Conductor's `--no-ff` merge or PR handoff.

## Parallel Integrator Targets + `sccache` (Replaces Shared `CARGO_TARGET_DIR` Contention)

- **W1 waves (`9×`):** Remain strictly under `COMPILE_EMBARGO` (zero `target/` growth).
- **Stage B Wire-Package Integrators (`1×` per Wire Package):** Each Integrator worktree compiles into its own isolated `target/` (`src-tauri/target` or worktree-local `target`) while sharing compiled third-party crates through `sccache` (`~/.cargo/config.toml` → `SCCACHE_DIR = "/workspace/build-cache/cargo-sccache"`). This eliminates `.cargo-lock` stalls and cross-worktree artifact clobbering (`target-source-guard.sh`) without 10-minute cold dependency rebuilds.
- **Post-merge reclamation:** Running `x9eval_ops.py cleanup-wave --apply` after PR/merge removes each settled worktree's local `target` / `src-tauri/target` / `.build` / `dist` before removing the git worktree.
