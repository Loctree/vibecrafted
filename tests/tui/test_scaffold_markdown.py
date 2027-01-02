"""Regression tests for scaffold markdown rendering, YAML block scalars, and status parity."""

from __future__ import annotations

import html as html_mod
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
  const t0 = performance.now();
  const html = api.mdToHtml(payload.src);
  const durationMs = performance.now() - t0;
  const matches = api.findStatusMatches(payload.src);
  const replaced = typeof payload.occ === "number" ? api.replaceStatusOcc(payload.src, payload.occ, payload.newMark || "x") : null;
  process.stdout.write(JSON.stringify({ html, matches, replaced, durationMs }));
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


def _assert_clean_links_and_occ_parity(res: dict) -> None:
    rendered_html = res["html"]
    matches = res["matches"]
    occs = _rendered_occs(rendered_html)

    assert "\u0001" not in rendered_html, (
        f"internal status sentinel leaked into HTML: {rendered_html!r}"
    )
    for href in re.findall(r'href="([^"]*)"', rendered_html):
        assert "<button" not in href, f"<button leaked into href: {href!r}"
        assert "\u0001" not in href, f"sentinel leaked into href: {href!r}"
    for anchor_body in re.findall(r"<a\b[^>]*>([\s\S]*?)</a>", rendered_html):
        assert "<button" not in anchor_body, (
            f"<button nested inside <a>...</a>: {anchor_body!r}"
        )
    assert [occ for occ, _ in occs] == list(range(len(matches))), (
        f"rendered data-task-occ sequence {[o for o, _ in occs]} != "
        f"0..{len(matches) - 1} (matches={matches!r}, html={rendered_html!r})"
    )


def _extract_fm_values(rendered_html: str) -> dict[str, str]:
    values: dict[str, str] = {}
    pattern = re.compile(
        r'<span class="md-fm-key">([^<]*)</span><span class="md-fm-val">([\s\S]*?)</span>'
    )
    for key, raw_val in pattern.findall(rendered_html):
        text = raw_val.replace("<br>", "\n")
        values[html_mod.unescape(key)] = html_mod.unescape(text)
    return values


def test_blocker1_gfm_table_escaped_pipe_in_code_span() -> None:
    src = "| Col | Notes |\n| --- | --- |\n| `a \\| [x]` | ok |\n\n- [ ] First\n- [ ] Second\n"
    res = _run_node({"mode": "render_and_scan", "src": src, "occ": 0, "newMark": "x"})
    assert "<code>a | [x]</code>" in res["html"]
    assert "<code>" in res["html"] and "<button" not in re.search(
        r"<code>([\s\S]*?)</code>", res["html"]
    ).group(1)
    assert _rendered_occs(res["html"]) == [(0, " "), (1, " ")]
    assert len(res["matches"]) == 2
    assert (
        res["replaced"]
        == "| Col | Notes |\n| --- | --- |\n| `a \\| [x]` | ok |\n\n- [x] First\n- [ ] Second\n"
    )

    src_with_cell_chip = (
        "| Status | Code |\n"
        "| --- | --- |\n"
        "| [x] | `a \\| [x]` |\n\n"
        "- [ ] First\n"
        "- [ ] Second\n"
    )
    res2 = _run_node(
        {"mode": "render_and_scan", "src": src_with_cell_chip, "occ": 1, "newMark": "x"}
    )
    assert "<code>a | [x]</code>" in res2["html"]
    assert _rendered_occs(res2["html"]) == [(0, "x"), (1, " "), (2, " ")]
    assert len(res2["matches"]) == 3
    assert res2["replaced"] == (
        "| Status | Code |\n"
        "| --- | --- |\n"
        "| [x] | `a \\| [x]` |\n\n"
        "- [x] First\n"
        "- [ ] Second\n"
    )

    src_multi = (
        "| Code | Ok |\n| --- | --- |\n| ``a \\| b \\| [x]`` | ok |\n| [ ] | ok |\n"
    )
    res3 = _run_node(
        {"mode": "render_and_scan", "src": src_multi, "occ": 0, "newMark": "~"}
    )
    assert "<code>a | b | [x]</code>" in res3["html"]
    assert _rendered_occs(res3["html"]) == [(0, " ")]
    assert len(res3["matches"]) == 1
    assert "| [~] | ok |" in res3["replaced"]


