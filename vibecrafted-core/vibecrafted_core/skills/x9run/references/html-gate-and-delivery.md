# Stage 1.5 HTML Gate: Design System, Simplification Law & Delivery Contract

`render-atlas` and `render-eval` both render on the offline **Centrala Editable Canvas**
shell: compact monochrome square cards (`#ffffff` / `#050505` + `#ff0000` accents),
`Geist` / `Geist Mono` / `Departure Mono` system fallbacks, automatic OS `prefers-color-scheme`
light/dark detection persisted via shared `centrala_theme_v1`, inline `[data-editable]` field
edit/save/delete buttons (`✎` / `✓` / `×`), live post-edit **Copy as markdown · po edycji**,
**Pobierz czysty HTML**, and **Kopiuj decyzje** / **Kopiuj werdykt** controls.

## 1. Zero-CDN 100% Offline Editorial Law

Every HTML artifact produced by `vc-extract-atlas` MUST be a **single self-contained `.html` file**:

- **Zero external URLs:** No Google Fonts `<link>`, no unpkg/jsdelivr `<script>`, no external CSS or images. Opening the file completely offline on an air-gapped Mac must render identically.
- **System-first editorial typography:**
  - Display: `"Fraunces", "Iowan Old Style", "Palatino Linotype", Georgia, serif`
  - Sans: `"Manrope", -apple-system, BlinkMacSystemFont, "SF Pro Text", "Segoe UI", system-ui, sans-serif`
  - Mono: `"JetBrains Mono", "SF Mono", ui-monospace, Menlo, Consolas, monospace`
- **No "panel-on-panel" chrome:** Maximum 1 level of hairline card border (`1px solid var(--border)`), calm editorial rhythm, high legibility.
- **Syntax-verified JS:** Every inline `<script>` MUST pass `node --check` with exit code `0` before delivery.

## 2. Four Mineral Shades (Legacy Eval Compatibility)

The legacy Mineral Editorial render-eval surface ships with an instant 4-shade
switcher persisted in localStorage. render-atlas instead uses its documented
Centrala light/dark control.

| Shade Key       | Label             | Mode               | `--bg`    | `--surface` | `--ink`   | `--accent` | `--teal`  | `--terra` |
| --------------- | ----------------- | ------------------ | --------- | ----------- | --------- | ---------- | --------- | --------- |
| `travertine`    | **Trawertyn**     | Light (warm stone) | `#d9d3cd` | `#e5e0da`   | `#0d0d0c` | `#816628`  | `#27635c` | `#864435` |
| `limestone`     | **Wapień**        | Light (cool stone) | `#ded9d3` | `#eae6e1`   | `#0d0d0c` | `#816628`  | `#28655d` | `#874536` |
| `soft-graphite` | **Miękki grafit** | Dark (calm cool)   | `#1b1b1d` | `#232326`   | `#f4efe4` | `#c9a554`  | `#65b5ab` | `#df917b` |
| `warm-charcoal` | **Ciepły węgiel** | Dark (warm dark)   | `#201f1e` | `#282624`   | `#f4efe4` | `#ccaa5a`  | `#68b8ae` | `#e2957f` |

## 3. The Simplification Law (V2 Standard)

Design constraint: a large atlas of granular checkboxes creates cognitive paralysis. Structure every Extraction Atlas into **4 scannable sections** readable in 3–5 minutes:

1. **Hero & Key Metrics (4 KPI tiles)** — what changes, how many waves/bands, P0 blockers caught, warm sessions ready.
2. **Cross-Cutting Binding Contracts (Optional, 1–2 sections)** — e.g., AI Routing Matrix (`task → alias → fallback → local`) and honest Runtime/Engine Audit (_What is great_ vs _Hard limits_).
3. **0–3 High-Leverage Product Decisions (`D1..DN`)** — genuine product/business/user-facing/Class-1 radio choices with explicit engineering recommendation pre-selected plus an optional comment box (omitted when 0 genuine product decisions exist).
4. **3–6 Band Cards (in execution order)** — each card carries:
   - Wave badge + recommended slot count + bug count + AI routing strip
   - Interactive verdict buttons (`Zatwierdzam` / `Z poprawką` / `Na później`)
   - Two balanced columns: _Bierzemy i przebudowujemy_ vs _Świadomie tniemy (OUT)_ + _Atomowe Cuty (3–4)_
   - Collapsible `<details>` block holding forensic bugs & `file:line` anchors (out of the way until clicked!)
   - One-line note input
   - Sticky top-right **`Kopiuj decyzje`** button exporting clean Markdown to clipboard.

### 3.1 Product-Only Gate (Zero Engineering-Trivia Padding)

This rule is non-negotiable for every Phase 0.5 / Integrated Decision Atlas:

- **Product & Class-1 only (target 0–3 cards):** Decision Cards are strictly reserved for genuine **product, business, user-facing, or Class-1 approval** decisions (pricing, UX behavior, scope cuts, public releases, irreversible deletes).
- **Principal Engineer owns engineering choices:** Bug fixes, CI repair, PR consolidation/rebase order, internal refactors, model/slot routing, dependency hygiene, and test/skill sync belong to the Principal Engineer. Decide them autonomously, launch Class-0 execution immediately, and present them in a **read-only Execution Plan table** — never pad the atlas with fake votes like _"fix bug vs leave broken"_.
- **Zero-decision case:** If there are **0 genuine product decisions**, do not invent filler cards to populate `#decisions`. Emit a concise **Execution Brief / Status view** instead.

## 4. HTML Delivery Contract

Generating an HTML file on disk and mentioning a relative filename is **incomplete delivery**. Every HTML gate artifact MUST be delivered via all three steps (automated by `atlas_gen.py deliver`):

1. **Browser focus:** `open /abs/path/to/ARTIFACT.html` (macOS) so the reviewer sees it immediately.
2. **Active channel reply (`x9say`):** Concise spoken/text summary containing the **exact full clickable absolute path** (invoked via `subprocess.run` argv array — never shell interpolation with backticks or double quotes!).
3. **Delivery inbox pin (`x9bus --send --to 10`):** Persistent clickable absolute paths for both HTML and Markdown twins in the delivery inbox (channel 10) so the reviewer can re-open them later from the `x9bus` window.
