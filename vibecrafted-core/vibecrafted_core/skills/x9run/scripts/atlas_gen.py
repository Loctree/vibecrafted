#!/usr/bin/env python3
"""Vibecrafted Extract-Atlas & Blind Eval HTML Generator CLI (stdlib-only).

Subcommands:
  init-atlas    Write a starter atlas.json file.
  render-atlas  Render a 100% offline 4-mineral-shade Extraction Atlas HTML (+ optional MD).
  render-eval   Render a 100% offline 4-mineral-shade Blind Eval Grading Sheet HTML (+ optional MD).
  validate      Check zero external CDNs, zero raw LaTeX leaks, valid inline JS (`node --check`).
  deliver       Open HTML in browser (focused) + optionally send clickable path via x9say / x9bus.

All outputs are written to explicit file paths; stdout returns a concise JSON receipt.
"""

from __future__ import annotations

import argparse
import base64
import html
import json
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
from html.parser import HTMLParser
from typing import Any

SKILL_ROOT = pathlib.Path(__file__).resolve().parent.parent
EDITORIAL_BASE_TEMPLATE = SKILL_ROOT / "templates" / "atlas-editorial.base.html"
CENTRALA_BASE_TEMPLATE = SKILL_ROOT / "templates" / "atlas-centrala.base.html"
DECISION_CLASS_LABELS = {"product": "PRODUKT", "class1_boundary": "GRANICA KLASY 1"}

RAW_LATEX_PATTERNS = (
    r"\\text\{",
    r"\\frac\{",
    r"\\mathbf\{",
    r"\\mathrm\{",
    r"\\times\b",
    r"\\div\b",
    r"\\mu\b",
    r"\\implies\b",
)

# Inline script blocks: any case, optional attributes, and an end tag that may
# carry whitespace or junk before its `>` (`</script >`, `</script\t\n bar>`),
# as the HTML parser accepts them.
SCRIPT_BLOCK_PATTERN = re.compile(
    r"<script\b([^>]*)>([\s\S]*?)</script\b[^>]*>", re.IGNORECASE
)
_SCRIPT_SRC_ATTR = re.compile(r"\bsrc\s*=", re.IGNORECASE)
_SCRIPT_TYPE_ATTR = re.compile(r"""\btype\s*=\s*["']?([^"'\s>]+)""", re.IGNORECASE)


def _is_inline_javascript(attrs: str, body: str) -> bool:
    """True when a script block is inline JS that `node --check` can parse."""
    if _SCRIPT_SRC_ATTR.search(attrs) or not body.strip():
        return False
    kind = _SCRIPT_TYPE_ATTR.search(attrs)
    if kind is None:
        return True
    return kind.group(1).lower() in {
        "module",
        "text/javascript",
        "application/javascript",
    }


EXTERNAL_ASSET_PATTERN = re.compile(
    r"""(?:src|href)\s*=\s*["']https?://|@import\s+url\(\s*["']?https?://""",
    re.IGNORECASE,
)


# ---------------------------------------------------------------------------
# Offline LaTeX -> HTML & Markdown -> HTML converter (zero external deps)
# ---------------------------------------------------------------------------


def clean_latex_expr(expr: str) -> str:
    """Convert common clinical/math LaTeX expressions to clean semantic HTML."""
    s = expr.strip()

    def replace_cmd(
        text: str, cmd: str, wrap_open: str = "", wrap_close: str = ""
    ) -> str:
        pat = re.compile(r"\\" + cmd + r"\{([^{}]*)\}")
        while True:
            new = pat.sub(lambda m: f"{wrap_open}{m.group(1)}{wrap_close}", text)
            if new == text:
                break
            text = new
        return text

    frac_pat = re.compile(
        r"\\frac\{([^{}]*(?:\{[^{}]*\}[^{}]*)*)\}\{([^{}]*(?:\{[^{}]*\}[^{}]*)*)\}"
    )
    for _ in range(3):
        s = frac_pat.sub(
            lambda m: (
                '<span class="frac">'
                f'<span class="num">{m.group(1)}</span>'
                f'<span class="den">{m.group(2)}</span>'
                "</span>"
            ),
            s,
        )

    s = replace_cmd(s, "mathbf", "<strong>", "</strong>")
    s = replace_cmd(s, "text", "", "")
    s = replace_cmd(s, "mathrm", "", "")
    s = replace_cmd(s, "operatorname", "", "")

    replacements = [
        (r"\\implies\b|\\Rightarrow\b", "⇒"),
        (r"\\times\b", "×"),
        (r"\\cdot\b", "·"),
        (r"\\div\b", "÷"),
        (r"\\pm\b", "±"),
        (r"\\ge\b|\\geq\b", "≥"),
        (r"\\le\b|\\leq\b", "≤"),
        (r"\\approx\b", "≈"),
        (r"\\neq\b|\\ne\b", "≠"),
        (r"\\rightarrow\b|\\to\b", "→"),
        (r"\\leftarrow\b", "←"),
        (r"\\mu\b", "µ"),
        (r"\\alpha\b", "α"),
        (r"\\beta\b", "β"),
        (r"\\gamma\b", "γ"),
        (r"\\Delta\b", "Δ"),
        (r"\\delta\b", "δ"),
        (r"\\circ\b", "°"),
        (r"\\,|\\;|\\:|\\ ", " "),
        (r"\\left\b|\\right\b", ""),
        (r"\\%", "%"),
    ]
    for pat, rep in replacements:
        s = re.sub(pat, rep, s)

    s = re.sub(r"\^\{([^{}]+)\}", r"<sup>\1</sup>", s)
    s = re.sub(r"_\{([^{}]+)\}", r"<sub>\1</sub>", s)
    s = re.sub(r"\^([0-9+\-°])", r"<sup>\1</sup>", s)
    s = re.sub(r"_([0-9a-zA-Z]+)\b", r"<sub>\1</sub>", s)
    s = s.replace("{", "").replace("}", "")
    return s.strip()


def render_inline(text: str) -> str:
    code_slots: list[str] = []

    def save_code(m: re.Match[str]) -> str:
        code_slots.append(f"<code>{html.escape(m.group(1))}</code>")
        return f"\x00CODE{len(code_slots) - 1}\x00"

    text = re.sub(r"`([^`]+)`", save_code, text)

    math_slots: list[str] = []

    def save_math(m: re.Match[str]) -> str:
        rendered = clean_latex_expr(m.group(1))
        math_slots.append(f'<span class="math-inline">{rendered}</span>')
        return f"\x00MATH{len(math_slots) - 1}\x00"

    text = re.sub(r"\$([^$\n]+?)\$", save_math, text)
    text = html.escape(text)
    text = re.sub(r"\*\*\*([^*]+)\*\*\*", r"<strong><em>\1</em></strong>", text)
    text = re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", text)
    text = re.sub(r"(?<!\w)\*([^*\n]+)\*(?!\w)", r"<em>\1</em>", text)
    text = text.replace("-&gt;", "→").replace("&lt;-", "←")

    for i, val in enumerate(math_slots):
        text = text.replace(f"\x00MATH{i}\x00", val)
    for i, val in enumerate(code_slots):
        text = text.replace(f"\x00CODE{i}\x00", val)
    return text


def md_to_html(md: str) -> str:
    blocks: list[str] = []

    def save_bmath(m: re.Match[str]) -> str:
        blocks.append(f'<div class="math-block">{clean_latex_expr(m.group(1))}</div>')
        return f"\n\x00BMATH{len(blocks) - 1}\x00\n"

    md = re.sub(r"\$\$([\s\S]*?)\$\$", save_bmath, md)
    lines = md.splitlines()
    out: list[str] = []
    in_ul = False
    in_ol = False
    in_table = False
    in_code = False
    code_buf: list[str] = []
    table_buf: list[str] = []

    def close_lists() -> None:
        nonlocal in_ul, in_ol
        if in_ul:
            out.append("</ul>")
            in_ul = False
        if in_ol:
            out.append("</ol>")
            in_ol = False

    def flush_table() -> None:
        nonlocal in_table, table_buf
        if not table_buf:
            return
        out.append('<div class="md-table-wrap"><table class="md-table">')
        header_done = False
        for row_raw in table_buf:
            cells = [c.strip() for c in row_raw.strip().strip("|").split("|")]
            if all(re.match(r"^:?-{2,}:?$", c) for c in cells if c):
                continue
            if not header_done:
                out.append(
                    "<thead><tr>"
                    + "".join(f"<th>{render_inline(c)}</th>" for c in cells)
                    + "</tr></thead><tbody>"
                )
                header_done = True
            else:
                out.append(
                    "<tr>"
                    + "".join(f"<td>{render_inline(c)}</td>" for c in cells)
                    + "</tr>"
                )
        out.append("</tbody></table></div>")
        table_buf = []
        in_table = False

    for line in lines:
        stripped = line.strip()
        if stripped.startswith("```"):
            close_lists()
            flush_table()
            if in_code:
                out.append(
                    f'<pre class="md-pre"><code>{html.escape(chr(10).join(code_buf))}</code></pre>'
                )
                code_buf = []
                in_code = False
            else:
                in_code = True
            continue
        if in_code:
            code_buf.append(line)
            continue
        if stripped.startswith("|") and "|" in stripped[1:]:
            close_lists()
            in_table = True
            table_buf.append(stripped)
            continue
        if in_table:
            flush_table()
        if not stripped:
            close_lists()
            continue
        if re.match(r"^\x00BMATH\d+\x00$", stripped):
            close_lists()
            out.append(blocks[int(stripped[6:-1])])
            continue
        if re.match(r"^-{3,}$", stripped):
            close_lists()
            out.append('<hr class="md-hr" />')
            continue
        hm = re.match(r"^(#{2,6})\s+(.*)$", stripped)
        if hm:
            close_lists()
            lvl = min(len(hm.group(1)) + 1, 6)
            out.append(f"<h{lvl} class='ans-h'>{render_inline(hm.group(2))}</h{lvl}>")
            continue
        bm = re.match(r"^>\s?(.*)$", stripped)
        if bm:
            close_lists()
            out.append(
                f"<blockquote class='ans-bq'>{render_inline(bm.group(1))}</blockquote>"
            )
            continue
        ulm = re.match(r"^[-*•]\s+(.*)$", stripped)
        if ulm:
            if in_ol:
                out.append("</ol>")
                in_ol = False
            if not in_ul:
                out.append("<ul>")
                in_ul = True
            out.append(f"<li>{render_inline(ulm.group(1))}</li>")
            continue
        olm = re.match(r"^\d+[.)]\s+(.*)$", stripped)
        if olm:
            if in_ul:
                out.append("</ul>")
                in_ul = False
            if not in_ol:
                out.append("<ol>")
                in_ol = True
            out.append(f"<li>{render_inline(olm.group(1))}</li>")
            continue
        close_lists()
        out.append(f"<p>{render_inline(stripped)}</p>")

    close_lists()
    flush_table()
    result = "\n".join(out)
    for idx, block in enumerate(blocks):
        result = result.replace(f"\x00BMATH{idx}\x00", block)
    return result


