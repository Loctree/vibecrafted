import base64
import json
import pathlib
import re
import subprocess
import sys
import tempfile
import unittest

SKILL_ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPT = SKILL_ROOT / "scripts" / "atlas_gen.py"
EXAMPLES = SKILL_ROOT / "examples"

sys.path.insert(0, str(SKILL_ROOT / "scripts"))
import atlas_gen


class TestAtlasGen(unittest.TestCase):
    def test_copy_markdown_matches_twin_without_expanding_data_as_html(self):
        for name, builder in (
            ("report", atlas_gen.build_report),
            ("atlas", atlas_gen.build_atlas),
            ("eval", atlas_gen.build_eval),
        ):
            with self.subTest(name=name):
                data = json.loads((EXAMPLES / f"sample-{name}.json").read_text())
                if name == "report":
                    data["lead"] = "Żółć 🌱 </script> {{SCRIPT_BODY}}"
                page, md = builder(data)
                self.assertEqual(page.count('id="copy-markdown"'), 1)
                self.assertIn(">Copy as markdown</button>", page)
                self.assertIn('id="copy-export"', page)
                encoded = re.search(r'atob\("([^"]+)"\)', page)
                self.assertIsNotNone(encoded)
                self.assertEqual(base64.b64decode(encoded[1]).decode(), md)
                if name == "report":
                    self.assertIn(data["lead"], md)
                    self.assertIn(data["sections"][2]["details"][0]["body"], md)
                    self.assertNotIn(data["lead"], page)
                    self.assertIn(data["decisions"][0]["question"], md)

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
            self.assertIn('data-shade="travertine"', html_text)
            self.assertIn('data-shade="warm-charcoal"', html_text)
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
