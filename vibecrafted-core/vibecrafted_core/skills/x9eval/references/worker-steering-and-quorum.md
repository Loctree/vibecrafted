# One-Way Megaphone Steering, 1-Strike Fair Warning & Adaptive Quorum

## Design Principle: Megaphone, Not Walkie-Talkie (Founder decision, 2026-11-19)

Interactive agents on `x9bus` hold a numbered voice channel (`1–9`) for two-way conversation with the Founder. Headless `x9eval` workers do **not** need a channel, a voice, or a two-way conversation:

- The Integrator already knows every worker's tracked **`run_id`** (`VIBECRAFTED_RUN_ID` / `X9RUN_RUN_ID`), exported automatically into the worker environment by `vibecrafted` / `x9run`.
- `vibecrafted message --run-id <id> --file <path> --idempotency-key <key> --json` already writes durable run-addressed messages into `$VIBECRAFTED_HOME/control_plane/messages/msg-*.json` (plus Codex native `queue --thread` and Claude `monitor_lane` stdin push when active).
- Every worker arms a lightweight one-way waiter at turn 0 as a background task:

```bash
uv run ~/.agents/skills/x9eval/scripts/x9eval_ops.py watch-inbox \
  --run-id "$VIBECRAFTED_RUN_ID" \
  --until-event \
  --timeout 1800 </dev/null
```

When the Integrator sends a message to `<run_id>`, `watch-inbox` prints the JSON payload (including the exact `--ack` command) and exits `0`, triggering the provider's native background-task notification across Claude, Codex, and AGY alike. If the worker process exits first (or becomes a zombie awaiting pipe drain), `watch-inbox` detects parent/worker termination via `meta.json` `worker_pid` + `ppid` polling and auto-exits within `<1s` so headless dispatcher stdout pipes never wedge.

## 1-Strike Fair Warning Policy ("Upomnienie")

Throwing away an otherwise strong worker over a single minor slip (such as checking `swift package --version` or `cargo --version`) wastes compute and is unfair when a single correction keeps the run clean.

| Event                                                                                                                                                  | Severity  | Integrator Action                                                                                                                                                                                      |
| ------------------------------------------------------------------------------------------------------------------------------------------------------ | --------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| Minor probe (`swift --version`, `swift package --version`, `cargo --version`, `pytest --version`) with zero build/test artifacts                       | `minor`   | Issue **Warning 1/1** via `x9eval_ops.py warn-worker --run-id <id> --reason "..." --apply` (`idempotency_key = x9eval:warn:1:<run_id>`). Worker ACKs and continues cleanly.                            |
| Second violation after Warning 1/1                                                                                                                     | `repeat`  | **Automatic disqualification.** `warn-worker` refuses a 2nd warning (`exit 2`, `verdict = disqualified_repeat_violation`).                                                                             |
| Major embargo breach (running `swift build/test`, `pytest`, `mypy`, `cargo build/test`, authoring test files, or generating `.venv`/`.build`/`target`) | `major`   | **Disqualified in W2** (`embargo_verdict = disqualified_embargo`) — its architecture may have been steered by local compilation/testing.                                                               |
| Worker already stopped before warning could be delivered live                                                                                          | `stopped` | `warn-worker` reports `transport = stopped_resume_fallback` and outputs the exact `vibecrafted resume <agent> --run-id <id>` command (executed only if `--allow-resume --apply` is explicitly passed). |

## Adaptive Quorum Rules

A 9-model wave exists specifically to absorb isolated provider flakiness (rate limits, `print_timeout`, or a single disqualified run) without stalling delivery:

- **PASS quorum (default):** `>= 3` eligible completed runs with `commits_ahead > 0` spanning **`>= 2` distinct model families** (`claude`, `codex`, `agy`).
- **BELOW_QUORUM (HARD STOP):** Fewer than 3 eligible candidates, only 1 model family surviving, or `0/9` matching the wire contract.
  - Do **not** silently force-pick a broken cut or launch unlimited retries.
  - Stop, write the `audit-wave` report, and present findings + proposed 1-shot recovery plan to the Founder.

## `x9run` Forward Compatibility

`scripts/x9eval` and `scripts/x9eval_ops.py` both resolve `x9run` ahead of `vibecrafted` (`X9RUN_HOME` ahead of `VIBECRAFTED_HOME`, `x9run` CLI ahead of `vc-workflow`/`vibecrafted`). As `vibecrafted` completes its rename into `x9run`, the skill continues operating without changing any command signatures.