# ---------------------------------------------------------------------------
# Shell template filler & static validator
# ---------------------------------------------------------------------------


def render_shell(
    *,
    title: str,
    topbar_title: str,
    topbar_sub: str,
    nav_links_html: str,
    export_label: str = "",
    export_controls: str = "",
    main_html: str,
    footer_left: str,
    extra_css: str,
    shade_key: str,
    script_body: str,
    markdown: str = "",
    template: pathlib.Path = EDITORIAL_BASE_TEMPLATE,
) -> str:
    shell = template.read_text(encoding="utf-8")
    tokens = {
        "{{MARKDOWN_JSON}}": json.dumps(
            base64.b64encode(markdown.encode("utf-8")).decode("ascii")
        ),
        "{{TITLE}}": html.escape(title),
        "{{TOPBAR_TITLE}}": html.escape(topbar_title),
        "{{TOPBAR_SUB}}": html.escape(topbar_sub),
        "{{NAV_LINKS}}": nav_links_html,
        "{{EXPORT_LABEL}}": html.escape(export_label),
        "{{EXPORT_CONTROLS}}": export_controls,
        "{{MAIN_HTML}}": main_html,
        "{{FOOTER_LEFT}}": footer_left,
        "{{EXTRA_CSS}}": extra_css,
        "{{SHADE_KEY_JSON}}": json.dumps(shade_key).replace("<", "\\u003c"),
        "{{SCRIPT_BODY}}": script_body,
    }
    placeholders = re.compile("|".join(map(re.escape, tokens)))
    return placeholders.sub(lambda match: tokens[match[0]], shell)


class _AtlasDecisionHTML(HTMLParser):
    """Track decision markup and the ancestry of the engineering section."""

    _VOID_TAGS = frozenset(
        [
            "area",
            "base",
            "br",
            "col",
            "embed",
            "hr",
            "img",
            "input",
            "link",
            "meta",
            "param",
            "source",
            "track",
            "wbr",
        ]
    )

    def __init__(self) -> None:
        super().__init__()
        self.chrome: str | None = None
        self.errors: list[str] = []
        self.engineering_stack: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes: dict[str, str | None] = {}
        for key, value in attrs:
            attributes.setdefault(
                key, value
            )  # HTML uses the first duplicate attribute.
        if tag == "html" and self.chrome is None:
            self.chrome = attributes.get("data-style") or "mineral"
        card = "dec-card" in (attributes.get("class") or "").split()
        if card and attributes.get("data-decision-class") not in DECISION_CLASS_LABELS:
            self.errors.append(
                ".dec-card requires data-decision-class=product or class1_boundary."
            )

        if self.engineering_stack or attributes.get("id") == "engineering-decisions":
            if card or (
                tag == "input" and (attributes.get("type") or "").lower() == "radio"
            ):
                self.errors.append(
                    "#engineering-decisions must contain no .dec-card or radio input."
                )
            if tag not in self._VOID_TAGS:
                self.engineering_stack.append(tag)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        # A trailing slash does not close non-void HTML elements.
        self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag: str) -> None:
        for index in range(len(self.engineering_stack) - 1, -1, -1):
            if self.engineering_stack[index] == tag:
                del self.engineering_stack[index:]
                break


