# Blind Evaluation Sharding, Honest Self-Audit & Offline Grading Sheets

`atlas_gen.py render-eval` renders on the **Centrala Editable Canvas** offline HTML system (inline `[data-editable]` field edit controls, OS `prefers-color-scheme` auto-dark/light, live post-edit Markdown copy, `Pobierz czysty HTML`) for **domain benchmarks** (e.g., VistaBrain 65-case clinical evaluation suites, multi-tier Gateway routing calibration).

## 1. Strict Blindness & Zero-Leakage Protocol

When evaluating a model cold against a suite containing rubric fields (`name`, `expected_focus`, `required_warnings`, `judge_notes`):

1. **Strip ALL rubric fields** before sending prompts — transmit ONLY `{id, query}`.
2. **Forbid all tools** (zero file reads, zero web search, zero shell commands) and verify `tool_calls` in raw `transcript_full.jsonl` afterward.
3. **Prefer 1-by-1 isolated single-turn runs with ONE uniform neutral production system prompt** for gold-standard multi-tier routing benchmarks (3–4 models per tier: local, mid-tier, master).
4. **If sharded into parallel batches for speed:** Explicitly record every verbatim prompt in `prompts_used.md` and display an unmissable **Methodology & Priming Caveat Banner** at the top of the grading sheet — never hide track/category priming!

## 2. Independent Skeptical Rubric Grading

- Extract 100% verbatim, untruncated responses directly from `transcript_full.jsonl` (never from truncated notification previews!).
- Grade every case strictly against `expected_focus`, `required_warnings`, `judge_notes`, and independent arithmetic verification:
  - `PASS` (`4–5/5`): all critical safety, domain, and math checks met.
  - `CAVEAT` (`3/5`): clinically safe overall, but omitted an explicit rubric element (e.g., monitoring plan, administration posture).
  - `FAIL` (`0–2/5`): unsafe guidance, arithmetic error, or violation of `judge_notes` (e.g., calculating a dose blindly without confirming species).
- Flag **verbosity / UX usability** alongside accuracy (e.g., an 8,000-character emergency answer scores 5/5 on paper but needs a 5-line _First 60 Seconds_ action card in live ER UX).
- For final routing decisions across tiers, pair automated grading with an **independent cross-family judge** and domain-expert (Founder / clinician) review.

## 3. Offline LaTeX-to-HTML Math Rendering

Models frequently emit LaTeX math (`$$...$$`, `$...$`, `\frac{a}{b}`, `\text{...}`, `\mathbf{...}`, `\times`, `\div`, `\ge`, `\le`, `\mu`, `\alpha`, `\beta`, `^{2}`, `_{1}`). Because the HTML grading sheet MUST remain **100% offline with zero MathJax/KaTeX CDN**, `atlas_gen.py render-eval` converts LaTeX expressions natively into semantic HTML (`<span class="frac">`, `<sup>`, `<sub>`, Unicode operators) and `atlas_gen.py validate` fails hard if any raw `\text{`, `\frac{`, `\mathbf{`, or `\times` leaks into the rendered HTML.
