# Stage 2 & Stage 3: High-Level Conceptual Specs & Professor Warm-Session Resume

## 1. Stage 2 — What Goes Into a Conceptual Spec (And What Stays Out)

Stage 2 bridges Founder-approved Stage 1.5 scope into Stage 3 Cold-Eyes Professors.

**INCLUDE (mandatory):**

- **Product outcomes & user flows** in plain, unambiguous language (what the clinician/user experiences).
- **Binding Founder doctrine** quoted or attributed accurately (Charter §0 Truth of Source — never invent Founder decisions).
- **Exact donor repository pointers** (read-only path + key files/symbols to study for domain intent and legacy bugs NOT to repeat).
- **Exact target repository integration seams** (where the feature attaches in the living codebase, existing crates/stores/protocols to reuse).
- **Non-negotiable invariants** (security boundaries, privacy/RODO rules, wire contracts like `/v1/responses` + `previous_response_id` + prefix stability, Polish glossary rules, zero-silencer law).
- **Explicit OUT-of-scope cuts** so Professors do not resurrect deleted legacy bloat.

**EXCLUDE (strictly forbidden in Stage 2):**

- Pre-authored Rust `struct` / `enum` definitions or TypeScript interfaces (unless frozen in a cross-band wire contract).
- Hardcoded internal filenames or line-by-line pseudocode.
- Low-level implementation micromanagement — **that is the Professor's job**. Professors enter the live codebase cold with `loctree-mcp` and architect the cleanest seams themselves.

## 2. Stage 3 — Cold-Eyes Professors & `professor_sessions.json`

Launch one independent `vc-scaffold` Professor per band, rotating across model families (Claude, Codex, AGY):

```bash
vibecrafted scaffold claude --model claude-fable-5-2 --file /path/to/stage2-band-3.md
```

Immediately record every launched Professor in `scaffolds/professor_sessions.json`:

```json
[
  {
    "band": "band-3",
    "agent": "claude",
    "model": "claude-fable-5-2",
    "run_id": "scaf-261128-150126-38834",
    "state": "parked",
    "vc_session_id": "01a22276-...",
    "provider_native_session_id": "c9121e3b-6d95-4d69-afef-67b16bd80d8b",
    "worktree": "/path/to/worktree"
  }
]
```

## 3. Warm-Session Resume Law (Preserve Prompt Cache!)

If a Professor must be paused or revised after a Founder scope change:

1. Extract `provider_native_session_id` from `~/.vibecrafted/control_plane/runtime_runs/<run_id>/meta.json` (key `provider_session_id` / `agent_session_id`).
2. Save it in `professor_sessions.json` before parking.
3. Resume on that exact native session (`--session <provider_native_session_id>`) with a concise delta prompt carrying the Founder's confirmed Stage 1.5 decisions.
4. **Never spawn a fresh cold session** when a warm, oriented session already holds the repo's context in prompt cache.

## 4. Professor Output Contract (Handoff to `x9eval`)

Every Professor brief (`briefs/band-<N>.md`) MUST satisfy:

- YAML frontmatter **omits `agent:`** (required for multi-provider `x9eval` fan-out).
- Explicit **3–4 coarse Atomic Cut commits** table specifying exact scope and commit boundaries per cut so W2 Integrator can cherry-pick across models cleanly.
- Explicit **`COMPILE_EMBARGO`** block naming forbidden build/test commands for workers.
- Explicit **1-way megaphone startup block** (`x9eval_ops.py watch-inbox --run-id "$VIBECRAFTED_RUN_ID" --until-event`).
- Validated by `uv run ~/.agents/skills/x9eval/scripts/x9eval_ops.py preflight` with `errors: 0` before W1 launch.