def test_blocker3_html_comment_split_inside_status_brackets() -> None:
    src = "[<!-- e -->x]\n- [ ] Real\n"
    res = _run_node({"mode": "render_and_scan", "src": src, "occ": 0, "newMark": "x"})
    assert _rendered_occs(res["html"]) == [(0, " ")]
    assert len(res["matches"]) == 1
    assert res["html"].count("md-status") == 1
    assert res["replaced"] == "[<!-- e -->x]\n- [x] Real\n"

    src_list = "- [<!-- e --> ] Fake\n- [ ] Real\n"
    res_list = _run_node(
        {"mode": "render_and_scan", "src": src_list, "occ": 0, "newMark": "x"}
    )
    assert _rendered_occs(res_list["html"]) == [(0, " ")]
    assert len(res_list["matches"]) == 1
    assert res_list["replaced"] == "- [<!-- e --> ] Fake\n- [x] Real\n"


@pytest.mark.parametrize("fence", ["~~~", "```"])
@pytest.mark.parametrize("sep", ["\u2028", "\u2029"])
def test_blocker4_line_separators_in_fence_opening(fence: str, sep: str) -> None:
    src = f"{fence}txt{sep}info\n- [x] Inside fence\n{fence}\n- [ ] After fence\n"
    res = _run_node({"mode": "render_and_scan", "src": src, "occ": 0, "newMark": "x"})
    assert _rendered_occs(res["html"]) == [(0, " ")]
    assert len(res["matches"]) == 1
    assert (
        res["replaced"]
        == f"{fence}txt{sep}info\n- [x] Inside fence\n{fence}\n- [x] After fence\n"
    )

    info_token = f"{fence}txt{sep}[x]\n- [!] Inside\n{fence}\n- [ ] After\n"
    res_info = _run_node(
        {"mode": "render_and_scan", "src": info_token, "occ": 0, "newMark": "~"}
    )
    assert _rendered_occs(res_info["html"]) == [(0, " ")]
    assert len(res_info["matches"]) == 1
    assert res_info["replaced"].endswith("- [~] After\n")


def test_blocker5_link_with_status_in_href() -> None:
    src = "[Docs](/docs/[x])\n- [ ] Next\n"
    res = _run_node({"mode": "render_and_scan", "src": src, "occ": 0, "newMark": "x"})
    _assert_clean_links_and_occ_parity(res)
    assert '<a href="/docs/[x]">Docs</a>' in res["html"]
    assert _rendered_occs(res["html"]) == [(0, " ")]
    assert res["replaced"] == "[Docs](/docs/[x])\n- [x] Next\n"


def test_blocker5_broken_outer_bracket_before_link_with_status_in_href() -> None:
    src = "[broken [Docs](/docs/[x])\n- [ ] Next\n"
    res = _run_node({"mode": "render_and_scan", "src": src, "occ": 0, "newMark": "x"})
    _assert_clean_links_and_occ_parity(res)
    assert 'href="/docs/[x]"' in res["html"]
    assert '[broken <a href="/docs/[x]">Docs</a>' in res["html"]
    assert _rendered_occs(res["html"]) == [(0, " ")]
    assert res["replaced"] == "[broken [Docs](/docs/[x])\n- [x] Next\n"


def test_blocker5_broken_outer_bracket_with_preceding_status_before_link() -> None:
    src = "[broken [x] [Docs](/docs/[x])\n- [ ] Next\n"
    res = _run_node({"mode": "render_and_scan", "src": src, "occ": 1, "newMark": "x"})
    _assert_clean_links_and_occ_parity(res)
    assert '<a href="/docs/[x]">Docs</a>' in res["html"]
    assert _rendered_occs(res["html"]) == [(0, "x"), (1, " ")]
    assert res["replaced"] == "[broken [x] [Docs](/docs/[x])\n- [x] Next\n"


