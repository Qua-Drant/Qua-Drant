#!/usr/bin/env python3
"""Layout invariants for the README pair: language badges, centered tables and stats anchors."""

from __future__ import annotations

import re
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path


ROOT_DIR = Path(__file__).resolve().parent.parent
ASSETS = ROOT_DIR / "assets"
SVG_NS = "{http://www.w3.org/2000/svg}"
GITHUB_LIGHT_BG = "#ffffff"
GITHUB_DARK_BG = "#0d1117"

READMES = {
    "README.md": {"badge_lang": "zh", "target": "README.zh-CN.md", "alt": "中文版", "toc": "City Directory"},
    "README.zh-CN.md": {"badge_lang": "en", "target": "README.md", "alt": "English", "toc": "城市导览"},
}
STATS_KEYS = {
    "README.md": [
        "star:GAMOF", "star:Tideline", "star:VoxAero", "star:2025_LiDAR_PCTools", "star:P2Txt",
        "star:gpool", "star:strandline", "star:Tuneprint", "commits:total", "commits:as_of",
        "commits:peak", "commits:peak_count", "contributions:total",
    ],
    "README.zh-CN.md": [
        "star:GAMOF", "star:Tideline", "star:VoxAero", "star:2025_LiDAR_PCTools", "star:P2Txt",
        "star:gpool", "star:strandline", "star:Tuneprint", "commits:total", "commits:as_of",
        "commits:peak", "commits:peak_count", "commits:total", "contributions:total",
    ],
}
REPO_LINKS = [
    "https://github.com/Qua-Drant/GAMOF",
    "https://github.com/Qua-Drant/Tideline",
    "https://github.com/Qua-Drant/VoxAero",
    "https://github.com/Qua-Drant/2025_LiDAR_PCTools",
    "https://github.com/Qua-Drant/P2Txt",
    "https://github.com/Qua-Drant/gpool",
    "https://github.com/Qua-Drant/strandline",
    "https://github.com/Qua-Drant/Tuneprint",
]


def relative_luminance(hex_color: str) -> float:
    channels = [int(hex_color[i:i + 2], 16) / 255 for i in (1, 3, 5)]
    lin = [c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in channels]
    return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]


def contrast_ratio(a: str, b: str) -> float:
    la, lb = sorted((relative_luminance(a), relative_luminance(b)), reverse=True)
    return (la + 0.05) / (lb + 0.05)


def read(name: str) -> str:
    return (ROOT_DIR / name).read_text(encoding="utf-8")


class LanguageBadgeSvgTests(unittest.TestCase):
    def badge_paths(self):
        return [ASSETS / f"badge-lang-{lang}-{theme}.svg" for lang in ("zh", "en") for theme in ("light", "dark")]

    def test_badges_are_valid_sized_xml(self) -> None:
        for path in self.badge_paths():
            with self.subTest(badge=path.name):
                root = ET.fromstring(path.read_bytes())
                self.assertEqual(root.tag, f"{SVG_NS}svg")
                width, height = float(root.get("width")), float(root.get("height"))
                self.assertGreaterEqual(height, 18)
                self.assertLessEqual(height, 20)
                self.assertEqual(root.get("viewBox"), f"0 0 {root.get('width')} {root.get('height')}")
                self.assertGreater(width, height)

    def test_badges_are_self_contained(self) -> None:
        for path in self.badge_paths():
            with self.subTest(badge=path.name):
                text = path.read_text(encoding="utf-8")
                # The SVG namespace declaration is the only URI allowed; nothing is fetched.
                without_ns = text.replace('xmlns="http://www.w3.org/2000/svg"', "", 1)
                self.assertNotRegex(without_ns, r"(?i)https?:|//[a-z]|href|url\(|@import|<script|<image|<foreignObject")

    def test_badge_text_and_edge_contrast(self) -> None:
        for path in self.badge_paths():
            with self.subTest(badge=path.name):
                root = ET.fromstring(path.read_bytes())
                rects = root.findall(f"{SVG_NS}rect")
                edge, paper, segment, globe = (rects[i].get("fill") for i in (0, 4, 5, 6))
                ink = root.find(f"{SVG_NS}text").get("fill")
                page_bg = GITHUB_DARK_BG if path.stem.endswith("dark") else GITHUB_LIGHT_BG
                self.assertGreaterEqual(contrast_ratio(ink, paper), 4.5)
                self.assertGreaterEqual(contrast_ratio(globe, segment), 4.5)
                self.assertGreaterEqual(contrast_ratio(edge, page_bg), 4.5)

    def test_badge_label_matches_language(self) -> None:
        labels = {"zh": "中文版", "en": "English"}
        for path in self.badge_paths():
            with self.subTest(badge=path.name):
                root = ET.fromstring(path.read_bytes())
                lang = path.stem.split("-")[2]
                self.assertEqual(root.find(f"{SVG_NS}text").text, labels[lang])
                self.assertEqual(root.get("aria-label"), labels[lang])


