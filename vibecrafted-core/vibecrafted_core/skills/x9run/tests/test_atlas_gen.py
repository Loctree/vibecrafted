import json
import pathlib
import subprocess
import sys
import tempfile
import unittest
from html.parser import HTMLParser

SKILL_ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPT = SKILL_ROOT / "scripts" / "atlas_gen.py"
EXAMPLES = SKILL_ROOT / "examples"

sys.path.insert(0, str(SKILL_ROOT / "scripts"))
import atlas_gen


class AtlasStructure(HTMLParser):
    VOID_TAGS = frozenset(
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
        self.stack = []
        self.editable_ids = set()
        self.violations = []

    def handle_starttag(self, tag, attrs) -> None:
        attrs = dict(attrs)
        classes = (attrs.get("class") or "").split()
        inside_editor = any(
            "data-editable" in parent
            or "edit-content" in (parent.get("class") or "").split()
            for _, parent in self.stack
        )
        if "data-editable" in attrs:
            block_id = attrs["data-editable"]
            if inside_editor or block_id in self.editable_ids:
                self.violations.append(("nested or duplicate editor", block_id))
            self.editable_ids.add(block_id)
        if inside_editor and (
            attrs.get("type") == "radio"
            or "data-dec-note" in attrs
            or "data-band-note" in attrs
            or "dec-opts" in classes
            or "v-btn" in classes
            or "band-foot" in classes
        ):
            self.violations.append((tag, attrs))
        if tag not in self.VOID_TAGS:
            self.stack.append((tag, attrs))

    def handle_endtag(self, tag) -> None:
        if self.stack and self.stack[-1][0] == tag:
            self.stack.pop()


class TestAtlasGen(unittest.TestCase):
    def test_init_and_render_atlas_produces_valid_offline_html_and_md(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = pathlib.Path(td)
            json_path = tmp / "atlas.json"
            html_path = tmp / "atlas.html"
            md_path = tmp / "atlas.md"

            r_init = subprocess.run(
                [sys.executable, str(SCRIPT), "init-atlas", "--output", str(json_path)],
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertTrue(json.loads(r_init.stdout)["ok"])
            self.assertTrue(json_path.is_file())

            r_render = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPT),
                    "render-atlas",
                    "--input",
                    str(json_path),
                    "--output",
                    str(html_path),
                    "--markdown",
                    str(md_path),
                ],
                capture_output=True,
                text=True,
                check=True,
            )
            receipt = json.loads(r_render.stdout)
            self.assertTrue(receipt["ok"])
            self.assertTrue(receipt["validation"]["ok"])
            html_text = html_path.read_text(encoding="utf-8")
            self.assertIn('data-style="centrala"', html_text)
            self.assertIn('data-theme="light"', html_text)
            self.assertIn("Copy as markdown", html_text)
            self.assertIn("Kopiuj decyzje i uwagi", html_text)
            self.assertIn("Copy as markdown · sam plan", html_text)
            self.assertIn("bez zaznaczeń i uwag", html_text)
            self.assertIn("Przejrzyj decyzje", html_text)
            self.assertIn('aria-label="Formularz decyzji"', html_text)
            self.assertIn(">Decyzje (1)</h2>", html_text)
            self.assertIn('placeholder="Opcjonalna uwaga..."', html_text)
            self.assertIn('const out = ["# Decyzje — "', html_text)
            self.assertIn("localStorage", html_text)
            self.assertIn("Band 1", html_text)
            self.assertIn("Band 2", html_text)
            self.assertIn("# Example Product", md_path.read_text(encoding="utf-8"))

            # Determinism check
            html_path_2 = tmp / "atlas2.html"
            subprocess.run(
                [
                    sys.executable,
                    str(SCRIPT),
                    "render-atlas",
                    "--input",
                    str(json_path),
                    "--output",
                    str(html_path_2),
                ],
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertEqual(html_text, html_path_2.read_text(encoding="utf-8"))

    def test_centrala_atlas_validation_does_not_require_mineral_shades(self) -> None:
        html_text, _ = atlas_gen.build_atlas(
            json.loads((EXAMPLES / "sample-atlas.json").read_text(encoding="utf-8"))
        )
        result = atlas_gen.validate_html_content(html_text)
        self.assertTrue(result["ok"], result["errors"])

    def test_decision_controls_and_editable_prose_share_the_offline_atlas(self) -> None:
        sample = json.loads(
            (EXAMPLES / "sample-atlas.json").read_text(encoding="utf-8")
        )
        html_text, _ = atlas_gen.build_atlas(sample)
        for marker in (
            'type="radio"',
            "data-dec-note=",
            "data-band-note=",
            "Kopiuj decyzje i uwagi",
            'class="edit-content"',
            "Pobierz czysty HTML",
            ">Reset</button>",
            "<script data-theme-init>",
            "centrala_theme_v1",
            "prefers-color-scheme",
        ):
            self.assertIn(marker, html_text)
        self.assertLess(
            html_text.index("<script data-theme-init>"), html_text.index("<style>")
        )

        structure = AtlasStructure()
        structure.feed(html_text)
        structure.close()
        self.assertFalse(structure.stack)
        self.assertEqual(structure.violations, [])
        self.assertTrue(
            {"hero-prose", "routing-prose", "engine-audit"} <= structure.editable_ids
        )
        for decision in sample["decisions"]:
            self.assertIn(f"dec-prose-{decision['id']}", structure.editable_ids)
        for band in sample["bands"]:
            for field in ("summary", "keep", "drop", "cuts"):
                self.assertIn(f"band-{field}-{band['id']}", structure.editable_ids)

        result = atlas_gen.validate_html_content(html_text)
        self.assertTrue(result["ok"], result["errors"])
        self.assertTrue(result["js_checked"])
        self.assertNotRegex(html_text, r"(?i)https?://|(?:src|href)\s*=\s*[\"']//")

    def test_render_eval_converts_latex_and_injects_machine_grades(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = pathlib.Path(td)
            html_path = tmp / "eval.html"
            md_path = tmp / "eval.md"
            r = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPT),
                    "render-eval",
                    "--input",
                    str(EXAMPLES / "sample-eval.json"),
                    "--output",
                    str(html_path),
                    "--markdown",
                    str(md_path),
                ],
                capture_output=True,
                text=True,
                check=True,
            )
            receipt = json.loads(r.stdout)
            self.assertTrue(receipt["ok"])
            self.assertTrue(receipt["validation"]["ok"])
            html_text = html_path.read_text(encoding="utf-8")
            # LaTeX math must be converted cleanly with zero raw leaks
            self.assertIn('<span class="frac">', html_text)
            self.assertIn("µ", html_text)
            self.assertIn("⇒", html_text)
            self.assertNotIn(r"\frac{", html_text)
            self.assertNotIn(r"\text{", html_text)
            # Machine grades injected
            self.assertIn("Ocena maszynowa: ZDAŁ · 5/5", html_text)
            self.assertIn("Ocena maszynowa: OBLAŁ · 2/5", html_text)
            self.assertIn("Poniżej 5/5 (1)", html_text)

    def test_validate_catches_cdn_and_raw_latex_leaks(self) -> None:
        bad_cdn = '<html data-shade="travertine"><script src="https://cdn.example.com/app.js"></script></html>'
        res_cdn = atlas_gen.validate_html_content(bad_cdn)
        self.assertFalse(res_cdn["ok"])
        self.assertTrue(any("offline" in e.lower() for e in res_cdn["errors"]))

        bad_latex = (
            '<div data-shade="travertine" data-shade="limestone" '
            'data-shade="soft-graphite" data-shade="warm-charcoal">\\frac{56}{20}</div>'
        )
        res_latex = atlas_gen.validate_html_content(bad_latex)
        self.assertFalse(res_latex["ok"])
        self.assertTrue(any("LaTeX" in e for e in res_latex["errors"]))

    def test_script_block_pattern_is_case_attribute_and_end_tag_tolerant(self) -> None:
        shades = (
            'data-shade="travertine" data-shade="limestone" '
            'data-shade="soft-graphite" data-shade="warm-charcoal"'
        )
        for opening, closing in (
            ("<script>", "</script>"),
            ("<SCRIPT>", "</SCRIPT>"),
            ('<script type="module">', "</script >"),
            ("<ScRiPt\n>", "</script\t>"),
            ("<script>", "</script\t\n bar>"),
        ):
            # A LaTeX-looking string inside a script must not count as a leak.
            doc = f"<div {shades}>{opening}var a = '\\frac{{1}}{{2}}';{closing}</div>"
            res = atlas_gen.validate_html_content(doc)
            self.assertFalse(
                any("LaTeX" in e for e in res["errors"]), (opening, closing, res)
            )
        # Non-JS typed blocks are skipped by the node syntax check.
        json_doc = (
            f'<div {shades}><script type="application/json">{{"a": 1}}</script></div>'
        )
        self.assertFalse(atlas_gen.validate_html_content(json_doc)["errors"])

    def test_validate_cli_subcommand_writes_receipt(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = pathlib.Path(td)
            html_path = tmp / "atlas.html"
            receipt_path = tmp / "val.json"
            subprocess.run(
                [
                    sys.executable,
                    str(SCRIPT),
                    "render-atlas",
                    "--input",
                    str(EXAMPLES / "sample-atlas.json"),
                    "--output",
                    str(html_path),
                ],
                check=True,
                capture_output=True,
            )
            r = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPT),
                    "validate",
                    "--html",
                    str(html_path),
                    "--output",
                    str(receipt_path),
                ],
                capture_output=True,
                text=True,
                check=True,
            )
            parsed = json.loads(r.stdout)
            self.assertTrue(parsed["ok"])
            self.assertTrue(parsed["js_checked"])
            self.assertTrue(json.loads(receipt_path.read_text(encoding="utf-8"))["ok"])


if __name__ == "__main__":
    unittest.main()
