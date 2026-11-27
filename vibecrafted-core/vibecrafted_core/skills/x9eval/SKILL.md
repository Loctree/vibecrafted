---
name: x9eval
description: >
  Orchestrates a configurable divergent engineering wave (default 3x Claude + 3x Codex + 3x AGY)
  with one designated Integrator under COMPILE_EMBARGO, covering sanity gating,
  wire specification, cold-eyes cross-agent scaffolding, parallel isolated worktrees,
  one-way megaphone worker steering, and W2-W4 verification. This skill should be
  used when the user asks for "/x9eval", "x9eval", "9-model wave", "fala 9 modeli",
  "puść na x9eval", "grill -> scaffold -> x9eval", "compile embargo wave",
  "divergent fleet build", or "integrator x9eval".
metadata:
  version: "0.2.0"
  family: "x9run"
  loctree_value: "primary repo map for structural/literal repository work"
  aicx_value: "intent, session, and decision-context retrieval"
  dogfooding: "required for repo-impacting work"
---

<!-- fleet-imperative: v3 -->

> **Invocation for `x9eval` (Meta / Orchestration skill in the `x9*` / `x9run` family)**
>
> | Path           | Literal                                                             | Notes                                                                                                                  |
> | -------------- | ------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------- |
> | Interactive    | `/x9eval` (load `~/.agents/skills/x9eval/SKILL.md`)                 | The current agent becomes the sole **Designated Integrator**. Never invent a fake `vibecrafted x9eval <agent>` worker. |
> | Wave Launcher  | `x9eval [SELECTION] --file <plan.md> --manifest <json>`             | Installed on PATH from this skill's tracked launcher.                                                                  |
> | Integrator Ops | `uv run ~/.agents/skills/x9eval/scripts/x9eval_ops.py <subcommand>` | `preflight`, `watch-inbox`, `warn-worker`, `audit-wave`, `cleanup-wave`.                                               |
>
> Reference: [Delegation Matrix](../DELEGATION_MATRIX.md).

<!-- /fleet-imperative -->

# x9eval — Divergent Fleet & Integrator Protocol

## Purpose & Goal

Turn an architecturally substantial task into verified, single-axis code on an integration branch by harvesting structural divergence across the selected slots while keeping compilation, testing, and integration owned by one **Designated Integrator**.

> **Goal (Founder-owned draft — confirm or refine):** `x9eval` turns an architecturally complex requirement into verified, single-axis code on an integration branch by running a sanity-gated chain (`grill & wire contract → cold-eyes scaffold → parallel wave under COMPILE_EMBARGO → Integrator audit, tests, first-compile telemetry, and full gates`), ending with a clean verified branch, recorded W0–W4 journal receipts, and a one-step Founder handoff.

## Gate 0 — Scope & Sanity Check (MANDATORY)

Before touching specs or spawning a single worktree, evaluate proportionality:

- **Decline a wave for small tasks:** If the change touches ~1–3 files, carries no contested architecture or multi-band seams, and one agent can finish + verify it inline in **<= 10 minutes**, **do not run `x9eval`**. Say so plainly and route to direct inline delivery, `vc-justdo`, or `vc-delegate`.
- **Fast-path:** If verified, disjoint plan briefs already exist on disk, skip Phase 0–1 and enter directly at **W0 Preflight**.

## Canonical Orientation Gate

Run or consume fresh `vc-init` evidence before drafting specifications or integrating wave output. Use `Loctree:loctree` (`loct context`, `loct slice`, `loct impact`, `loct find`) as the primary structural map and `vc-aicx` (`aicx intents` / `aicx search`) for prior Founder decisions. Treat repo-dependent orchestration as blocked until ground truth (`vc-git`, Code-Derived Application Map) is loaded.

## Selection and config

`x9eval [SELECTION] (--prompt TEXT | --file PATH ... | --plan-dir DIR) [options]`