class ReadmeLayoutTests(unittest.TestCase):
    def test_no_top_right_language_link(self) -> None:
        for name in READMES:
            with self.subTest(readme=name):
                self.assertNotIn('<p align="right">', read(name))

    def test_intro_ends_with_theme_aware_language_badge(self) -> None:
        for name, cfg in READMES.items():
            with self.subTest(readme=name):
                text = read(name)
                intro = re.search(r'<p align="center">\n(.*?)\n</p>', text, re.S)
                self.assertIsNotNone(intro)
                body = intro.group(1)
                lang = cfg["badge_lang"]
                badge = (
                    f'<a href="./{cfg["target"]}"><picture>'
                    f'<source media="(prefers-color-scheme: dark)" srcset="./assets/badge-lang-{lang}-dark.svg">'
                    f'<source media="(prefers-color-scheme: light)" srcset="./assets/badge-lang-{lang}-light.svg">'
                    f'<img src="./assets/badge-lang-{lang}-light.svg" alt="{cfg["alt"]}"'
                )
                self.assertIn(badge, body)
                self.assertTrue(body.rstrip().endswith("</picture></a>"))
                self.assertEqual(body.count("<br>"), 1)
                self.assertNotIn("**", body)
                root = ET.fromstring(ROOT_DIR.joinpath("assets", f"badge-lang-{lang}-light.svg").read_bytes())
                self.assertIn(f'width="{root.get("width")}" height="{root.get("height")}"', body)

    def test_city_directory_is_wrapped_in_centered_block(self) -> None:
        for name, cfg in READMES.items():
            with self.subTest(readme=name):
                text = read(name)
                block = re.search(r'<div align="center">\n\n<details>\n<summary><strong>(.*?)</strong></summary>\n\n(.*?)\n\n</details>\n\n</div>', text, re.S)
                self.assertIsNotNone(block)
                self.assertEqual(block.group(1), cfg["toc"])
                rows = block.group(2).splitlines()
                self.assertEqual(rows[1], "| :--- | :--- |")
                self.assertEqual(len(rows), 6)

    def test_tool_table_is_centered(self) -> None:
        for name in READMES:
            with self.subTest(readme=name):
                text = read(name)
                start = text.index("tool-lidar-dark.svg")
                opening = text.rfind("<table", 0, start)
                self.assertEqual(text[opening:text.index(">", opening) + 1], '<table align="center">')
                self.assertEqual(text.count('<table align="center">'), 1)

    def test_stats_anchors_and_repo_links_are_preserved(self) -> None:
        for name, keys in STATS_KEYS.items():
            with self.subTest(readme=name):
                text = read(name)
                self.assertEqual(re.findall(r"<!-- stats:(\S+) -->", text), keys)
                self.assertEqual(re.findall(r"<!-- /stats:(\S+) -->", text), keys)
                for link in REPO_LINKS:
                    self.assertIn(f'href="{link}"', text)
                self.assertNotIn("Qua-Drant/Strandline", text)

    def test_public_files_carry_no_contact_or_local_paths(self) -> None:
        files = list(READMES) + [f"assets/badge-lang-{l}-{t}.svg" for l in ("zh", "en") for t in ("light", "dark")]
        for name in files:
            with self.subTest(file=name):
                text = read(name)
                self.assertNotRegex(text, r"[\w.+-]+@[\w-]+\.[\w.]+")
                self.assertNotRegex(text, r"(?<![\w/])[A-Za-z]:[\\/]")


if __name__ == "__main__":
    unittest.main()