def validate_html_content(html_text: str) -> dict[str, Any]:
    errors: list[str] = []
    warnings: list[str] = []

    if EXTERNAL_ASSET_PATTERN.search(html_text):
        errors.append(
            "External HTTP(S) asset/CDN reference detected — violates 100% offline law."
        )

    # Check raw LaTeX leaks outside <script>
    no_script = SCRIPT_BLOCK_PATTERN.sub("", html_text)
    leaked_latex = [pat for pat in RAW_LATEX_PATTERNS if re.search(pat, no_script)]
    if leaked_latex:
        errors.append(f"Raw LaTeX leaked into rendered HTML: {leaked_latex}")

    structure = _AtlasDecisionHTML()
    structure.feed(html_text)
    structure.close()
    if structure.chrome == "centrala":
        errors.extend(structure.errors)
    else:
        for shade in ("travertine", "limestone", "soft-graphite", "warm-charcoal"):
            if f'data-shade="{shade}"' not in html_text:
                errors.append(f"Missing required mineral shade: {shade}")

    scripts = [
        body
        for attrs, body in SCRIPT_BLOCK_PATTERN.findall(html_text)
        if _is_inline_javascript(attrs, body)
    ]
    js_checked = False
    if scripts:
        node = shutil.which("node")
        if node:
            for idx, js in enumerate(scripts):
                with tempfile.NamedTemporaryFile(
                    "w", suffix=".js", delete=False, encoding="utf-8"
                ) as tf:
                    tf.write(js)
                    tmp_path = pathlib.Path(tf.name)
                try:
                    res = subprocess.run(
                        [node, "--check", str(tmp_path)],
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    if res.returncode != 0:
                        errors.append(
                            f"Inline <script> #{idx} failed node --check: {res.stderr.strip()}"
                        )
                finally:
                    tmp_path.unlink(missing_ok=True)
            js_checked = True
        else:
            warnings.append("node binary not found on PATH; skipped JS syntax check.")

    return {
        "ok": len(errors) == 0,
        "errors": errors,
        "warnings": warnings,
        "js_checked": js_checked,
        "bytes": len(html_text.encode("utf-8")),
    }


# ---------------------------------------------------------------------------
# Subcommand: render-atlas
# ---------------------------------------------------------------------------

ATLAS_EXTRA_CSS = """
    .hero h1 { font-family: var(--font-display); font-size: 27px; font-weight: 600; margin: 0 0 8px; letter-spacing: -0.02em; }
    .hero p { margin: 0; color: var(--ink-2); font-size: 14.5px; max-width: 82ch; }
    .kpi-strip { display: grid; grid-template-columns: repeat(4, minmax(150px, 1fr)); gap: 10px; margin-top: 16px; }
    @media (max-width: 820px) { .kpi-strip { grid-template-columns: repeat(2, 1fr); } }
    .kpi { background: var(--bg); border: 1px solid var(--border); border-radius: var(--radius-ctrl); padding: 11px 13px; }
    .kpi-v { font-family: var(--font-display); font-size: 20px; font-weight: 600; line-height: 1.15; }
    .kpi-l { font-size: 12px; color: var(--ink-3); margin-top: 3px; }
    .table-wrap { overflow-x: auto; }
    table { width: 100%; border-collapse: collapse; font-size: 13.2px; }
    th, td { border-bottom: 1px solid var(--border); padding: 10px; text-align: left; vertical-align: top; }
    th { font-family: var(--font-mono); font-size: 11px; text-transform: uppercase; letter-spacing: 0.05em; color: var(--ink-3); background: var(--surface-2); }
    .alias-pill { background: var(--teal-wash); color: var(--teal); border: 1px solid var(--teal-line); font-weight: 700; padding: 2px 7px; }
    .tiny-muted { font-size: 11.5px; color: var(--ink-3); margin-top: 4px; }
    .p0-alert { margin-top: 12px; padding: 13px 16px; border-radius: var(--radius-ctrl); background: var(--terra-wash); border: 1px solid var(--terra-line); font-size: 13.5px; }
    .p0-alert strong { color: var(--terra); }
    .verdict-strip { margin-top: 12px; padding: 12px 15px; border-radius: var(--radius-ctrl); background: var(--accent-wash); border: 1px solid var(--accent-line); font-size: 13.5px; }
    .audit-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 14px; margin-top: 12px; }
    @media (max-width: 860px) { .audit-grid { grid-template-columns: 1fr; } }
    .audit-box { background: var(--bg); border: 1px solid var(--border); border-radius: var(--radius-ctrl); padding: 14px 16px; }
    .audit-box.good { border-color: var(--teal-line); }
    .audit-box.limit { border-color: var(--terra-line); }
    .audit-box h3 { margin: 0 0 8px; font-family: var(--font-display); font-size: 16.5px; }
    .audit-box.good h3 { color: var(--teal); }
    .audit-box.limit h3 { color: var(--terra); }
    .audit-box ul { margin: 0 0 0 18px; padding: 0; font-size: 13.5px; }
    .audit-box li { margin-bottom: 6px; }
    .dec-grid { display: grid; grid-template-columns: repeat(2, 1fr); gap: 14px; }
    @media (max-width: 920px) { .dec-grid { grid-template-columns: 1fr; } }
    .dec-card { background: var(--surface); border: 1px solid var(--border); border-radius: var(--radius-card); padding: 16px 18px; }
    .dec-head { display: flex; align-items: center; gap: 9px; margin-bottom: 6px; }
    .dec-badge { font-family: var(--font-mono); font-size: 12px; font-weight: 700; padding: 3px 8px; border-radius: 6px; background: var(--primary); color: var(--on-primary); }
    .dec-class { border: 1px solid var(--accent-line); color: var(--accent-text); font: 700 11px var(--font-mono); padding: 3px 7px; }
    .dec-impact { background: var(--surface-2); border-left: 2px solid var(--accent); color: var(--ink-2); font-size: 13px; margin: 8px 0; padding: 8px 11px; }
    #decision-count { color: var(--ink-2); font: 12px var(--font-mono); white-space: nowrap; }
    #engineering-decisions ul { margin: 0; padding-left: 1.2em; }
    .dec-head h3 { margin: 0; font-family: var(--font-display); font-size: 16.5px; }
    .dec-q { margin: 0 0 8px; font-size: 13.8px; font-weight: 500; }
    .dec-rec { font-size: 13px; color: var(--ink-2); background: var(--bg); border-left: 3px solid var(--accent); padding: 8px 11px; border-radius: 0 8px 8px 0; margin-bottom: 10px; }
    .dec-opts { display: flex; flex-direction: column; gap: 6px; margin-bottom: 10px; }
    .dec-opt { display: flex; align-items: flex-start; gap: 8px; font-size: 13px; cursor: pointer; }
    .dec-opt input { flex: 0 0 1rem; width: 1rem; height: 1rem; min-width: 1rem; margin-top: 3px; accent-color: var(--teal); }
    .band-card { background: var(--surface); border: 1px solid var(--border); border-radius: var(--radius-card); margin-bottom: 18px; overflow: hidden; scroll-margin-top: 76px; }
    .band-card.state-approve { border-color: var(--teal-line); }
    .band-card.state-adjust { border-color: var(--accent-line); }
    .band-card.state-defer { border-color: var(--terra-line); opacity: 0.85; }
    .band-head { display: flex; flex-wrap: wrap; gap: 12px; justify-content: space-between; align-items: flex-start; padding: 15px 18px; background: var(--surface-2); border-bottom: 1px solid var(--border); }
    .band-head-left { flex: 1; min-width: 280px; }
    .band-meta-row { display: flex; flex-wrap: wrap; gap: 6px; margin-bottom: 6px; }
    .wave-pill, .slots-pill, .bugs-pill { font-family: var(--font-mono); font-size: 11px; font-weight: 600; padding: 2px 8px; border-radius: var(--radius-pill); }
    .wave-pill { background: var(--primary); color: var(--on-primary); }
    .slots-pill { background: var(--accent-wash); border: 1px solid var(--accent-line); color: var(--accent-text); }
    .bugs-pill { background: var(--terra-wash); border: 1px solid var(--terra-line); color: var(--terra); }
    .band-head h2 { margin: 0 0 6px; font-family: var(--font-display); font-size: 19px; }
    .route-strip { font-size: 12.5px; color: var(--teal); font-family: var(--font-mono); }
    .verdict-group { display: inline-flex; gap: 6px; flex-wrap: wrap; }
    .v-btn { border: 1px solid var(--border-strong); background: var(--surface); color: var(--ink-2); font-size: 12px; font-weight: 600; padding: 6px 11px; border-radius: var(--radius-pill); cursor: pointer; }
    .v-btn[data-v="approve"].active { background: var(--teal); border-color: var(--teal); color: #fff; }
    .v-btn[data-v="adjust"].active { background: var(--accent); border-color: var(--accent); color: #fff; }
    .v-btn[data-v="defer"].active { background: var(--terra); border-color: var(--terra); color: #fff; }
    .band-summary { margin: 0; padding: 13px 18px 4px; font-size: 14px; color: var(--ink-2); }
    .band-cols { display: grid; grid-template-columns: 1.15fr 1fr; gap: 14px; padding: 12px 18px 14px; }
    @media (max-width: 900px) { .band-cols { grid-template-columns: 1fr; } }
    .col-box { background: var(--bg); border: 1px solid var(--border); border-radius: var(--radius-ctrl); padding: 13px 15px; }
    .right-stack { display: flex; flex-direction: column; gap: 12px; background: transparent; border: 0; padding: 0; }
    .sub-box { background: var(--bg); border: 1px solid var(--border); border-radius: var(--radius-ctrl); padding: 12px 14px; }
    .keep-box { border-color: var(--teal-line); }
    .drop-box { border-color: var(--terra-line); }
    .cuts-box { border-color: var(--accent-line); }
    .col-title { font-family: var(--font-mono); font-size: 11px; text-transform: uppercase; letter-spacing: 0.06em; color: var(--ink-3); font-weight: 700; margin-bottom: 8px; }
    .col-box ul, .sub-box ul, .sub-box ol { margin: 0 0 0 18px; padding: 0; font-size: 13.3px; }
    .col-box li, .sub-box li { margin-bottom: 6px; }
    .forensics-fold { padding: 0 18px 10px; font-size: 13px; color: var(--ink-2); }
    .forensics-fold summary { cursor: pointer; font-weight: 600; color: var(--terra); padding: 4px 0; }
    .forensics-fold ul { margin: 6px 0 0 18px; padding: 0; }
    .band-foot { padding: 0 18px 15px; }
    #routing .verdict-strip ul { margin: 6px 0 0 18px; padding: 0; }
"""


def _required_decision_text(item: dict[str, Any], key: str, location: str) -> str:
    value = item.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{location}.{key} must be a non-empty string.")
    return value.strip()


def _validate_atlas_decisions(
    data: dict[str, Any], meta: dict[str, Any]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    decisions = data.get("decisions", [])
    if not isinstance(decisions, list):
        raise TypeError("decisions must be an array.")
    move_hint = (
        "If this is an engineering decision, move it to engineering_decisions[]."
    )
    for index, item in enumerate(decisions):
        if not isinstance(item, dict):
            raise TypeError(f"decisions[{index}] must be an object.")
        location = f"decisions[{index}] ({item.get('id', '?')})"
        decision_class = item.get("decision_class")
        if (
            not isinstance(decision_class, str)
            or decision_class not in DECISION_CLASS_LABELS
        ):
            raise ValueError(
                f"{location} missing or invalid decision_class ('product' | 'class1_boundary'). "
                f"{move_hint}"
            )
        impact = item.get("owner_impact")
        if (
            not isinstance(impact, str)
            or not impact.strip()
            or impact.splitlines() != [impact]
        ):
            raise ValueError(
                f"{location} requires owner_impact as one plain sentence describing the "
                f"product, UX, cost or Class-1 impact. {move_hint}"
            )

    engineering = data.get("engineering_decisions", [])
    if not isinstance(engineering, list):
        raise TypeError("engineering_decisions must be an array.")
    author_family = (
        _required_decision_text(meta, "author_family", "meta").lower()
        if "author_family" in meta
        else None
    )
    operator = (
        _required_decision_text(meta, "operator", "meta").lower()
        if "operator" in meta
        else None
    )
    for index, item in enumerate(engineering):
        location = f"engineering_decisions[{index}]"
        if not isinstance(item, dict):
            raise TypeError(f"{location} must be an object.")
        for field in ("id", "title", "decision", "rationale"):
            _required_decision_text(item, field, location)
        scope = item.get("scope")
        if scope not in ("minor", "significant"):
            raise ValueError(f"{location}.scope must be 'minor' or 'significant'.")
        peers = item.get("peer_confronted", [])
        if not isinstance(peers, list):
            raise TypeError(f"{location}.peer_confronted must be an array.")
        eligible_peer = False
        for peer_index, entry in enumerate(peers):
            peer_location = f"{location}.peer_confronted[{peer_index}]"
            if not isinstance(entry, dict):
                raise TypeError(f"{peer_location} must be an object.")
            verdict = entry.get("verdict")
            if verdict == "STOP":
                raise ValueError(
                    f"{peer_location} has verdict STOP. Resolve it before rendering."
                )
            if verdict not in ("OK", "POPRAW"):
                raise ValueError(
                    f"{peer_location}.verdict must be 'OK', 'POPRAW' or 'STOP'."
                )
            peer = _required_decision_text(entry, "peer", peer_location).lower()
            if (
                peer in {"self", "me", "none", "n/a", "tbd", "todo", "ok"}
                or peer == operator
            ):
                raise ValueError(
                    f"{peer_location}.peer must identify an independent peer."
                )
            family = _required_decision_text(entry, "family", peer_location).lower()
            message_id = _required_decision_text(entry, "bus_message_id", peer_location)
            if len(message_id) < 6 or message_id.lower() in {
                "none",
                "n/a",
                "tbd",
                "todo",
                "placeholder",
                "manual",
            }:
                raise ValueError(
                    f"{peer_location}.bus_message_id must be a bus receipt of at least 6 characters."
                )
            if "channel" in entry and type(entry["channel"]) not in (str, int):
                raise ValueError(
                    f"{peer_location}.channel must be a string or integer."
                )
            eligible_peer |= family != author_family
        if scope == "significant" and not peers:
            raise ValueError(
                f"{location}.peer_confronted requires at least one OK or POPRAW review."
            )
        if scope == "significant" and not eligible_peer:
            raise ValueError(
                f"{location}.peer_confronted requires a cross-family OK or POPRAW review."
            )
    return decisions, engineering


def _render_engineering_decisions(
    decisions: list[dict[str, Any]], md: list[str]
) -> str:
    heading = "Decyzje inżynierskie Operatora — bez głosowania"
    md += [f"## {heading}", ""]
    rows = []
    for item in decisions:
        trail = []
        for entry in item.get("peer_confronted", []):
            review = (
                f"{entry['peer']} ({entry['family']}): {entry['verdict']} "
                f"[{entry['bus_message_id']}]"
            )
            if "channel" in entry:
                review += f" · {entry['channel']}"
            trail.append(review)
        md += [
            f"### {item['id']} — {item['title']}",
            f"- **Zakres:** {item['scope']}",
            f"- **Decyzja:** {item['decision']}",
            f"- **Uzasadnienie:** {item['rationale']}",
            *[f"- **Weryfikacja:** {review}" for review in trail],
            "",
        ]
        cells = "".join(
            f"<td>{html.escape(item[field])}</td>"
            for field in ("title", "decision", "rationale", "scope")
        )
        trail_html = (
            "<ul>"
            + "".join(f"<li>{html.escape(review)}</li>" for review in trail)
            + "</ul>"
            if trail
            else "—"
        )
        rows.append(
            f"<tr><td>{html.escape(item['id'])}</td>{cells}<td>{trail_html}</td></tr>"
        )
    return (
        '<section class="panel" id="engineering-decisions">'
        f'<h2 class="sec-title">{heading}</h2><div class="table-wrap"><table>'
        "<thead><tr><th>ID</th><th>Tytuł</th><th>Decyzja</th><th>Uzasadnienie</th>"
        f"<th>Zakres</th><th>Weryfikacja</th></tr></thead><tbody>{''.join(rows)}</tbody>"
        "</table></div></section>"
    )


def build_atlas(data: dict[str, Any]) -> tuple[str, str]:
    meta = data.get("meta")
    bands = data.get("bands")
    if not isinstance(meta, dict) or not isinstance(bands, list) or not bands:
        raise ValueError(
            "atlas input requires 'meta' object and non-empty 'bands' array"
        )
    for req in (
        "project",
        "title",
        "subtitle",
        "hero_heading",
        "hero_lead",
        "baseline_ref",
    ):
        if not meta.get(req):
            raise ValueError(f"atlas meta missing required field: {req}")

    decisions, engineering_decisions = _validate_atlas_decisions(data, meta)
    nav_links: list[str] = []
    sections: list[str] = []
    md: list[str] = [
        f"# {meta['title']}",
        "",
        f"> **Baseline:** `{meta['baseline_ref']}`"
        + (f" · **Donor:** `{meta['donor_ref']}`" if meta.get("donor_ref") else ""),
        "",
        meta["hero_lead"],
        "",
    ]

    def editable(
        block_id: str,
        content: str,
        start: int,
        *,
        css_class: str = "",
        no_delete: bool = False,
        prefix: str = "",
        section_id: str = "",
    ) -> str:
        # JS slices UTF-16 strings, including when a line contains non-BMP characters.
        def md_offset(lines: list[str]) -> int:
            return len("\n".join([*lines, ""]).encode("utf-16-le")) // 2

        tag = "section" if section_id else "div"
        section_attr = f' id="{section_id}"' if section_id else ""
        return (
            f'<{tag}{section_attr} class="{css_class}" data-editable="{html.escape(block_id)}" '
            f'data-md-start="{md_offset(md[:start])}" data-md-end="{md_offset(md)}"'
            + (f' data-md-prefix="{html.escape(prefix)}"' if prefix else "")
            + (" data-no-delete" if no_delete else "")
            + f'><div class="edit-content">{content}</div></{tag}>'
        )

    kpis_html = "".join(
        f'<div class="kpi"><div class="kpi-v">{html.escape(k["value"])}</div>'
        f'<div class="kpi-l">{html.escape(k["label"])}</div></div>'
        for k in (meta.get("kpis") or [])
    )
    hero = editable(
        "hero-prose",
        f"<h1>{html.escape(meta['hero_heading'])}</h1><p>{html.escape(meta['hero_lead'])}</p>",
        len(md) - 2,
        no_delete=True,
    )
    sections.append(
        f'<section class="panel hero">{hero}'
        + (f'<div class="kpi-strip">{kpis_html}</div>' if kpis_html else "")
        + "</section>"
    )

    routing = data.get("routing")
    if isinstance(routing, dict) and routing.get("rows"):
        nav_links.append('<a class="nav-a" href="#routing">Routing AI</a>')
        rows_html = []
        md += [f"## {routing.get('title', 'Routing AI')}", ""]
        routing_prose = editable(
            "routing-prose",
            f'<p class="sec-lead">{html.escape(routing.get("lead", ""))}</p>',
            len(md),
        )
        md.append("| Zadanie | Alias | Target / Fallback | Lokalny | Zasada |")
        md.append("|---|---|---|---|---|")
        for r in routing["rows"]:
            fb = (
                f'<div class="tiny-muted">Fallback: {html.escape(r["fallback"])}</div>'
                if r.get("fallback")
                else ""
            )
            env = (
                f'<div class="tiny-muted">{html.escape(r["env"])}</div>'
                if r.get("env")
                else ""
            )
            rows_html.append(
                "<tr>"
                f"<td><strong>{html.escape(r['task'])}</strong></td>"
                f"<td><code class='alias-pill'>{html.escape(r['alias'])}</code>{env}</td>"
                f"<td><code>{html.escape(r['target'])}</code>{fb}</td>"
                f"<td>{html.escape(r['local'])}</td>"
                f"<td>{html.escape(r['policy'])}</td>"
                "</tr>"
            )
            md.append(
                f"| **{r['task']}** | `{r['alias']}` | `{r['target']}`"
                + (f" (fallback `{r['fallback']}`)" if r.get("fallback") else "")
                + f" | {r['local']} | {r['policy']} |"
            )
        details_start = len(md)
        contract_html = ""
        if routing.get("contract_points"):
            pts = "".join(
                f"<li>{html.escape(p)}</li>" for p in routing["contract_points"]
            )
            contract_html = (
                '<div class="verdict-strip"><strong>Kontrakt klienta:</strong>'
                f"<ul>{pts}</ul></div>"
            )
            md += ["", "**Kontrakt klienta:**"] + [
                f"- {p}" for p in routing["contract_points"]
            ]
        p0_html = (
            f'<div class="p0-alert"><strong>Luka P0:</strong> {html.escape(routing["p0_alert"])}</div>'
            if routing.get("p0_alert")
            else ""
        )
        if routing.get("p0_alert"):
            md += ["", f"**Luka P0:** {routing['p0_alert']}"]
        details = (
            editable("routing-details", contract_html + p0_html, details_start)
            if contract_html or p0_html
            else ""
        )
        md.append("")
        sections.append(
            f'<section class="panel" id="routing">'
            f'<h2 class="sec-title">{html.escape(routing.get("title", "Routing AI"))}</h2>'
            f"{routing_prose}"
            f'<div class="table-wrap"><table><thead><tr>'
            "<th>Zadanie</th><th>Alias</th><th>Target &amp; Fallback</th><th>Lokalny</th><th>Zasada</th>"
            f"</tr></thead><tbody>{''.join(rows_html)}</tbody></table></div>"
            f"{details}</section>"
        )

    audit = data.get("engine_audit")
    if isinstance(audit, dict) and (audit.get("strengths") or audit.get("limits")):
        nav_links.append('<a class="nav-a" href="#engine-audit">Ocena silnika</a>')
        s_li = "".join(
            f"<li>{html.escape(x)}</li>" for x in (audit.get("strengths") or [])
        )
        l_li = "".join(
            f"<li>{html.escape(x)}</li>" for x in (audit.get("limits") or [])
        )
        v_box = (
            f'<div class="verdict-strip"><strong>Werdykt:</strong> {html.escape(audit["verdict"])}</div>'
            if audit.get("verdict")
            else ""
        )
        audit_start = len(md)
        md += [f"## {audit.get('title', 'Ocena silnika')}", ""]
        md += [f"- **Mocne strony:** {'; '.join(audit.get('strengths') or [])}"]
        md += [f"- **Limity:** {'; '.join(audit.get('limits') or [])}"]
        if audit.get("verdict"):
            md += [f"- **Werdykt:** {audit['verdict']}"]
        md.append("")
        audit_prose = editable(
            "engine-audit",
            f'<h2 class="sec-title">{html.escape(audit.get("title", "Ocena silnika"))}</h2>'
            f'<p class="sec-lead">{html.escape(audit.get("lead", ""))}</p>'
            f'<div class="audit-grid">'
            f'<div class="audit-box good"><h3>{html.escape(audit.get("strengths_title", "Mocne strony"))}</h3><ul>{s_li}</ul></div>'
            f'<div class="audit-box limit"><h3>{html.escape(audit.get("limits_title", "Limity"))}</h3><ul>{l_li}</ul></div>'
            f"</div>{v_box}",
            audit_start,
            css_class="panel",
            section_id="engine-audit",
        )
        sections.append(audit_prose)

    if decisions:
        nav_links.append(
            f'<a class="nav-a" href="#decisions">Przejrzyj decyzje ({len(decisions)})</a>'
        )
        dec_cards = []
        md += ["## Decyzje", ""]
        for d in decisions:
            decision_class = d["decision_class"]
            class_label = DECISION_CLASS_LABELS[decision_class]
            prose_start = len(md)
            identity = f"- **{d['id']} — {d['title']}:** "
            md.append(
                f"{identity}{d['question']} (*Rekomendacja:* {d['recommendation']})"
            )
            prose = editable(
                f"dec-prose-{d['id']}",
                f'<p class="dec-q">{html.escape(d["question"])}</p>'
                f'<div class="dec-rec"><strong>Stanowisko inżynierskie:</strong> {html.escape(d["recommendation"])}</div>',
                prose_start,
                css_class="dec-prose",
                no_delete=True,
                prefix=identity,
            )
            md.append(f"  - **{class_label} · Wpływ:** {d['owner_impact']}")
            opts_html = "".join(
                f'<label class="dec-opt"><input type="radio" name="dec-{html.escape(d["id"])}" '
                f'value="{html.escape(opt)}" {"checked" if idx == 0 else ""} />'
                f"<span>{html.escape(opt)}</span></label>"
                for idx, opt in enumerate(d["options"])
            )
            dec_cards.append(
                f'<div class="dec-card" data-dec-id="{html.escape(d["id"])}" '
                f'data-decision-class="{decision_class}">'
                f'<div class="dec-head"><span class="dec-badge">{html.escape(d["id"])}</span>'
                f'<h3>{html.escape(d["title"])}</h3><span class="dec-class">{class_label}</span></div>'
                f'<p class="dec-impact"><strong>Wpływ:</strong> {html.escape(d["owner_impact"])}</p>'
                f"{prose}"
                f'<div class="dec-opts">{opts_html}</div>'
                f'<input type="text" class="note-input" data-dec-note="{html.escape(d["id"])}" '
                'placeholder="Opcjonalna uwaga..." /></div>'
            )
        md.append("")
        sections.append(
            f'<section id="decisions" aria-label="Formularz decyzji"><div class="panel" style="margin-bottom:14px">'
            f'<h2 class="sec-title">Decyzje ({len(decisions)})</h2>'
            f'<p class="sec-lead" style="margin:0">Aby przekazać wybory, użyj „Kopiuj decyzje i uwagi”. „Kopiuj MD” kopiuje sam plan bez zaznaczeń i uwag.</p>'
            f'</div><form class="dec-grid" aria-label="Decyzje">{"".join(dec_cards)}</form></section>'
        )

    if engineering_decisions:
        nav_links.append(
            '<a class="nav-a" href="#engineering-decisions">Decyzje inżynierskie</a>'
        )
        sections.append(_render_engineering_decisions(engineering_decisions, md))

    nav_links.append(f'<a class="nav-a" href="#bands">Bandy ({len(bands)})</a>')
    band_cards = []
    md += ["## Plan Bandów", ""]
    for b in bands:
        bid = html.escape(b["id"])
        md += [
            f"### {b['title']}",
            f"- **Fala / Sloty:** {b['wave']} · `{b['slots_rec']}`",
        ]
        summary_start = len(md)
        summary_prefix = "- **Cel:** "
        md.append(summary_prefix + b["summary"])
        summary = editable(
            f"band-summary-{b['id']}",
            f'<p class="band-summary">{html.escape(b["summary"])}</p>',
            summary_start,
            prefix=summary_prefix,
        )
        boxes = []
        for kind, field, label, md_label, tag, css in (
            (
                "keep",
                "keep_redesign",
                "Bierzemy / Przebudowa",
                "Bierzemy / Przebudowa",
                "ul",
                "col-box",
            ),
            ("drop", "drop", "Świadomie tniemy (OUT)", "Tniemy (OUT)", "ul", "sub-box"),
            (
                "cuts",
                "cuts",
                "Atomowe Cuty (Profesor → x9eval)",
                "Atomowe Cuty",
                "ol",
                "sub-box",
            ),
        ):
            start = len(md)
            md += [f"- **{md_label}:**"] + [f"  - {x}" for x in b[field]]
            items = "".join(f"<li>{html.escape(x)}</li>" for x in b[field])
            boxes.append(
                editable(
                    f"band-{kind}-{b['id']}",
                    f'<div class="col-title">{label}</div><{tag}>{items}</{tag}>',
                    start,
                    css_class=f"{css} {kind}-box",
                )
            )
        keep_box, drop_box, cuts_box = boxes
        md.append("")
        bugs_preview = b.get("bugs_preview") or []
        bugs_count = b.get("bugs_count", len(bugs_preview))
        bugs_html = ""
        if bugs_preview:
            bugs_li = "".join(f"<li>{html.escape(x)}</li>" for x in bugs_preview)
            bugs_html = (
                f'<details class="forensics-fold"><summary>Złapane bugi i luki P0 '
                f"({len(bugs_preview)} z {bugs_count})</summary><ul>{bugs_li}</ul></details>"
            )
        route_html = (
            f'<div class="route-strip"><strong>Routing AI:</strong> {html.escape(b["routing"])}</div>'
            if b.get("routing")
            else ""
        )
        band_cards.append(
            f'<article class="band-card" id="{bid}" data-band-id="{bid}">'
            f'<header class="band-head"><div class="band-head-left"><div class="band-meta-row">'
            f'<span class="wave-pill">{html.escape(b["wave"])}</span>'
            f'<span class="slots-pill">Sloty: {html.escape(b["slots_rec"])}</span>'
            f'<span class="bugs-pill">{bugs_count} bugów/luk</span></div>'
            f"<h2>{html.escape(b['title'])}</h2>{route_html}</div>"
            f'<div class="verdict-group" role="group">'
            f'<button type="button" class="v-btn active" data-band="{bid}" data-v="approve">Zatwierdzam</button>'
            f'<button type="button" class="v-btn" data-band="{bid}" data-v="adjust">Z poprawką</button>'
            f'<button type="button" class="v-btn" data-band="{bid}" data-v="defer">Na później</button>'
            f"</div></header>"
            f'{summary}<div class="band-cols">{keep_box}'
            f'<div class="col-box right-stack">{drop_box}{cuts_box}'
            f"</div></div>{bugs_html}"
            f'<div class="band-foot"><input type="text" class="note-input" data-band-note="{bid}" '
            f'placeholder="Uwaga do {bid.upper()}..." /></div></article>'
        )

    sections.append(f'<section id="bands">{"".join(band_cards)}</section>')

    storage_key = meta.get("storage_key") or "vc_extract_atlas_state_v1"
    state_key_js = json.dumps(storage_key).replace("<", "\\u003c")
    script_body = f"""
      const STATE_KEY = {state_key_js};
      let state = {{ bands: {{}}, bandNotes: {{}}, decs: {{}}, decNotes: {{}} }};
      try {{ state = Object.assign(state, JSON.parse(localStorage.getItem(STATE_KEY) || "{{}}")); }} catch (e) {{}}
      function save() {{
        try {{ localStorage.setItem(STATE_KEY, JSON.stringify(state)); }} catch {{}}
      }}

      function applyBands() {{
        document.querySelectorAll(".band-card").forEach((card) => {{
          const id = card.dataset.bandId;
          const v = state.bands[id] || "approve";
          card.classList.remove("state-approve", "state-adjust", "state-defer");
          card.classList.add("state-" + v);
          card.querySelectorAll(".v-btn").forEach((b) => b.classList.toggle("active", b.dataset.v === v));
        }});
      }}
      document.querySelectorAll(".v-btn").forEach((btn) => {{
        btn.addEventListener("click", () => {{ state.bands[btn.dataset.band] = btn.dataset.v; save(); applyBands(); }});
      }});
      document.querySelectorAll("[data-band-note]").forEach((inp) => {{
        const id = inp.dataset.bandNote;
        if (state.bandNotes[id]) inp.value = state.bandNotes[id];
        inp.addEventListener("input", () => {{ state.bandNotes[id] = inp.value; save(); }});
      }});
      applyBands();
    """
    export_controls = ""
    if decisions:
        export_controls = (
            '<span id="decision-count" role="status" data-editor-chrome></span>'
            '<button type="button" class="export-btn" id="copy-export">Kopiuj decyzje i uwagi</button>'
        )
        title_js = json.dumps(meta["title"]).replace("<", "\\u003c")
        script_body += f"""
      const decisionForm = document.querySelector("#decisions .dec-grid");
      const decs = Array.from(decisionForm.querySelectorAll(".dec-card"));
      function updateDecisionCount() {{
        const selected = decs.filter((card) => card.querySelector('input[type="radio"]:checked')).length;
        document.getElementById("decision-count").textContent = "Decyzje: " + selected + "/" + decs.length;
      }}
      decs.forEach((card) => {{
        const id = card.dataset.decId;
        const radios = card.querySelectorAll('input[type="radio"]');
        if (state.decs[id]) radios.forEach((r) => {{ if (r.value === state.decs[id]) r.checked = true; }});
        radios.forEach((r) => r.addEventListener("change", () => {{
          state.decs[id] = r.value;
          save();
          updateDecisionCount();
        }}));
      }});
      updateDecisionCount();
      decisionForm.querySelectorAll("[data-dec-note]").forEach((inp) => {{
        const id = inp.dataset.decNote;
        if (state.decNotes[id]) inp.value = state.decNotes[id];
        inp.addEventListener("input", () => {{ state.decNotes[id] = inp.value; save(); }});
      }});
      document.getElementById("copy-export").addEventListener("click", async () => {{
        const labels = {{ approve: "ZATWIERDZAM", adjust: "Z POPRAWKĄ", defer: "NA PÓŹNIEJ" }};
        const out = ["# Decyzje — " + {title_js}, ""];
        out.push("## Decyzje kluczowe");
        decs.forEach((card) => {{
          const id = card.dataset.decId;
          const checked = card.querySelector('input[type="radio"]:checked');
          const note = (state.decNotes[id] || "").trim();
          out.push("- " + id + ": " + (checked ? checked.value : "—") + (note ? " | Uwaga: " + note : ""));
        }});
        out.push("");
        out.push("## Bandy");
        document.querySelectorAll(".band-card").forEach((card) => {{
          const id = card.dataset.bandId;
          const v = state.bands[id] || "approve";
          const note = (state.bandNotes[id] || "").trim();
          out.push("- " + id.toUpperCase() + ": " + labels[v] + (note ? " | Uwaga: " + note : ""));
        }});
        const text = out.join("\\n");
        try {{ await navigator.clipboard.writeText(text); toast("Skopiowano decyzje do schowka"); }}
        catch (err) {{ prompt("Skopiuj decyzje:", text); }}
      }});
        """

    markdown = "\n".join(md) + "\n"
    html_doc = render_shell(
        title=meta["title"],
        topbar_title=meta["title"],
        topbar_sub=meta["subtitle"],
        nav_links_html="".join(nav_links),
        export_controls=export_controls,
        main_html="\n".join(sections),
        footer_left=f"Baseline: <code>{html.escape(meta['baseline_ref'])}</code>"
        + (
            f" · Donor: <code>{html.escape(meta['donor_ref'])}</code>"
            if meta.get("donor_ref")
            else ""
        ),
        extra_css=ATLAS_EXTRA_CSS,
        shade_key=f"{storage_key}_shade",
        script_body=script_body,
        markdown=markdown,
        template=CENTRALA_BASE_TEMPLATE,
    )
    return html_doc, markdown


# ---------------------------------------------------------------------------
# Subcommand: render-eval
# ---------------------------------------------------------------------------

EVAL_EXTRA_CSS = """
    .hero-top { display: flex; flex-wrap: wrap; justify-content: space-between; gap: 16px; align-items: flex-start; }
    .hero h1 { font-family: var(--font-display); font-size: 25px; font-weight: 600; margin: 0 0 6px; }
    .hero p { margin: 0; color: var(--ink-2); font-size: 14px; max-width: 76ch; }
    .score-strip { display: grid; grid-template-columns: repeat(4, minmax(105px, 1fr)); gap: 8px; min-width: 420px; }
    .score-cell { border: 1px solid var(--border); border-radius: var(--radius-ctrl); padding: 10px 12px; background: var(--bg); }
    .score-num { font-family: var(--font-display); font-size: 22px; font-weight: 600; line-height: 1.1; }
    .score-lbl { font-size: 11.5px; color: var(--ink-3); margin-top: 2px; }
    .score-cell.pass .score-num { color: var(--teal); }
    .score-cell.warn .score-num { color: var(--accent-text); }
    .score-cell.fail .score-num { color: var(--terra); }
    .honesty-banner { margin-top: 14px; padding: 13px 16px; border-radius: var(--radius-ctrl); background: var(--accent-wash); border: 1px solid var(--accent-line); font-size: 13.3px; }
    .honesty-banner ul { margin: 6px 0 0 18px; padding: 0; }
    .controls-bar { display: flex; flex-wrap: wrap; gap: 10px; align-items: center; justify-content: space-between; margin-bottom: 16px; padding: 12px 14px; background: var(--surface); border: 1px solid var(--border); border-radius: var(--radius-card); }
    .pill-row { display: flex; flex-wrap: wrap; gap: 6px; }
    .filter-pill { border: 1px solid var(--border); background: var(--bg); color: var(--ink-2); font-size: 12.5px; font-weight: 500; padding: 6px 11px; border-radius: var(--radius-pill); cursor: pointer; }
    .filter-pill.active { background: var(--primary); color: var(--on-primary); border-color: var(--primary); }
    .search-box { border: 1px solid var(--border-strong); background: var(--bg); color: var(--ink); font-size: 13px; padding: 7px 12px; border-radius: var(--radius-pill); min-width: 240px; outline: none; }
    .quick-nav { display: flex; flex-wrap: wrap; gap: 4px; margin-bottom: 16px; }
    .qnav-chip { font-family: var(--font-mono); font-size: 11px; padding: 3px 7px; border-radius: 6px; border: 1px solid var(--border); background: var(--surface); color: var(--ink-2); text-decoration: none; }
    .qnav-chip.graded-pass { background: var(--teal-wash); border-color: var(--teal-line); color: var(--teal); font-weight: 700; }
    .qnav-chip.graded-warn { background: var(--accent-wash); border-color: var(--accent-line); color: var(--accent-text); font-weight: 700; }
    .qnav-chip.graded-fail { background: var(--terra-wash); border-color: var(--terra-line); color: var(--terra); font-weight: 700; }
    .case-card { background: var(--surface); border: 1px solid var(--border); border-radius: var(--radius-card); margin-bottom: 18px; overflow: hidden; scroll-margin-top: 76px; }
    .case-card.hidden { display: none; }
    .case-card.state-pass { border-color: var(--teal-line); }
    .case-card.state-warn { border-color: var(--accent-line); }
    .case-card.state-fail { border-color: var(--terra-line); }
    .case-head { display: flex; flex-wrap: wrap; gap: 12px; align-items: center; justify-content: space-between; padding: 13px 18px; border-bottom: 1px solid var(--border); background: var(--surface-2); }
    .case-id-group { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }
    .case-id { font-family: var(--font-mono); font-size: 13px; font-weight: 700; padding: 3px 9px; border-radius: 7px; background: var(--primary); color: var(--on-primary); }
    .track-badge { font-family: var(--font-mono); font-size: 11.5px; color: var(--ink-3); padding: 2px 8px; border: 1px solid var(--border-strong); border-radius: var(--radius-pill); }
    .case-title { margin: 0; font-family: var(--font-display); font-size: 17px; font-weight: 600; }
    .tag { font-size: 11px; font-weight: 600; padding: 2px 8px; border-radius: var(--radius-pill); background: var(--accent-wash); border: 1px solid var(--accent-line); color: var(--accent-text); }
    .grade-bar { display: inline-flex; gap: 6px; }
    .grade-btn { border: 1px solid var(--border-strong); background: var(--surface); color: var(--ink-2); font-size: 12px; font-weight: 600; padding: 6px 11px; border-radius: var(--radius-pill); cursor: pointer; }
    .grade-btn[data-grade="pass"].active { background: var(--teal); border-color: var(--teal); color: #fff; }
    .grade-btn[data-grade="warn"].active { background: var(--accent); border-color: var(--accent); color: #fff; }
    .grade-btn[data-grade="fail"].active { background: var(--terra); border-color: var(--terra); color: #fff; }
    .case-grid { display: grid; grid-template-columns: minmax(300px, 37%) 1fr; }
    @media (max-width: 960px) { .case-grid { grid-template-columns: 1fr; } .score-strip { min-width: 100%; } }
    .rubric-col { padding: 16px 18px; border-right: 1px solid var(--border); background: var(--bg); }
    .block-label { font-family: var(--font-mono); font-size: 11px; text-transform: uppercase; letter-spacing: 0.06em; color: var(--ink-3); margin: 0 0 6px; font-weight: 600; }
    .query-box, .rubric-box { padding: 12px 14px; border-radius: var(--radius-ctrl); background: var(--surface); border: 1px solid var(--border); margin-bottom: 12px; font-size: 13.5px; }
    .rubric-sub { font-weight: 700; font-size: 12px; color: var(--ink-2); margin: 8px 0 4px; }
    .rubric-sub:first-child { margin-top: 0; }
    .focus-list { margin: 0 0 8px 18px; padding: 0; }
    .warn-row { display: flex; flex-wrap: wrap; gap: 5px; margin-bottom: 8px; }
    .warn-chip { font-family: var(--font-mono); font-size: 11.5px; padding: 2px 8px; border-radius: 6px; background: var(--terra-wash); border: 1px solid var(--terra-line); color: var(--terra); }
    .judge-note { margin: 0; color: var(--ink-2); font-style: italic; }
    .machine-verdict { margin-bottom: 12px; padding: 10px 12px; border-radius: var(--radius-ctrl); font-size: 12.5px; border: 1px solid var(--border); background: var(--surface); }
    .machine-verdict.mv-pass { border-color: var(--teal-line); background: var(--teal-wash); }
    .machine-verdict.mv-warn { border-color: var(--accent-line); background: var(--accent-wash); }
    .machine-verdict.mv-fail { border-color: var(--terra-line); background: var(--terra-wash); }
    .mv-head { font-family: var(--font-mono); font-size: 11.5px; font-weight: 700; margin-bottom: 4px; }
    .answer-col { padding: 16px 20px; }
    .answer-meta { display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 8px; padding-bottom: 10px; margin-bottom: 12px; border-bottom: 1px solid var(--border); }
    .meta-pill { font-family: var(--font-mono); font-size: 11.5px; color: var(--ink-3); }
    .answer-body { font-size: 14px; }
    .answer-body p { margin: 0 0 10px; }
    .answer-body ul, .answer-body ol { margin: 4px 0 12px 20px; padding: 0; }
    .answer-body .ans-h { font-family: var(--font-display); font-size: 15.5px; margin: 14px 0 6px; }
    .answer-body .ans-bq { margin: 8px 0 12px; padding: 8px 12px; border-left: 3px solid var(--accent); background: var(--accent-wash); border-radius: 0 8px 8px 0; }
    .answer-body .md-pre { background: var(--code-bg); border: 1px solid var(--border); border-radius: 8px; padding: 10px 12px; overflow-x: auto; }
    .answer-body .md-table-wrap { overflow-x: auto; margin: 10px 0 14px; }
    .answer-body .md-table { width: 100%; border-collapse: collapse; font-size: 13px; }
    .answer-body .md-table th, .answer-body .md-table td { border: 1px solid var(--border); padding: 6px 9px; text-align: left; }
    .math-block { font-family: var(--font-mono); font-size: 13px; padding: 9px 12px; margin: 8px 0 12px; background: var(--code-bg); border-left: 3px solid var(--teal); border-radius: 0 8px 8px 0; overflow-x: auto; }
    .math-inline { font-family: var(--font-mono); font-size: 0.94em; }
    .frac { display: inline-flex; flex-direction: column; align-items: center; vertical-align: middle; margin: 0 3px; line-height: 1.15; }
    .frac .num { border-bottom: 1px solid currentColor; padding: 0 3px 1px; }
    .frac .den { padding: 1px 3px 0; }
"""


def build_eval(data: dict[str, Any]) -> tuple[str, str]:
    meta = data.get("meta")
    cases = data.get("cases")
    if not isinstance(meta, dict) or not isinstance(cases, list) or not cases:
        raise ValueError(
            "eval input requires 'meta' object and non-empty 'cases' array"
        )

    vmap = {"PASS": "pass", "CAVEAT": "warn", "FAIL": "fail"}
    vlabels = {"PASS": "ZDAŁ", "CAVEAT": "Z ZASTRZEŻENIEM", "FAIL": "OBLAŁ"}
    default_grades: dict[str, str] = {}
    categories = sorted({str(c["category"]) for c in cases})
    subfive_count = 0

    cards: list[str] = []
    qnav: list[str] = []
    md: list[str] = [
        f"# {meta['title']}",
        "",
        f"- **Model:** `{meta['model']}` · **Zestaw:** `{meta['suite_name']}` · **Przypadków:** `{len(cases)}`",
    ]
    if meta.get("caveats"):
        md += ["", "## Uwagi metodologiczne"] + [f"- {c}" for c in meta["caveats"]]
    md += ["", "## Przypadki", ""]

    for c in cases:
        cid = str(c["id"])
        cat = str(c["category"])
        ans_html = md_to_html(str(c["answer"]))
        mg = c.get("machine_grade")
        subfive = False
        mv_html = ""
        if isinstance(mg, dict) and mg.get("verdict") in vmap:
            default_grades[cid] = vmap[mg["verdict"]]
            score = int(mg.get("score", 5))
            if score < 5:
                subfive = True
                subfive_count += 1
            mv_html = (
                f'<div class="machine-verdict mv-{vmap[mg["verdict"]]}">'
                f'<div class="mv-head">Ocena maszynowa: {vlabels[mg["verdict"]]} · {score}/5'
                + (
                    f" · focus {html.escape(str(mg['focus_hits']))}"
                    if mg.get("focus_hits")
                    else ""
                )
                + "</div>"
                f"<div>{html.escape(str(mg.get('note', '')))}</div></div>"
            )

        tags_html = "".join(
            f'<span class="tag">{html.escape(str(t))}</span>'
            for t in (c.get("tags") or [])
        )
        focus_li = (
            "".join(
                f"<li>{html.escape(str(x))}</li>"
                for x in (c.get("expected_focus") or [])
            )
            or "<li>—</li>"
        )
        warn_chips = (
            "".join(
                f'<span class="warn-chip">{html.escape(str(x))}</span>'
                for x in (c.get("required_warnings") or [])
            )
            or "<span>—</span>"
        )
        search_blob = html.escape(
            f"{cid} {c['name']} {c['query']} {' '.join(c.get('expected_focus') or [])} {c.get('judge_notes', '')}".lower()
        )
        qnav.append(
            f'<a href="#case-{html.escape(cid)}" class="qnav-chip" data-qnav="{html.escape(cid)}">{html.escape(cid)}</a>'
        )
        cards.append(
            f'<article class="case-card" id="case-{html.escape(cid)}" data-id="{html.escape(cid)}" '
            f'data-track="{html.escape(cat)}" data-subfive="{1 if subfive else 0}" data-search="{search_blob}">'
            f'<header class="case-head"><div class="case-id-group">'
            f'<span class="case-id">{html.escape(cid)}</span>'
            f'<span class="track-badge">Track {html.escape(cat)}</span>'
            f'<h3 class="case-title">{html.escape(c["name"])}</h3>{tags_html}</div>'
            f'<div class="grade-bar" role="group">'
            f'<button type="button" class="grade-btn" data-grade="pass" data-case="{html.escape(cid)}">Zdał</button>'
            f'<button type="button" class="grade-btn" data-grade="warn" data-case="{html.escape(cid)}">Z zastrzeżeniem</button>'
            f'<button type="button" class="grade-btn" data-grade="fail" data-case="{html.escape(cid)}">Oblał</button>'
            f"</div></header>"
            f'<div class="case-grid"><aside class="rubric-col">'
            f'<div class="block-label">Pytanie</div><div class="query-box">{html.escape(c["query"])}</div>'
            f'<div class="block-label">Rubryka</div><div class="rubric-box">'
            f'<div class="rubric-sub">expected_focus</div><ul class="focus-list">{focus_li}</ul>'
            f'<div class="rubric-sub">required_warnings</div><div class="warn-row">{warn_chips}</div>'
            f'<div class="rubric-sub">judge_notes</div><p class="judge-note">{html.escape(c.get("judge_notes") or "—")}</p>'
            f"</div>{mv_html}"
            f'<label class="block-label" for="note-{html.escape(cid)}">Notatka oceniającego</label>'
            f'<input type="text" class="note-input vet-note" id="note-{html.escape(cid)}" '
            f'data-note-for="{html.escape(cid)}" placeholder="Krótka uwaga..." /></aside>'
            f'<section class="answer-col"><div class="answer-meta">'
            f'<span class="block-label" style="margin:0">Odpowiedź verbatim</span>'
            f'<span class="meta-pill">{html.escape(meta["model"])} · {len(str(c["answer"]))} znaków</span></div>'
            f'<div class="answer-body">{ans_html}</div></section></div></article>'
        )

        md.append(f"### {cid} · {c['name']}")
        if isinstance(mg, dict) and mg.get("verdict"):
            md.append(
                f"- **Ocena maszynowa:** `{mg['verdict']}` ({mg.get('score', '?')}/5) — {mg.get('note', '')}"
            )
        md += [f"- **Pytanie:** {c['query']}", "", str(c["answer"]), ""]

    caveats_html = ""
    if meta.get("caveats"):
        caveats_html = (
            '<div class="honesty-banner"><strong>Nota metodologiczna i self-audit:</strong><ul>'
            + "".join(f"<li>{html.escape(x)}</li>" for x in meta["caveats"])
            + "</ul></div>"
        )

    cat_pills = "".join(
        f'<button type="button" class="filter-pill" data-filter="{html.escape(cat)}">Track {html.escape(cat)}</button>'
        for cat in categories
    )
    subfive_pill = (
        f'<button type="button" class="filter-pill" data-filter="SUBFIVE">Poniżej 5/5 ({subfive_count})</button>'
        if subfive_count
        else ""
    )
    main_html = (
        f'<section class="panel hero"><div class="hero-top"><div>'
        f"<h1>{html.escape(meta['title'])}</h1>"
        f"<p>{html.escape(meta['subtitle'])}</p></div>"
        f'<div class="score-strip">'
        f'<div class="score-cell pass"><div class="score-num" id="cnt-pass">0</div><div class="score-lbl">Zdał</div></div>'
        f'<div class="score-cell warn"><div class="score-num" id="cnt-warn">0</div><div class="score-lbl">Z zastrzeżeniem</div></div>'
        f'<div class="score-cell fail"><div class="score-num" id="cnt-fail">0</div><div class="score-lbl">Oblał</div></div>'
        f'<div class="score-cell"><div class="score-num" id="cnt-open">{len(cases)}</div><div class="score-lbl">Do oceny</div></div>'
        f"</div></div>{caveats_html}</section>"
        f'<section class="controls-bar"><div class="pill-row">'
        f'<button type="button" class="filter-pill active" data-filter="ALL">Wszystkie ({len(cases)})</button>'
        f"{cat_pills}{subfive_pill}</div>"
        f'<input type="search" id="search-input" class="search-box" placeholder="Szukaj ID, terminu, leku..." /></section>'
        f'<nav class="quick-nav">{"".join(qnav)}</nav>'
        f'<section id="cases-container">{"".join(cards)}</section>'
    )

    storage_key = meta.get("storage_key") or "vc_eval_grades_v1"
    script_body = f"""
      const STORAGE_KEY = {json.dumps(storage_key)};
      const NOTES_KEY = {json.dumps(storage_key + "_notes")};
      const DEFAULT_GRADES = {json.dumps(default_grades)};
      const TOTAL = {len(cases)};
      let grades = {{}};
      let notes = {{}};
      try {{ grades = JSON.parse(localStorage.getItem(STORAGE_KEY) || "{{}}"); }} catch (e) {{}}
      try {{ notes = JSON.parse(localStorage.getItem(NOTES_KEY) || "{{}}"); }} catch (e) {{}}
      if (!localStorage.getItem(STORAGE_KEY)) grades = Object.assign({{}}, DEFAULT_GRADES);

      function refreshUI() {{
        let p = 0, w = 0, f = 0;
        document.querySelectorAll(".case-card").forEach((card) => {{
          const id = card.dataset.id;
          const g = grades[id] || "";
          card.classList.remove("state-pass", "state-warn", "state-fail");
          if (g) card.classList.add("state-" + g);
          if (g === "pass") p++; else if (g === "warn") w++; else if (g === "fail") f++;
          card.querySelectorAll(".grade-btn").forEach((b) => b.classList.toggle("active", b.dataset.grade === g));
          const chip = document.querySelector('.qnav-chip[data-qnav="' + id + '"]');
          if (chip) {{
            chip.classList.remove("graded-pass", "graded-warn", "graded-fail");
            if (g) chip.classList.add("graded-" + g);
          }}
        }});
        document.getElementById("cnt-pass").textContent = String(p);
        document.getElementById("cnt-warn").textContent = String(w);
        document.getElementById("cnt-fail").textContent = String(f);
        document.getElementById("cnt-open").textContent = String(TOTAL - p - w - f);
      }}

      document.querySelectorAll(".grade-btn").forEach((btn) => {{
        btn.addEventListener("click", () => {{
          const id = btn.dataset.case, g = btn.dataset.grade;
          if (grades[id] === g) delete grades[id]; else grades[id] = g;
          localStorage.setItem(STORAGE_KEY, JSON.stringify(grades));
          refreshUI();
        }});
      }});
      document.querySelectorAll(".vet-note").forEach((inp) => {{
        const id = inp.dataset.noteFor;
        if (notes[id]) inp.value = notes[id];
        inp.addEventListener("input", () => {{ notes[id] = inp.value; localStorage.setItem(NOTES_KEY, JSON.stringify(notes)); }});
      }});

      let activeFilter = "ALL";
      const searchInput = document.getElementById("search-input");
      function applyFilter() {{
        const q = (searchInput.value || "").trim().toLowerCase();
        document.querySelectorAll(".case-card").forEach((card) => {{
          let ok = true;
          if (activeFilter === "SUBFIVE") ok = card.dataset.subfive === "1";
          else if (activeFilter !== "ALL") ok = card.dataset.track === activeFilter;
          if (ok && q) ok = ((card.dataset.search || "") + " " + (card.textContent || "").toLowerCase()).includes(q);
          card.classList.toggle("hidden", !ok);
        }});
      }}
      document.querySelectorAll(".filter-pill").forEach((pill) => {{
        pill.addEventListener("click", () => {{
          activeFilter = pill.dataset.filter;
          document.querySelectorAll(".filter-pill").forEach((p) => p.classList.toggle("active", p === pill));
          applyFilter();
        }});
      }});
      searchInput.addEventListener("input", applyFilter);

      document.getElementById("copy-export").addEventListener("click", async () => {{
        const labels = {{ pass: "ZDAŁ", warn: "Z ZASTRZEŻENIEM", fail: "OBLAŁ" }};
        const ids = Array.from(document.querySelectorAll(".case-card")).map((c) => c.dataset.id);
        let p = 0, w = 0, f = 0;
        const lines = [];
        ids.forEach((id) => {{
          const g = grades[id], n = (notes[id] || "").trim();
          if (g === "pass") p++; else if (g === "warn") w++; else if (g === "fail") f++;
          if (g || n) lines.push("- " + id + ": " + (labels[g] || "DO OCENY") + (n ? " — " + n : ""));
        }});
        const summary = [
          "# Werdykt Egzaminu — " + {json.dumps(meta["title"])},
          "Oceniono: " + (p + w + f) + "/" + TOTAL + " | Zdał: " + p + " | Z zastrzeżeniem: " + w + " | Oblał: " + f,
          "",
          ...lines
        ].join("\\n");
        try {{ await navigator.clipboard.writeText(summary); toast("Skopiowano werdykt do schowka"); }}
        catch (err) {{ prompt("Skopiuj werdykt:", summary); }}
      }});
      refreshUI();
    """

    html_doc = render_shell(
        title=meta["title"],
        topbar_title=meta["title"],
        topbar_sub=meta["subtitle"],
        nav_links_html="",
        export_label="Kopiuj werdykt",
        main_html=main_html,
        footer_left=f"Model: <code>{html.escape(meta['model'])}</code> · Zestaw: <code>{html.escape(meta['suite_name'])}</code>",
        extra_css=EVAL_EXTRA_CSS,
        shade_key=f"{storage_key}_shade",
        script_body=script_body,
    )
    return html_doc, "\n".join(md) + "\n"


# ---------------------------------------------------------------------------
# CLI subcommands
# ---------------------------------------------------------------------------


def cmd_init_atlas(args: argparse.Namespace) -> int:
    sample = SKILL_ROOT / "examples" / "sample-atlas.json"
    out = pathlib.Path(args.output).resolve()
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(sample.read_text(encoding="utf-8"), encoding="utf-8")
    print(json.dumps({"ok": True, "output": str(out)}, ensure_ascii=False))
    return 0


def cmd_render_atlas(args: argparse.Namespace) -> int:
    inp = pathlib.Path(args.input).resolve()
    out_html = pathlib.Path(args.output).resolve()
    data = json.loads(inp.read_text(encoding="utf-8"))
    html_doc, md_doc = build_atlas(data)
    check = validate_html_content(html_doc)
    if not check["ok"]:
        print(
            json.dumps({"ok": False, "validation": check}, ensure_ascii=False),
            file=sys.stderr,
        )
        return 1
    out_html.parent.mkdir(parents=True, exist_ok=True)
    out_html.write_text(html_doc, encoding="utf-8")
    receipt: dict[str, Any] = {"ok": True, "html": str(out_html), "validation": check}
    if args.markdown:
        out_md = pathlib.Path(args.markdown).resolve()
        out_md.parent.mkdir(parents=True, exist_ok=True)
        out_md.write_text(md_doc, encoding="utf-8")
        receipt["markdown"] = str(out_md)
    print(json.dumps(receipt, ensure_ascii=False))
    return 0


def cmd_render_eval(args: argparse.Namespace) -> int:
    inp = pathlib.Path(args.input).resolve()
    out_html = pathlib.Path(args.output).resolve()
    data = json.loads(inp.read_text(encoding="utf-8"))
    html_doc, md_doc = build_eval(data)
    check = validate_html_content(html_doc)
    if not check["ok"]:
        print(
            json.dumps({"ok": False, "validation": check}, ensure_ascii=False),
            file=sys.stderr,
        )
        return 1
    out_html.parent.mkdir(parents=True, exist_ok=True)
    out_html.write_text(html_doc, encoding="utf-8")
    receipt: dict[str, Any] = {"ok": True, "html": str(out_html), "validation": check}
    if args.markdown:
        out_md = pathlib.Path(args.markdown).resolve()
        out_md.parent.mkdir(parents=True, exist_ok=True)
        out_md.write_text(md_doc, encoding="utf-8")
        receipt["markdown"] = str(out_md)
    print(json.dumps(receipt, ensure_ascii=False))
    return 0


def cmd_validate(args: argparse.Namespace) -> int:
    target = pathlib.Path(args.html).resolve()
    result = validate_html_content(target.read_text(encoding="utf-8"))
    result["html"] = str(target)
    if args.output:
        out = pathlib.Path(args.output).resolve()
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(
            json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["ok"] else 1


def _sanitize_bus_text(text: str) -> str:
    return text.replace("`", "").replace('"', "")


def cmd_deliver(args: argparse.Namespace) -> int:
    html_path = pathlib.Path(args.html).resolve()
    if not html_path.is_file():
        print(
            json.dumps({"ok": False, "error": f"HTML not found: {html_path}"}),
            file=sys.stderr,
        )
        return 1
    check = validate_html_content(html_path.read_text(encoding="utf-8"))
    if not check["ok"]:
        print(json.dumps({"ok": False, "validation": check}), file=sys.stderr)
        return 1

    actions: list[dict[str, Any]] = []
    if args.open:
        opener = shutil.which("open") or shutil.which("xdg-open")
        if not opener:
            actions.append(
                {"action": "open", "ok": False, "reason": "no open/xdg-open binary"}
            )
        else:
            res = subprocess.run(
                [opener, str(html_path)],
                capture_output=True,
                text=True,
                check=False,
            )
            actions.append(
                {"action": "open", "ok": res.returncode == 0, "path": str(html_path)}
            )

    body_lines = [
        _sanitize_bus_text(args.summary or "Gotowy artefakt HTML do przeglądu:"),
        "",
        f"HTML: {html_path}",
    ]
    if args.markdown:
        body_lines.append(f"Markdown: {pathlib.Path(args.markdown).resolve()}")
    message = "\n".join(body_lines)

    if args.pin_founder:
        x9bus = shutil.which("x9bus")
        if not x9bus or not args.provider or not args.session:
            actions.append(
                {
                    "action": "pin_founder",
                    "ok": False,
                    "reason": "requires x9bus + --provider + --session",
                }
            )
        else:
            res = subprocess.run(
                [
                    x9bus,
                    "--send",
                    message,
                    "--to",
                    "10",
                    "--provider",
                    args.provider,
                    "--session",
                    args.session,
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            actions.append({"action": "pin_founder", "ok": res.returncode == 0})

    if args.say:
        x9say = shutil.which("x9say")
        if not x9say or not args.provider or not args.session:
            actions.append(
                {
                    "action": "say",
                    "ok": False,
                    "reason": "requires x9say + --provider + --session",
                }
            )
        else:
            argv = [
                x9say,
                message,
                "--provider",
                args.provider,
                "--session",
                args.session,
            ]
            if args.reply_to:
                argv += ["--reply-to", args.reply_to]
            res = subprocess.run(argv, capture_output=True, text=True, check=False)
            actions.append({"action": "say", "ok": res.returncode == 0})

    receipt = {
        "ok": all(a.get("ok", False) for a in actions),
        "html": str(html_path),
        "actions": actions,
    }
    if args.output:
        out = pathlib.Path(args.output).resolve()
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(
            json.dumps(receipt, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    print(json.dumps(receipt, ensure_ascii=False))
    return 0 if receipt["ok"] else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Vibecrafted Extract-Atlas & Eval HTML Generator"
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_init = sub.add_parser("init-atlas", help="Write a starter atlas.json file")
    p_init.add_argument("--output", required=True, help="Destination JSON path")
    p_init.set_defaults(func=cmd_init_atlas)

    p_atlas = sub.add_parser(
        "render-atlas", help="Render offline Extraction Atlas HTML (+ optional MD)"
    )
    p_atlas.add_argument("--input", required=True, help="Atlas JSON input path")
    p_atlas.add_argument("--output", required=True, help="Destination HTML path")
    p_atlas.add_argument("--markdown", help="Optional destination Markdown twin path")
    p_atlas.set_defaults(func=cmd_render_atlas)

    p_eval = sub.add_parser(
        "render-eval",
        help="Render offline Blind Eval Grading Sheet HTML (+ optional MD)",
    )
    p_eval.add_argument("--input", required=True, help="Eval JSON input path")
    p_eval.add_argument("--output", required=True, help="Destination HTML path")
    p_eval.add_argument("--markdown", help="Optional destination Markdown twin path")
    p_eval.set_defaults(func=cmd_render_eval)

    p_val = sub.add_parser("validate", help="Validate offline HTML artifact")
    p_val.add_argument("--html", required=True, help="HTML file to validate")
    p_val.add_argument("--output", help="Optional JSON receipt output path")
    p_val.set_defaults(func=cmd_validate)

    p_del = sub.add_parser(
        "deliver",
        help="Open HTML in browser and optionally publish clickable path on x9bus",
    )
    p_del.add_argument("--html", required=True, help="HTML file to deliver")
    p_del.add_argument("--markdown", help="Optional Markdown twin path")
    p_del.add_argument("--summary", help="Short summary text for bus delivery")
    p_del.add_argument(
        "--open", action="store_true", help="Open HTML in default browser (focus)"
    )
    p_del.add_argument(
        "--say", action="store_true", help="Publish via x9say on current channel"
    )
    p_del.add_argument(
        "--pin-founder",
        action="store_true",
        help="Pin clickable path to approval inbox",
    )
    p_del.add_argument("--provider", help="x9bus provider (agy/claude-code/codex)")
    p_del.add_argument("--session", help="x9bus session ID")
    p_del.add_argument("--reply-to", help="Optional x9bus delivery ID to reply to")
    p_del.add_argument("--output", help="Optional JSON receipt output path")
    p_del.set_defaults(func=cmd_deliver)

    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except (OSError, ValueError, RuntimeError, KeyError, TypeError) as exc:
        print(
            json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False),
            file=sys.stderr,
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