A comma list combines fleet names, configured agent names and single-slot pins.
`claude` selects its three models, `xai` selects Grok and two Cursor models,
and `claude,codex,agy,xai` (or `x12`) selects all twelve.
`grok:grok-4.7:xhigh` selects one slot. Omit the selection to use
`[defaults].fleets` (shipped value `claude,codex,agy`).

Config priority is `--config PATH`, `X9EVAL_CONFIG`,
`~/.config/x9run/x9eval.toml`, then [config.default.toml](config.default.toml).
Use one complete file. `[defaults]` holds `fleets`, `skill`, `embargo` and
`max_slots`. `[agents.NAME].models` takes `model[:effort]` entries.
`[fleets.NAME].slots` takes names or `agent:model[:effort]` pins. Add a fleet
in your user config without changing code:

```toml
[fleets.frontier]
slots = ["claude:claude-fable-5-3", "cursor:grok-4.8:xhigh", "omp:muse-wonder-2:high"]
```

The runtime checks all selected agents before launch. Models and efforts are
validated by the runner when their slots start. Use `--dry-run` to inspect
slots and their sources. See the [README](README.md) for config and CLI details.

## Workflow

### Phase 0 — Grill & Shared Wire Contract

1. Resolve open architectural branches with `vc-grill` (one decision at a time).
2. Write a concise, engineering-grade **`SHARED_WIRE_CONTRACT.md`** and per-band seed specs:
   - Exact API routes, payload schemas, file-ownership boundaries (**zero overlap** across parallel bands), invariants, and forbidden patterns.
   - Read [Cold Scaffold Contract](references/cold-scaffold-contract.md) for the exact template.

### Phase 1 — Cold-Eyes Cross-Agent Scaffold

1. Dispatch one independent `vc-scaffold` scout per band — **fresh context, preferably a different model/family** — pointing only at the repo baseline and your wire spec.
2. Require every generated brief (`briefs/w1-*.md` or `cut-*.md`) to:
   - **omit `agent:`** in YAML frontmatter (required for multi-provider `x9eval`);
   - include the explicit `COMPILE_EMBARGO` clause and exact forbidden commands for that repo;
   - include the 1-way megaphone startup block (`watch-inbox --until-event`).
3. Run `preflight` (and `vibecrafted scaffold-doctor` if plan packages use scaffold layout):

```bash
uv run ~/.agents/skills/x9eval/scripts/x9eval_ops.py preflight \
  --repo /path/to/repo \
  --plans /path/to/plans/band-1 /path/to/plans/band-2 \
  --output /tmp/x9eval-preflight.json
```

### Phase 2 — W0 Preregistration & W1 Launch (`COMPILE_EMBARGO` ON by default)

`COMPILE_EMBARGO` is **ON by default** for every coding wave for **two equal reasons**:

1. **Architectural purity:** Workers reason against the declared contract instead of warping design to appease local test greenness; the Integrator writes tests and falsifies independently.
2. **Host machine survival & zero waste:** Parallel builds and test suites compete for the host while the Integrator selects one cut.

Opt out (`--no-embargo`) **only** on explicit Founder instruction or for pure `READ-only` waves (audit/research). Full protocol: [COMPILE_EMBARGO Reference](references/compile-embargo.md).

1. Pin one `BASE_SHA` on an integration branch, create recovery ref `embargo/<wave-slug>`, and log W0 in `.vibecrafted/THE_JOURNAL.md` (Grade A if `scripts/git-hooks/embargo-guard.sh` exists, else Grade B operational).
2. Launch each band via the canonical launcher with `--manifest`:

```bash
x9eval --file /path/to/briefs/w1-01.md \
  --repo /path/to/repo \
  --base <BASE_SHA> \
  --manifest /path/to/artifacts/wave1_manifest.json
```

Pacing (`--sleep 3`) and contention retries (`--retries 3 --retry-sleep 4`) protect git worktree locks and control-plane writes.

### Phase 3 — One-Way Megaphone Steering & 1-Strike Fair Warning

Headless workers do **not** attach to interactive `x9bus` channels (1–9). They receive one-way instructions addressed directly by `$VIBECRAFTED_RUN_ID` via the existing control-plane inbox (`vibecrafted message` / `x9run message`). Details: [Worker Steering & Quorum](references/worker-steering-and-quorum.md).