def test_blocker5_nested_status_in_link_label_and_href() -> None:
    src = "[see [x]](/docs/[x])\n- [ ] Next\n"
    res = _run_node({"mode": "render_and_scan", "src": src, "occ": 0, "newMark": "x"})
    _assert_clean_links_and_occ_parity(res)
    assert '<a href="/docs/[x]">see [x]</a>' in res["html"]
    assert _rendered_occs(res["html"]) == [(0, " ")]
    assert res["replaced"] == "[see [x]](/docs/[x])\n- [x] Next\n"


def test_blocker5_status_like_label_with_href() -> None:
    src = "[x](/docs)\n- [ ] Next\n"
    res = _run_node({"mode": "render_and_scan", "src": src, "occ": 0, "newMark": "x"})
    _assert_clean_links_and_occ_parity(res)
    assert '<a href="/docs">x</a>' in res["html"]
    assert _rendered_occs(res["html"]) == [(0, " ")]
    assert res["replaced"] == "[x](/docs)\n- [x] Next\n"


def test_blocker5_root_slash_links() -> None:
    res_home = _run_node({"mode": "render_and_scan", "src": "[Home](/)\n"})
    _assert_clean_links_and_occ_parity(res_home)
    assert '<a href="/">Home</a>' in res_home["html"]
    assert _rendered_occs(res_home["html"]) == []

    src_x = "[x](/)\n- [ ] Next\n"
    res_x = _run_node(
        {"mode": "render_and_scan", "src": src_x, "occ": 0, "newMark": "x"}
    )
    _assert_clean_links_and_occ_parity(res_x)
    assert '<a href="/">x</a>' in res_x["html"]
    assert _rendered_occs(res_x["html"]) == [(0, " ")]
    assert res_x["replaced"] == "[x](/)\n- [x] Next\n"


def test_blocker5_comment_inside_href_cannot_leak_sentinel() -> None:
    src = "[Docs](/docs/<!-- c -->[x])\n- [ ] Next\n"
    res = _run_node({"mode": "render_and_scan", "src": src})
    _assert_clean_links_and_occ_parity(res)


@pytest.mark.parametrize(
    "src",
    [
        "# Title\u2028sub\n- [ ] Task\n",
        "# Title\u2029sub\n- [ ] Task\n",
        "#\u2028sub\n- [ ] Task\n",
        "#\u2029sub\n- [ ] Task\n",
    ],
)
def test_blocker6_line_separators_in_heading_do_not_hang(src: str) -> None:
    res = _run_node({"mode": "render_and_scan", "src": src, "occ": 0, "newMark": "x"})
    assert res["durationMs"] < 50.0, f"mdToHtml took {res['durationMs']:.2f}ms"
    assert _rendered_occs(res["html"]) == [(0, " ")]
    assert len(res["matches"]) == 1
    assert res["replaced"].endswith("- [x] Task\n")


@pytest.mark.parametrize(
    "src",
    [
        "<!--\n~~~\n-->\n- [ ] Next task\n",
        "<!--\n```\n-->\n- [ ] Next task\n",
        "<!-- inline ~~~ -->\n- [ ] Next task\n",
        "<!-- inline ``` -->\n- [ ] Next task\n",
    ],
)
def test_blocker6_fence_inside_closed_html_comment_does_not_swallow_task(
    src: str,
) -> None:
    res = _run_node({"mode": "render_and_scan", "src": src, "occ": 0, "newMark": "x"})
    assert "<pre" not in res["html"]
    assert _rendered_occs(res["html"]) == [(0, " ")]
    assert len(res["matches"]) == 1
    assert res["replaced"].endswith("- [x] Next task\n")


