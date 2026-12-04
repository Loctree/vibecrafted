# COMPILE_EMBARGO in `x9eval`

Canonical foundation: `x9bus/docs/COMPILE_EMBARGO.md` (`COMPILE_EMBARGO_CODING`).

> **Short law:** Shape first. Close it structurally. Then let compilation falsify it.

## Why `COMPILE_EMBARGO` Is ON by Default for Every Coding Wave

1. **Architectural truth over local test greenness:** While architecture is being authored, letting compilers and ad-hoc worker tests steer edits rewards compatibility hacks, duplicate truth, and brittle adapters. Workers must hold the full type/wire contract in their heads; the Integrator writes the acceptance tests and lets the compiler falsify independently.
2. **Human host survival & zero wasted compute (Founder decision, 2026-11-19):** Nine (or 27) parallel worktrees compiling Swift/Rust/Python and running test suites simultaneously saturates CPU, RAM, and disk on a human's everyday laptop. Worse, 8 of every 9 builds are discarded during W2 selection anyway. Only the Integrator compiles and tests the selected integration tree.

Opt out (`--no-embargo`) **only** when:

- the Founder explicitly requests non-embargo execution for a wave, or
- the wave is purely `READ-only` (audit, forensics, architecture review, research) with no code edits.

## Enforcement Grades

| Grade                                         | Condition                                       | Mechanism                                                                                                                                                                                                                                                             |
| --------------------------------------------- | ----------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **Grade A (Repository-enforced)**             | Repo ships `scripts/git-hooks/embargo-guard.sh` | Guard defers only allowlisted compile/lint hooks under `.vibecrafted/embargo.toml`; hygiene & security hooks keep running.                                                                                                                                            |
| **Grade B (Dispatcher-enforced operational)** | Repo has no consuming guard script              | Never create a decorative `embargo.toml`. Every brief lists exact forbidden commands; workers checkpoint with `git commit --no-verify` + explicit `skipped_controls`; Integrator audits `transcript.log` + git trees via `x9eval_ops.py audit-wave` before admission. |

## Role Boundary (Permanent Across W1–W4)

- **Workers (`role=worker`):** Author production code, configs, and docs strictly inside their declared file domain. Never compile, typecheck, lint-rewrite, install deps, create `.venv`/`.build`/`target`, run the product, or write tests/fixtures.
- **Designated Integrator:** Owns W0 preregistration, W2 embargo audit, candidate selection, cross-band seam reconciliation, **all test authorship**, W3 raw first-compile telemetry, W4 repairs + full gates + live runtime smoke, and Founder handoff.

## Default Forbidden Worker Commands (Adapt to Target Repo in Every Brief)

- **Python:** `uv run` (except `x9eval_ops.py watch-inbox`!), `uv sync`, `pip`, `pytest`, `mypy`, `ruff check`, `ruff format`, `bandit`, `python -m pytest|mypy|py_compile|compileall`, `make verify|test|check|lint|typecheck|security`
- **Swift / macOS:** `swift build`, `swift test`, `swift run`, `swiftc`, `xcodebuild`
- **Rust:** `cargo build`, `cargo check`, `cargo test`, `cargo clippy`, `cargo run`, `cargo bench`, `cargo doc`, `rustc`
- **Node / TS / Docker:** `npm test|build|lint`, `pnpm test|build|check|lint`, `docker build`, `docker compose`
- **Allowed for workers:** `loctree-mcp` / `loct`, `git status`, `git diff`, `git diff --check`, bounded literal `rg` absence checks, `git commit --no-verify` (checkpoint with `Authored-By: <agent> <agents@vetcoders.io>`), and megaphone inbox commands (`x9eval_ops.py watch-inbox`, `vibecrafted message --receive|--ack`).

## Phase Checklist (W0 → W4)

### W0 — Preregistration (`.vibecrafted/THE_JOURNAL.md`)

Record before launching W1:

1. Repository root, integration branch, pinned full `BASE_SHA`, recovery ref `embargo/<slug>`.
2. Clean/dirty baseline state.
3. Disjoint file-ownership matrix per band (zero overlap, zero worker tests).
4. Exact forbidden command list and Enforcement Grade (A or B).
5. Deferred gates + exact return condition (immediately after `W2_STRUCTURALLY_CLOSED`).

### W1 — Parallel Fleet Execution

Launch `x9eval --file ... --base <BASE_SHA> --manifest <path>`. Every worker report must state:
`GATE=green PHASE=W1 BUILD/LINT/TEST=NOT_ASSESSED (embargo W1)` and list `skipped_controls`.

### W2 — Integrator Structural Closure (ZERO Compiles / Tests Yet)

1. Run `x9eval_ops.py audit-wave`.
2. Cherry-pick winning cuts (`--no-verify`), preserving each worker's `Authored-By: <agent> <agents@vetcoders.io>`.
3. Reconcile cross-band seams by reading code side-by-side.
4. Author all test suites and verification scripts.
5. Run static-only checks (`git diff --check`, `loct follow cycles`, plist/manifest lint, branding/secret/path-leak regex).
6. Write **`attestation = W2_STRUCTURALLY_CLOSED`** with UTC timestamp and exact HEAD SHA in `.vibecrafted/THE_JOURNAL.md`.

### W3 — First Unedited Compile Measurement

Immediately after `W2_STRUCTURALLY_CLOSED`, run the repo's exact compiler / typechecker / linter commands **without editing a single line first**. Record exit codes and diagnostic counts in `.vibecrafted/THE_JOURNAL.md`:

```markdown
| #   | Command (unedited W3) | Exit Code | Diagnostics            |
| --- | --------------------- | --------- | ---------------------- |
| 1   | `...`                 | `0`       | `0 errors, 0 warnings` |
```

### W4 — Repairs, Full Gates & Live Runtime Falsification

Fix every W3/W4 defect without silencer annotations (`noqa`, `type: ignore`, `pragma`), commit with **normal `git commit`** (all `pre-commit` hooks active), pass all repo gates + live runtime smoke, and deliver the one-step Founder handoff.
