"""Regression tests for scaffold markdown rendering, YAML block scalars, and status parity."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
MARKDOWN_JS = REPO_ROOT / "vibecrafted-server/web/src/scaffold/markdown.js"
SCAFFOLD_MOD_RS = REPO_ROOT / "vibecrafted-server/web/src/scaffold/mod.rs"
SKILLS_STUDIO_JS = REPO_ROOT / "vibecrafted-server/web/src/scaffold/skills-studio.js"
STUDIO_CSS = REPO_ROOT / "vibecrafted-server/web/src/scaffold/studio.css"

pytestmark = pytest.mark.skipif(
    shutil.which("node") is None, reason="node is required to execute markdown.js"
)


def _extract_scaffold_helpers() -> str:
    source = SCAFFOLD_MOD_RS.read_text(encoding="utf-8")
    match = re.search(
        r"(function findStatusMatches\(src\)\s*\{[\s\S]*?function replaceStatusOcc\(src, occ, newMark\)\s*\{[\s\S]*?\n  \})",
        source,
    )
    assert match, "could not locate findStatusMatches/replaceStatusOcc in mod.rs"
    return match.group(1)


def _run_node(payload: dict) -> dict:
    harness = r"""
const fs = require("fs");
const payload = JSON.parse(fs.readFileSync(0, "utf8"));
const mdSource = payload.mdSource;
const modHelpers = payload.modHelpers;
const code = `
  var STATUS_CYCLE = [" ", "~", "?", "!", "x"];
  var STATUS_META = {
    " ": { label: "todo", glyph: "\u00a0" },
    "~": { label: "running", glyph: "~" },
    "?": { label: "done?", glyph: "?" },
    "!": { label: "blocked", glyph: "!" },
    x: { label: "green", glyph: "x" },
    X: { label: "green", glyph: "x" },
  };
  var STATUS_RE = /\`?\\[([ xX~!?])\\]\`?/g;
  function esc(s) {
    return String(s)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }
  function normalizeMark(m) { return m === "X" ? "x" : m; }
  function statusChip(mark, occ) {
    return '<button type="button" class="md-status" data-task-occ="' + occ + '" data-mark="' + esc(normalizeMark(mark)) + '">' + esc(normalizeMark(mark)) + '</button>';
  }
  ${modHelpers}
  ${mdSource}
  return { mdToHtml, findStatusMatches, replaceStatusOcc, parseYamlBlockScalar, scanStatusMatches };
`;
const api = new Function(code)();
const mode = payload.mode;
if (mode === "render_and_scan") {
  const html = api.mdToHtml(payload.src);
  const matches = api.findStatusMatches(payload.src);
  const replaced = typeof payload.occ === "number" ? api.replaceStatusOcc(payload.src, payload.occ, payload.newMark || "x") : null;
  process.stdout.write(JSON.stringify({ html, matches, replaced }));
} else if (mode === "yaml_block") {
  const res = api.parseYamlBlockScalar(
    payload.lines,
    0,
    payload.keyIndent || 0,
    payload.style,
    payload.chomp,
    payload.indentHint || 0
  );
  process.stdout.write(JSON.stringify(res));
} else if (mode === "skills_compat") {
  const skillsCode = `
    var STATUS_RE = /\`?\\[([ xX~!?])\\]\`?/g;
    function esc(s) { return String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;'); }
    function normalizeMark(m) { return m === 'X' ? 'x' : m; }
    function statusChip(mark) { return '[' + esc(mark) + ']'; }
    ${mdSource}
    return { mdToHtml };
  `;
  const skillsApi = new Function(skillsCode)();
  process.stdout.write(JSON.stringify({ html: skillsApi.mdToHtml(payload.src) }));
}
"""
    proc = subprocess.run(
        ["node", "-e", harness],
        input=json.dumps(
            {
                **payload,
                "mdSource": MARKDOWN_JS.read_text(encoding="utf-8"),
                "modHelpers": _extract_scaffold_helpers(),
            }
        ),
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(proc.stdout)


def _rendered_occs(html: str) -> list[tuple[int, str]]:
    return [
        (int(occ), mark)
        for occ, mark in re.findall(r'data-task-occ="(\d+)" data-mark="([^"]*)"', html)
    ]


def test_p1_html_comment_before_visible_task_keeps_occ_parity() -> None:
    src = "<!-- [x] hidden -->\n- [ ] visible\n"
    res = _run_node({"mode": "render_and_scan", "src": src, "occ": 0, "newMark": "x"})
    assert "hidden" not in res["html"]
    assert _rendered_occs(res["html"]) == [(0, " ")]
    assert [m["mark"] for m in res["matches"]] == [" "]
    assert res["replaced"] == "<!-- [x] hidden -->\n- [x] visible\n"


def test_p1_yaml_frontmatter_before_visible_task_keeps_occ_parity() -> None:
    src = "---\n# [x] hidden\ntitle: Plan\nstatus: [~]\n---\n- [ ] visible\n"
    res = _run_node({"mode": "render_and_scan", "src": src, "occ": 0, "newMark": "x"})
    assert 'data-task-occ="0" data-mark=" "' in res["html"]
    assert _rendered_occs(res["html"]) == [(0, " ")]
    assert [m["mark"] for m in res["matches"]] == [" "]
    assert (
        res["replaced"]
        == "---\n# [x] hidden\ntitle: Plan\nstatus: [~]\n---\n- [x] visible\n"
    )


def test_unclosed_frontmatter_treated_as_ordinary_body() -> None:
    src = "---\n# [x] first\n- [ ] second\n"
    res = _run_node({"mode": "render_and_scan", "src": src, "occ": 0, "newMark": "~"})
    assert "md-frontmatter" not in res["html"]
    assert "<hr>" in res["html"]
    assert _rendered_occs(res["html"]) == [(0, "x"), (1, " ")]
    assert [m["mark"] for m in res["matches"]] == ["x", " "]
    assert res["replaced"] == "---\n# [~] first\n- [ ] second\n"


def test_fenced_code_and_tilde_fence_skip_comments_and_status() -> None:
    src = (
        "```md\n<!-- keep fence comment -->\n- [x] fenced\n```\n"
        "~~~md\n- [!] tilde\n~~~\n"
        "- [ ] real\n"
    )
    res = _run_node({"mode": "render_and_scan", "src": src, "occ": 0, "newMark": "x"})
    assert "&lt;!-- keep fence comment --&gt;" in res["html"]
    assert _rendered_occs(res["html"]) == [(0, " ")]
    assert len(res["matches"]) == 1
    assert res["replaced"].endswith("- [x] real\n")


def test_inline_code_protects_html_comments_and_embedded_status() -> None:
    src = (
        "Use `<!-- literal -->` and `foo [x] bar` and `` `[!]` `` and ``<!-- multi -->``.\n"
        "Real `[ ]` token.\n"
    )
    res = _run_node({"mode": "render_and_scan", "src": src, "occ": 0, "newMark": "x"})
    assert "<code>&lt;!-- literal --&gt;</code>" in res["html"]
    assert "<code>&lt;!-- multi --&gt;</code>" in res["html"]
    assert "<code>foo [x] bar</code>" in res["html"]
    assert "<code>`[!]`</code>" in res["html"]
    assert _rendered_occs(res["html"]) == [(0, " ")]
    assert len(res["matches"]) == 1
    assert res["matches"][0]["backticked"] is True
    assert res["replaced"].endswith("Real `[x]` token.\n")


def test_yaml_frontmatter_preserves_literal_html_comment() -> None:
    src = "---\ntitle: Plan <!-- literal -->\n---\n<!-- strip me -->\nBody\n"
    res = _run_node({"mode": "render_and_scan", "src": src})
    assert "Plan &lt;!-- literal --&gt;" in res["html"]
    assert "strip me" not in res["html"]
    assert res["matches"] == []


def test_link_label_emphasis_and_code_preserve_href() -> None:
    src = (
        "[**Important** and *urgent*](https://example.test/foo_bar)\n"
        "[`code_x` **bold**](https://example.test/a_b)\n"
    )
    res = _run_node({"mode": "render_and_scan", "src": src})
    assert (
        '<a href="https://example.test/foo_bar" rel="noopener noreferrer" target="_blank">'
        "<strong>Important</strong> and <em>urgent</em></a>"
    ) in res["html"]
    assert (
        '<a href="https://example.test/a_b" rel="noopener noreferrer" target="_blank">'
        "<code>code_x</code> <strong>bold</strong></a>"
    ) in res["html"]


def test_studio_css_preserves_frontmatter_whitespace() -> None:
    css = STUDIO_CSS.read_text(encoding="utf-8")
    assert re.search(r"\.md-fm-val\{[^}]*white-space:\s*pre-wrap", css)


@pytest.mark.parametrize(
    ("name", "yaml_doc"),
    [
        ("folded_normal", "a: >\n  line1\n  line2\n"),
        ("folded_1blank", "a: >\n  line1\n\n  line2\n"),
        ("folded_2blanks", "a: >\n  line1\n\n\n  line2\n"),
        ("folded_more_indent", "a: >\n  line1\n    indented\n  line2\n"),
        ("folded_more_indent_blank", "a: >\n  line1\n\n    indented\n\n  line2\n"),
        ("folded_leading_blank", "a: >\n\n  line1\n"),
        ("folded_keep", "a: >+\n  line1\n\n\n"),
        ("folded_strip", "a: >-\n  line1\n\n\n"),
        ("folded_explicit_indent", "a: >2-\n    indented\n  base\n"),
        ("folded_indent_then_chomp", "a: >2+\n    indented\n  base\n\n"),
        ("literal_clip", "a: |\n  line1\n  line2\n"),
        ("literal_keep", "a: |+\n  line1\n\n"),
        ("literal_strip", "a: |-\n  line1\n\n"),
        ("literal_comment", "a: |- # trailing comment\n  line1\n"),
        ("folded_comment", "a: >- # trailing comment\n  line1\n  line2\n"),
        ("all_blank_clip", "a: |\n\n\n"),
        ("all_blank_keep", "a: |+\n\n\n"),
        ("all_blank_strip", "a: |-\n\n\n"),
    ],
)
def test_yaml_block_scalars_match_pyyaml(name: str, yaml_doc: str) -> None:
    expected = yaml.safe_load(yaml_doc)["a"]
    header_line, *body_lines = yaml_doc.splitlines()
    raw_val = header_line.split(":", 1)[1].strip()
    m = re.match(
        r"^([>|])(?:([+-])([1-9])?|([1-9])([+-])?)?(?:[ \t]+#.*)?[ \t]*$",
        raw_val,
    )
    assert m, f"{name}: header {raw_val!r} did not match"
    style = m.group(1)
    chomp = m.group(2) or m.group(5) or ""
    indent_hint = int(m.group(3) or m.group(4) or 0)
    res = _run_node(
        {
            "mode": "yaml_block",
            "lines": body_lines,
            "keyIndent": 0,
            "style": style,
            "chomp": chomp,
            "indentHint": indent_hint,
        }
    )
    assert res["value"] == expected, (
        f"{name}: got {res['value']!r}, expected {expected!r}"
    )


def test_crlf_and_multiple_tokens_on_same_line() -> None:
    src = "---\r\n# [x] yaml\r\n---\r\n<!-- [x] cmt -->\r\n- [ ] first and `[~]` and [?]\r\n"
    res = _run_node({"mode": "render_and_scan", "src": src, "occ": 1, "newMark": "!"})
    assert _rendered_occs(res["html"]) == [(0, " "), (1, "~"), (2, "?")]
    assert [m["mark"] for m in res["matches"]] == [" ", "~", "?"]
    assert res["replaced"] == (
        "---\r\n# [x] yaml\r\n---\r\n<!-- [x] cmt -->\r\n- [ ] first and `[!]` and [?]\r\n"
    )


def test_skills_studio_compatibility() -> None:
    # Ensure skills-studio.js keeps its /* SHARED_MARKDOWN */ injection hook.
    assert "/* SHARED_MARKDOWN */" in SKILLS_STUDIO_JS.read_text(encoding="utf-8")
    src = "---\ntitle: Skill <!-- keep -->\n---\n- [ ] step with `<!-- c -->` and [**bold**](https://example.test/x_y)\n"
    res = _run_node({"mode": "skills_compat", "src": src})
    assert "Skill &lt;!-- keep --&gt;" in res["html"]
    assert "<code>&lt;!-- c --&gt;</code>" in res["html"]
    assert "[ ]" in res["html"]
    assert "data-task-occ" not in res["html"]
    assert "<strong>bold</strong>" in res["html"]


def test_multi_backtick_inline_code_with_nested_backticks() -> None:
    src = "Run `` `code` `` and `[ ]` now.\n"
    res = _run_node({"mode": "render_and_scan", "src": src, "occ": 0, "newMark": "x"})
    assert "<code>`code`</code>" in res["html"]
    assert len(res["matches"]) == 1
    assert res["replaced"] == "Run `` `code` `` and `[x]` now.\n"


def test_multiline_unclosed_backtick_keeps_renderer_and_scanner_parity() -> None:
    src = "Use `foo\n[x] bar`\n- [ ] visible\n"
    res_first = _run_node(
        {"mode": "render_and_scan", "src": src, "occ": 0, "newMark": "~"}
    )
    assert _rendered_occs(res_first["html"]) == [(0, "x"), (1, " ")]
    assert [m["mark"] for m in res_first["matches"]] == ["x", " "]
    assert res_first["replaced"] == "Use `foo\n[~] bar`\n- [ ] visible\n"
    res_second = _run_node(
        {"mode": "render_and_scan", "src": src, "occ": 1, "newMark": "x"}
    )
    assert res_second["replaced"] == "Use `foo\n[x] bar`\n- [x] visible\n"