@pytest.mark.parametrize(
    ("name", "yaml_body"),
    [
        ("literal_2_strip_trailing_tab", "note: |2-\n  hello\n  \t\n"),
        ("literal_2_strip_only_tab", "note: |2-\n  \t\n"),
        ("literal_2_keep_trailing_tab", "note: |2+\n  hello\n  \t\n\n"),
        ("folded_2_strip_trailing_tab", "note: >2-\n  hello\n  \t\n"),
        ("literal_clip_trailing_tab", "note: |\n  hello\n  \t\n"),
    ],
)
def test_blocker7_yaml_trailing_tab_matches_pyyaml_in_md_to_html(
    name: str, yaml_body: str
) -> None:
    expected = yaml.safe_load(yaml_body)["note"]
    src = f"---\n{yaml_body}---\n"
    res = _run_node({"mode": "render_and_scan", "src": src})
    fm_vals = _extract_fm_values(res["html"])
    assert fm_vals.get("note") == expected, (
        f"{name}: rendered .md-fm-val={fm_vals.get('note')!r}, expected PyYAML={expected!r}"
    )


def test_blocker7_yaml_explicit_indent_extra_trailing_space_matches_pyyaml() -> None:
    yaml_body = "note: |2-\n  hello\n   \n"
    expected = yaml.safe_load(yaml_body)["note"]
    assert expected == "hello\n "
    src = f"---\n{yaml_body}---\n"
    res = _run_node({"mode": "render_and_scan", "src": src})
    fm_vals = _extract_fm_values(res["html"])
    assert fm_vals.get("note") == expected, (
        f"rendered .md-fm-val={fm_vals.get('note')!r}, expected PyYAML={expected!r}"
    )


@pytest.mark.parametrize(
    ("name", "src", "expected_anchor", "expected_occs"),
    [
        (
            "escaped_rbracket_in_label",
            "[a \\] b](/docs/[x])\n- [ ] Next\n",
            '<a href="/docs/[x]">a \\] b</a>',
            [(0, " ")],
        ),
        (
            "escaped_lbracket_in_label",
            "[a \\[ b](/docs/[x])\n- [ ] Next\n",
            '<a href="/docs/[x]">a \\[ b</a>',
            [(0, " ")],
        ),
        (
            "nested_brackets_with_escaped_rbracket",
            "[see [a \\] b]](/docs/[x])\n- [ ] Next\n",
            '<a href="/docs/[x]">see [a \\] b]</a>',
            [(0, " ")],
        ),
        (
            "backtick_close_paren_in_label",
            "[code `](` here](/docs/[x])\n- [ ] Next\n",
            '<a href="/docs/[x]">code <code>](</code> here</a>',
            [(0, " ")],
        ),
        (
            "backtick_status_in_label",
            "[code `[x]` here](/docs/[x])\n- [ ] Next\n",
            '<a href="/docs/[x]">code <code>[x]</code> here</a>',
            [(0, " ")],
        ),
        (
            "image_link_with_status_alt_and_href",
            "![[x]](/img/[x].png)\n- [ ] Next\n",
            '!<a href="/img/[x].png">[x]</a>',
            [(0, " ")],
        ),
        (
            "comment_inside_link_label",
            "[Docs <!-- [x] -->](/docs/[x])\n- [ ] Next\n",
            '<a href="/docs/[x]">Docs &lt;!-- [x] --&gt;</a>',
            [(0, " ")],
        ),
        (
            "nested_link_inside_label",
            "[outer [inner](/a)](/b/[x])\n- [ ] Next\n",
            '<a href="/b/[x]">outer [inner](/a)</a>',
            [(0, " ")],
        ),
        (
            "bare_dot_and_parent_dir_links",
            "[Here](./)\n[Up](../)\n[x](./)\n[x](../)\n- [ ] Next\n",
            '<a href="../">x</a>',
            [(0, " ")],
        ),
    ],
)
def test_round2_link_corner_cases(
    name: str,
    src: str,
    expected_anchor: str,
    expected_occs: list[tuple[int, str]],
) -> None:
    res = _run_node({"mode": "render_and_scan", "src": src, "occ": 0, "newMark": "x"})
    _assert_clean_links_and_occ_parity(res)
    assert expected_anchor in res["html"], f"{name}: html={res['html']!r}"
    assert _rendered_occs(res["html"]) == expected_occs
    assert res["replaced"].endswith("- [x] Next\n")