- **Worker startup (turn 0, background task):**
  ```bash
  uv run ~/.agents/skills/x9eval/scripts/x9eval_ops.py watch-inbox --run-id "$VIBECRAFTED_RUN_ID" --until-event
  ```
  When an Integrator message arrives, the watcher exits `0` with the JSON payload. On receipt, the worker ACKs via `vibecrafted message --run-id "$VIBECRAFTED_RUN_ID" --ack <MESSAGE_ID>` (or `x9run message ...`).
- **1-Strike Fair Warning ("upomnienie"):** On a minor embargo slip (e.g. `swift package --version`), send **one** warning — never silently burn a worker's work on strike 1. A **second** violation after warning disqualifies the run (`warn-worker` refuses a 2nd warning and exits `2`):
  ```bash
  uv run ~/.agents/skills/x9eval/scripts/x9eval_ops.py warn-worker \
    --run-id <RUN_ID> \
    --reason "Minor embargo slip: ran swift --version. Stay strictly source-only." \
    --output /tmp/warn.json --apply
  ```

### Phase 4 — Integrator W2 (Audit & Tests) → W3 (Raw First Compile) → W4 (Gates & Handoff)

1. **W2 Audit & Quorum:** Run `audit-wave` (writes full report to files; never dumps transcripts to stdout):
   ```bash
   uv run ~/.agents/skills/x9eval/scripts/x9eval_ops.py audit-wave \
     --manifest /path/to/artifacts/wave1_manifest.json \
     --output /tmp/w2_audit.json \
     --markdown /tmp/w2_audit.md
   ```
   - **Adaptive quorum:** Proceed if `>= 3` eligible clean runs span `>= 2` model families. If below quorum or no candidates meet the contract → **HARD STOP** and report to Founder.
2. **W2 integration:** Use one Integrator per entire Wire Package. For multi-band waves or live coordination on `x9bus`, see the [Outsourced Integrator](references/outsourced-integrator.md) protocol.
   - **W2 (zero compiles/tests):** Cherry-pick strongest clean cut per band (`--no-verify`, preserving winning worker's `Authored-By:`), reconcile cross-band seams, author unit/integration/E2E tests, run static hygiene (`git diff --check`, `loct follow cycles`), and record **`attestation = W2_STRUCTURALLY_CLOSED`** (UTC + HEAD SHA). Never run manual `git worktree add`.
3. **W3 Raw First-Compile Telemetry:** Immediately after `W2_STRUCTURALLY_CLOSED`, run the repo's exact compiler/typecheck/lint commands **unedited** and log exit codes + diagnostic counts in `.vibecrafted/THE_JOURNAL.md`.
4. **W4 Repairs, Full Verification & Handoff:**
   - Fix W3/W4 defects cleanly (zero `noqa` / `type: ignore` / `pragma` silencers).
   - Commit W4 fixes with normal `git commit` (**full `pre-commit` hooks enabled**).
   - Run full repo verification gates + a real live runtime/loopback smoke test.
   - Deliver a **NO-HYPE** one-step Founder handoff (what landed, W3 vs W4 receipts, what was NOT done).
   - Never run `cleanup-wave --apply`, merge to trunk, or force-push without the Founder's explicit button.

## Common Mistakes

- Use launcher-managed worktrees, `--worktree true` by default.
- Keep `agent:` out of multi-provider briefs and run preflight.
- Integrate the complete Wire Package before compiling.
- Address worker messages by run ID and check the inbox at checkpoints.

## Verify Before Handoff

Apply [VERIFICATION_RULE.md](../VERIFICATION_RULE.md) and [LIVING_TREE_RULE.md](../LIVING_TREE_RULE.md): every claim of completion requires fresh gate output on the final HEAD SHA, clean `vc-git` state, and W0–W4 receipts in `.vibecrafted/THE_JOURNAL.md`. Worked reference: [Screenscribe 3×9 Wave](examples/screenscribe-3x9-wave.md).
