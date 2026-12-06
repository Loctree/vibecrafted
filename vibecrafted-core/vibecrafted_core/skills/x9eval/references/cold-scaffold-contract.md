# Cold-Eyes Scaffold Contract (`Grill → Wire Spec → Cold Scaffold → x9eval`)

Writing plans in the same conversation that brainstormed the idea leaks unverified assumptions into worker briefs. Separating **high-level engineering specification** from **cold-eyes code-grounded scaffolding** eliminates that drift.

## Step 1 — `SHARED_WIRE_CONTRACT.md`

Before dispatching `vc-scaffold` scouts, write a single shared wire contract file (e.g. `~/.vibecrafted/artifacts/<org>/<repo>/<date>/scaffold_seeds/SHARED_WIRE_CONTRACT.md`) that fixes every seam where parallel bands meet:

1. **Pinned baseline:** repo path, integration branch, exact `BASE_SHA`.
2. **Band ownership table (ZERO overlap):**
   - Exact directory/file globs owned by Band 1, Band 2, ..., Band N.
   - Explicitly declare **Integrator-only paths** (`tests/**`, `macos/Tests/**`, `scripts/verify_*.sh`, shared lockfiles if contested).
3. **Wire contracts:**
   - Exact HTTP routes, methods, status codes (e.g. `402`, `413`, `206`), headers (`Idempotency-Key`, `Range`, `Authorization`, `X-CSRF-Token`), and JSON schemas.
   - Canonical names, branding rules, and security invariants (e.g. zero BYOK, zero `/Users/...` path leaks, finite HTTP timeouts).
4. **Cross-band invariants:** every seam the Integrator will verify in W2 before compiling.

## Step 2 — Cold-Eyes Cross-Agent `vc-scaffold` Dispatch

For each band, write a short seed spec (`seed-band-<N>-<slug>.md`) pointing at `SHARED_WIRE_CONTRACT.md`, then dispatch an independent `vc-scaffold` scout — **fresh context, preferably from a different provider/model family** than the Integrator:

```bash
vibecrafted scaffold agy --model gemini-4-neon-high \
  --repo /path/to/repo \
  --base <BASE_SHA> \
  --worktree true \
  --file /path/to/scaffold_seeds/seed-band-1.md
```

Instruct each scout explicitly:

- Inspect the live repo with `loct` (`loct context`, `loct slice`, `loct find`) before finalizing file paths or symbol names.
- Emit self-contained worker briefs (`briefs/w1-01_<band>.md`) with **`agent:` omitted** from YAML frontmatter (multi-provider `x9eval` requirement).
- Include the `COMPILE_EMBARGO` forbidden-command table, `git commit --no-verify` checkpoint rule, and the **Worker Megaphone Startup Block** below.

## Step 3 — Mandatory Worker Megaphone Startup Block (Embed in Every W1 Brief)

Include this exact block in every W1 worker brief so the Integrator can issue live course corrections or a 1-strike warning without needing an interactive `x9bus` channel:

```markdown
### Integrator Megaphone (One-Way Steering Channel)

- At turn 0, start one non-blocking background watcher addressed to your tracked run id (stdin closed, bounded timeout, auto-exits when your worker exits):
  `uv run ~/.agents/skills/x9eval/scripts/x9eval_ops.py watch-inbox --run-id "$VIBECRAFTED_RUN_ID" --until-event --timeout 1800 </dev/null`
- You do NOT attach to interactive `x9bus` channels (1–9) and you do NOT need to reply verbally.
- If the watcher wakes with an Integrator message (course correction or 1-strike warning):
  1. Read the instruction and adjust immediately.
  2. Acknowledge receipt: `vibecrafted message --run-id "$VIBECRAFTED_RUN_ID" --ack <MESSAGE_ID>` (or `x9run message ...`).
  3. Re-arm `watch-inbox --until-event --timeout 1800 </dev/null` if more work remains.
- Before your final checkpoint commit, check once for any unacknowledged notice:
  `vibecrafted message --run-id "$VIBECRAFTED_RUN_ID" --receive`
```

## Step 4 — Preflight Gate Before `x9eval`

Run before launching any 9-model wave:

```bash
uv run ~/.agents/skills/x9eval/scripts/x9eval_ops.py preflight \
  --repo /path/to/repo \
  --plans /path/to/plans/band-1 /path/to/plans/band-2 \
  --output /tmp/x9eval-preflight.json
```

Proceed to `x9eval` only when `ready: true` (`errors: 0`).