def test_round2_multiline_comment_split_link_and_rejected_bare_prefixes() -> None:
    split_src = "[Docs <!--\n-->](/docs/[x])\n- [ ] Next\n"
    res_split = _run_node({"mode": "render_and_scan", "src": split_src})
    _assert_clean_links_and_occ_parity(res_split)

    bad_bare = "[Empty](#)\n[Bad](https://)\n[Bad](mailto:)\n"
    res_bare = _run_node({"mode": "render_and_scan", "src": bad_bare})
    _assert_clean_links_and_occ_parity(res_bare)
    assert "<a " not in res_bare["html"]


@pytest.mark.parametrize(
    ("name", "yaml_body"),
    [
        ("crlf_literal_2_tab", "note: |2-\r\n  hello\r\n  \t\r\n"),
        ("crlf_literal_2_extra_space", "note: |2-\r\n  hello\r\n   \r\n"),
        ("explicit_indent_only_extra_space", "note: |2-\n   \n"),
        ("explicit_indent_only_extra_space_keep", "note: |2+\n   \n"),
        ("auto_indent_all_spaces_strip", "note: |-\n   \n"),
        ("auto_indent_all_spaces_clip", "note: |\n   \n"),
        ("auto_indent_all_spaces_keep", "note: |+\n   \n"),
    ],
)
def test_round2_yaml_space_only_and_crlf_scalars_match_pyyaml(
    name: str, yaml_body: str
) -> None:
    expected = yaml.safe_load(yaml_body)["note"]
    eol = "\r\n" if "\r\n" in yaml_body else "\n"
    src = f"---{eol}{yaml_body}---{eol}- [ ] Task{eol}"
    res = _run_node({"mode": "render_and_scan", "src": src, "occ": 0, "newMark": "x"})
    fm_vals = _extract_fm_values(res["html"])
    assert fm_vals.get("note") == expected, (
        f"{name}: rendered .md-fm-val={fm_vals.get('note')!r}, expected PyYAML={expected!r}"
    )
    assert _rendered_occs(res["html"]) == [(0, " ")]
    assert res["replaced"].endswith(f"- [x] Task{eol}")


@pytest.mark.parametrize(
    ("name", "src", "expected_occs"),
    [
        ("triple_backtick_status", "``` `[x]`\n- [ ] Task\n", [(0, "x"), (1, " ")]),
        (
            "triple_backtick_two_tokens",
            "``` `[x]` [~]\n- [ ] Task\n",
            [(0, "x"), (1, "~"), (2, " ")],
        ),
        (
            "triple_backtick_text_prefix",
            "``` text `[x]`\n- [ ] Task\n",
            [(0, "x"), (1, " ")],
        ),
        ("quad_backtick_status", "```` `[x]`\n- [ ] Task\n", [(0, "x"), (1, " ")]),
    ],
)
def test_codex_reg1_backtick_info_string_not_fence_keeps_buttons_and_parity(
    name: str, src: str, expected_occs: list[tuple[int, str]]
) -> None:
    res = _run_node({"mode": "render_and_scan", "src": src, "occ": 0, "newMark": "~"})
    _assert_clean_links_and_occ_parity(res)
    assert "<pre" not in res["html"], f"{name}: must not open fence"
    assert _rendered_occs(res["html"]) == expected_occs
    assert res["replaced"].startswith(src.split("`[x]`")[0] + "`[~]`")


