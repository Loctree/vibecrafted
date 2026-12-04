# Worked Example — `screenscribe` `3 × 9` Wave Under `COMPILE_EMBARGO` (2026-11-15)

Real production execution distilled into `x9eval` (Repository: `vetcoders/screenscribe`, branch `feat/real-deployment-capability`, baseline `61a9842715766f1b24b02a9e75c01e537f5db510`).

## 1. Gate 0 & Phase 0–1 (Spec → Cold Scaffold)

- **Gate 0 verdict:** Passed (3 disjoint architectural bands spanning Swift 6 macOS App Store client, FastAPI multi-tenant Cloud SaaS + Stripe/StoreKit 2 JWS, and CLI publish handoff — far above the <= 10 min single-agent threshold).
- **Phase 0:** Integrator authored `SHARED_WIRE_CONTRACT.md` + 3 band seeds with zero overlapping file paths.
- **Phase 1:** Dispatched 3 independent `vc-scaffold` scouts (`gemini-4-hydrogen-xhigh`, cold context) to inspect the repo and generate 3 executable briefs (`w1-01_*.md`, `agent:` omitted).

## 2. W0–W1 (`3 × x9eval = 27` Isolated Worktrees, Grade B `COMPILE_EMBARGO`)

- **Settlement:** `26 / 27` completed with reports (`1 / 27` hit `print_timeout` with 0 commits — absorbed by adaptive quorum).
- **Embargo Audit (`W2`):** `25 / 26` maintained 100% embargo discipline; `1 / 26` (`work-261115-132748-07886`, Band 1) executed `swift package --version` (captured cleanly by `x9eval_ops.py audit-wave`).
- **Selected Winners (1 per band):** Cherry-picked cleanly with zero merge conflicts and original worker `Authored-By:` preserved.

## 3. W2 Integrator Seam Reconciliation & Test Authorship (Zero Compiles Yet)

- Caught a critical cross-band wire seam statically before compiling: `json_report.py` omitted `duration_seconds`/`language`, so Band 3 emitted `null` fields that Band 2's `PublishManifest` originally rejected as `422`.
- Reconciled Bearer-to-cookie bridge for `WKWebView`, dual-track `ffmpeg amix`, chunked `413` body cap, and Guideline 5.1.1(v) account deletion.
- Authored 9 Swift 6 test suites (`macos/Tests/ScreenscribeTests/`) + `scripts/verify_macos.sh` + 9 Python Cloud/CLI/E2E test suites (`tests/`).
- Recorded **`attestation = W2_STRUCTURALLY_CLOSED`** at `0ff1ac57f18128db99ad6c2daaccba1ddbfc4748`.

## 4. W3 Raw First-Compile Telemetry (Unedited Tree, ~16,000+ LOC)

| Command (first unedited run)                     | Exit Code | Result                                                                            |
| ------------------------------------------------ | --------: | --------------------------------------------------------------------------------- |
| `swift build --package-path macos`               |   **`0`** | **0 errors, 0 warnings** (`11.13 s`) across all 28 Swift 6 files                  |
| `swift build --build-tests --package-path macos` |   **`0`** | **0 errors, 4 warnings** (`#UnnecessaryEffectMarker`) across 9 Swift 6 test files |
| `uv run mypy screenscribe`                       |       `1` | **2 type errors in 1 / 98 files** (`billing.py` narrowing); 97/98 clean           |
| `uv run ruff check screenscribe tests`           |       `1` | **6 minor lint nits** (0 logic/security defects)                                  |
| `uv run ruff format --check screenscribe tests`  |       `1` | 24 files needed line wrapping                                                     |

## 5. W4 Final Receipts (`b7fe911bf77a8ba7ec5d49509ae426d09c765e5e`)

- `bash scripts/verify_macos.sh` → **`RESULT: MACOS_READY`** (`15/15` Swift 6 tests in `7` suites, `0` warnings).
- `make verify` (`ss_verify.py`) → **`RESULT: READY`** (`11/11 ✔`, coverage `>= 80%`, `bandit` + `semgrep` + `detect-secrets` clean with zero silencers).
- Live TCP subprocess E2E (`screenscribe.cloud serve` ↔ `screenscribe publish --json`) → `LIVE_LOOPBACK_E2E_OK` (`402` pre-sub, `201` paid, `/r/{share_id}` `200`, HTTP `206` Range video stream, `report.json` `200`).