def test_codex_reg2_control_bytes_and_comment_split_cannot_forge_sentinels() -> None:
    for src in [
        "- \u0001VC<!--c-->S:7: :0\u0002 Sample\n- [ ] Real\n",
        "- \u0001VCS:7: :0\u0002 Sample\n- [ ] Real\n",
        "---\ntitle: \u0001VCS:7: :0\u0002\n---\n- [ ] Real\n",
    ]:
        res = _run_node(
            {"mode": "render_and_scan", "src": src, "occ": 0, "newMark": "x"}
        )
        _assert_clean_links_and_occ_parity(res)
        assert "\u0002" not in res["html"]
        assert 'data-task-occ="7"' not in res["html"]
        assert _rendered_occs(res["html"]) == [(0, " ")]
        assert res["replaced"].endswith("- [x] Real\n")

    # Literal control bytes inside a fenced code block must never forge a button.
    fenced = "```\n\u0001VCS:0:x:0\u0002\n```\n- [ ] Real\n"
    res_fenced = _run_node(
        {"mode": "render_and_scan", "src": fenced, "occ": 0, "newMark": "x"}
    )
    assert "<pre" in res_fenced["html"]
    assert _rendered_occs(res_fenced["html"]) == [(0, " ")]
    assert len(res_fenced["matches"]) == 1
    assert res_fenced["replaced"].endswith("- [x] Real\n")

    # Literal control bytes directly adjacent to real status tokens must not desync hitCursor.
    adjacent = "\u0001[ ]\u0002\n- [ ] Real\n"
    res_adj = _run_node(
        {"mode": "render_and_scan", "src": adjacent, "occ": 0, "newMark": "x"}
    )
    _assert_clean_links_and_occ_parity(res_adj)
    assert "\u0002" not in res_adj["html"]
    assert _rendered_occs(res_adj["html"]) == [(0, " "), (1, " ")]
    assert res_adj["replaced"] == "\u0001[x]\u0002\n- [ ] Real\n"


def test_codex_hit_cursor_boundaries_crlf_and_comments() -> None:
    crlf_eol = "Task [ ]\r\n- [ ] Second\r\n"
    res_crlf = _run_node(
        {"mode": "render_and_scan", "src": crlf_eol, "occ": 0, "newMark": "x"}
    )
    _assert_clean_links_and_occ_parity(res_crlf)
    assert _rendered_occs(res_crlf["html"]) == [(0, " "), (1, " ")]
    assert res_crlf["replaced"] == "Task [x]\r\n- [ ] Second\r\n"

    multi_inline = "[ ] <!-- c --> [x] <!-- d --> [~]\n"
    res_inline = _run_node(
        {"mode": "render_and_scan", "src": multi_inline, "occ": 1, "newMark": "!"}
    )
    _assert_clean_links_and_occ_parity(res_inline)
    assert _rendered_occs(res_inline["html"]) == [(0, " "), (1, "x"), (2, "~")]
    assert res_inline["replaced"] == "[ ] <!-- c --> [!] <!-- d --> [~]\n"

    multiline_adj = "[ ] <!--\n[x]\n--> [~]\n"
    res_multi = _run_node(
        {"mode": "render_and_scan", "src": multiline_adj, "occ": 1, "newMark": "x"}
    )
    _assert_clean_links_and_occ_parity(res_multi)
    assert _rendered_occs(res_multi["html"]) == [(0, " "), (1, "~")]
    assert res_multi["replaced"] == "[ ] <!--\n[x]\n--> [x]\n"


def test_codex_comment_backtick_between_unclosed_bracket_and_link() -> None:
    src1 = "[unclosed <!-- ` --> [Docs](/docs/[x])\n- [ ] Real\n"
    res1 = _run_node({"mode": "render_and_scan", "src": src1, "occ": 0, "newMark": "x"})
    _assert_clean_links_and_occ_parity(res1)
    assert '<a href="/docs/[x]">Docs</a>' in res1["html"]
    assert _rendered_occs(res1["html"]) == [(0, " ")]
    assert res1["replaced"].endswith("- [x] Real\n")

    src2 = "[unclosed <!-- ` --> [a `b`](/docs/[x])\n- [ ] Real\n"
    res2 = _run_node({"mode": "render_and_scan", "src": src2, "occ": 0, "newMark": "x"})
    _assert_clean_links_and_occ_parity(res2)
    assert '<a href="/docs/[x]">a <code>b</code></a>' in res2["html"]
    assert _rendered_occs(res2["html"]) == [(0, " ")]
    assert res2["replaced"].endswith("- [x] Real\n")

    src3 = "[a <!-- ] --> b](/docs/[x])\n- [ ] Real\n"
    res3 = _run_node({"mode": "render_and_scan", "src": src3, "occ": 0, "newMark": "x"})
    _assert_clean_links_and_occ_parity(res3)
    assert '<a href="/docs/[x]">a &lt;!-- ] --&gt; b</a>' in res3["html"]
    assert _rendered_occs(res3["html"]) == [(0, " ")]
    assert res3["replaced"].endswith("- [x] Real\n")


def test_codex_backtick_cache_not_poisoned_by_trailing_unmatched_backtick() -> None:
    # Trailing unmatched backtick after opaque inline code must NOT poison `foo [x] bar`.
    src_opaque = "[ `foo [x] bar` `\n- [ ] Real\n"
    res_opaque = _run_node(
        {"mode": "render_and_scan", "src": src_opaque, "occ": 0, "newMark": "x"}
    )
    _assert_clean_links_and_occ_parity(res_opaque)
    assert "<code>foo [x] bar</code>" in res_opaque["html"]
    assert _rendered_occs(res_opaque["html"]) == [(0, " ")]
    assert res_opaque["replaced"] == "[ `foo [x] bar` `\n- [x] Real\n"

    # Trailing unmatched backtick after standalone backticked `[x]` must preserve backticked=True.
    src_chip = "[ `[x]` `trailing\n- [ ] Real\n"
    res_chip = _run_node(
        {"mode": "render_and_scan", "src": src_chip, "occ": 0, "newMark": "~"}
    )
    _assert_clean_links_and_occ_parity(res_chip)
    assert len(res_chip["matches"]) == 2
    assert res_chip["matches"][0]["backticked"] is True
    assert res_chip["matches"][0]["length"] == 5
    assert "`<button" not in res_chip["html"]
    assert res_chip["replaced"] == "[ `[~]` `trailing\n- [ ] Real\n"

    # Comment containing a backtick before standalone `[x]` must NOT poison cache or leak sentinel.
    src_comment_chip = "[unclosed <!-- ` --> `[x]`\n- [ ] Real\n"
    res_comment_chip = _run_node(
        {"mode": "render_and_scan", "src": src_comment_chip, "occ": 0, "newMark": "~"}
    )
    _assert_clean_links_and_occ_parity(res_comment_chip)
    assert len(res_comment_chip["matches"]) == 2
    assert res_comment_chip["matches"][0]["backticked"] is True
    assert res_comment_chip["matches"][0]["length"] == 5
    assert _rendered_occs(res_comment_chip["html"]) == [(0, "x"), (1, " ")]
    assert res_comment_chip["replaced"] == "[unclosed <!-- ` --> `[~]`\n- [ ] Real\n"


@pytest.mark.parametrize(
    ("name", "src"),
    [
        ("50k_open_brackets", "[" * 50_000 + "\n- [ ] Real\n"),
        (
            "50k_open_brackets_trailing_link",
            "[" * 50_000 + "x](/docs/[x])\n- [ ] Real\n",
        ),
        ("5k_unclosed_paren", "[a](https://x" * 5_000 + "\n- [ ] Real\n"),
        ("5k_unmatched_backticks", "` `` " * 5_000 + "\n- [ ] Real\n"),
        ("5k_open_bracket_comments", "[<!-- c -->" * 5_000 + "\n- [ ] Real\n"),
    ],
    ids=[
        "50k_open_brackets",
        "50k_open_brackets_trailing_link",
        "5k_unclosed_paren",
        "5k_unmatched_backticks",
        "5k_open_bracket_comments",
    ],
)
def test_codex_dos_linear_time_in_js(name: str, src: str) -> None:
    res = _run_node({"mode": "render_and_scan", "src": src, "occ": 0, "newMark": "x"})
    assert res["durationMs"] < 500.0, (
        f"{name}: mdToHtml took {res['durationMs']:.1f}ms (expected <500ms linear)"
    )
    assert _rendered_occs(res["html"]) == [(0, " ")]
    assert len(res["matches"]) == 1
    assert res["replaced"].endswith("- [x] Real\n")


@pytest.mark.parametrize(
    ("name", "src"),
    [
        (
            "5k_href_space_before_paren",
            "[a](https://x" * 5_000 + " )\n- [ ] Real\n",
        ),
        (
            "5k_open_bracket_comment_with_backtick",
            "[<!-- ` -->" * 5_000 + "\n- [ ] Real\n",
        ),
        (
            "5k_unclosed_comment_after_open_bracket",
            "[<!-- " * 5_000 + "\n- [ ] Real\n",
        ),
        (
            "2k_valid_and_ws_href_alternating",
            "[a](https://x) [b](https://y " * 2_000 + "\n- [ ] Real\n",
        ),
    ],
    ids=[
        "5k_href_space_before_paren",
        "5k_open_bracket_comment_with_backtick",
        "5k_unclosed_comment_after_open_bracket",
        "2k_valid_and_ws_href_alternating",
    ],
)
def test_codex_dos_residual_quadratic_variants_in_js(name: str, src: str) -> None:
    res = _run_node({"mode": "render_and_scan", "src": src, "occ": 0, "newMark": "x"})
    assert res["durationMs"] < 500.0, (
        f"{name}: mdToHtml took {res['durationMs']:.1f}ms (expected <500ms linear)"
    )
    assert _rendered_occs(res["html"]) == [(0, " ")]
    assert len(res["matches"]) == 1
    assert res["replaced"].endswith("- [x] Real\n")


def test_inline_placeholder_literals_do_not_collide_or_emit_undefined() -> None:
    src = (
        "Literal \u0000CHIP0\u0000 and \u0000CODE0\u0000 and \u0000LINK0\u0000 "
        "and \u0000VCPH0\u0000 and \u0000CHIP99\u0000.\n"
        "- [ ] Real task with `inline \u0000CHIP0\u0000 \u0000LINK0\u0000` "
        "and [link \u0000CODE0\u0000](https://example.test/\u0000CHIP0\u0000)\n"
    )
    res = _run_node({"mode": "render_and_scan", "src": src, "occ": 0, "newMark": "x"})
    _assert_clean_links_and_occ_parity(res)
    rendered = res["html"]
    assert "undefined" not in rendered, (
        f"placeholder collision emitted undefined: {rendered!r}"
    )
    assert "\u0000CHIP0\u0000" in rendered
    assert "\u0000CODE0\u0000" in rendered
    assert "\u0000LINK0\u0000" in rendered
    assert "\u0000VCPH0\u0000" in rendered
    assert "\u0000CHIP99\u0000" in rendered
    assert "<code>inline \u0000CHIP0\u0000 \u0000LINK0\u0000</code>" in rendered, (
        rendered
    )
    assert (
        '<a href="https://example.test/\u0000CHIP0\u0000" rel="noopener noreferrer" target="_blank">'
        "link \u0000CODE0\u0000</a>"
    ) in rendered, rendered
    assert rendered.count("md-status") == 1, (
        f"chip expanded inside code/href: {rendered!r}"
    )
    assert _rendered_occs(rendered) == [(0, " ")]
    assert res["replaced"].endswith(
        "- [x] Real task with `inline \u0000CHIP0\u0000 \u0000LINK0\u0000` "
        "and [link \u0000CODE0\u0000](https://example.test/\u0000CHIP0\u0000)\n"
    )


def test_inline_placeholder_cross_expansion_between_link_code_and_chip() -> None:
    # A link href containing \u0000CODE0\u0000 alongside an inline code span, and a code span
    # containing \u0000CHIP0\u0000 alongside a chip, must never cross-expand in multi-pass replace.
    src = (
        "[a](https://example.test/\u0000CODE0\u0000) `code \u0000CHIP0\u0000` [ ]\n"
        "And `\u0000VCPH0\u0000` with [b](https://example.test/\u0000VCPH0\u0000) and [~]\n"
    )
    res = _run_node({"mode": "render_and_scan", "src": src, "occ": 1, "newMark": "x"})
    _assert_clean_links_and_occ_parity(res)
    rendered = res["html"]
    assert "undefined" not in rendered
    assert 'href="https://example.test/\u0000CODE0\u0000"' in rendered, rendered
    assert "<code>code \u0000CHIP0\u0000</code>" in rendered, rendered
    assert "<code>\u0000VCPH0\u0000</code>" in rendered, rendered
    assert 'href="https://example.test/\u0000VCPH0\u0000"' in rendered, rendered
    assert _rendered_occs(rendered) == [(0, " "), (1, "~")]
    assert rendered.count("md-status") == 2
