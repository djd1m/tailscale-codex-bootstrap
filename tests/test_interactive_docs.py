"""Offline artifact contracts; these checks do not verify deployed infrastructure."""
from html.parser import HTMLParser
from pathlib import Path
import shutil
import subprocess
import unittest
from urllib.parse import urlparse
import xml.etree.ElementTree as ET


ROOT = Path(__file__).resolve().parents[1]
DOCS = ROOT / "docs" / "interactive"
REPO_DOCS = "https://github.com/djd1m/tailscale-codex-bootstrap/blob/main/docs/"
NODES = {"client", "route", "connector", "nat", "endpoint", "direct", "host"}
MODES = {"traffic", "setup", "acceptance"}


class PageParser(HTMLParser):
    def __init__(self, source):
        super().__init__()
        self.elements = []
        self.scripts = []
        self.in_script = False
        self.feed(source)

    def handle_starttag(self, tag, attrs):
        self.elements.append((tag, dict(attrs)))
        if tag == "script":
            self.in_script = True
            self.scripts.append("")

    def handle_endtag(self, tag):
        if tag == "script":
            self.in_script = False

    def handle_data(self, data):
        if self.in_script:
            self.scripts[-1] += data


class InteractiveDocsTests(unittest.TestCase):
    def test_self_contained_accessible_russian_explainer(self):
        self.assertTrue((DOCS / "index.html").is_file(), "interactive explainer is missing")
        source = (DOCS / "index.html").read_text(encoding="utf-8")
        page = PageParser(source)
        self.assertIn(("html", {"lang": "ru"}), page.elements)
        ids = [a["id"] for _, a in page.elements if "id" in a]
        self.assertEqual(len(ids), len(set(ids)), "duplicate HTML/SVG IDs")
        buttons = [a for tag, a in page.elements if tag == "button"]
        self.assertEqual({a["data-node"] for a in buttons if "data-node" in a}, NODES)
        self.assertEqual({a["data-mode"] for a in buttons if "data-mode" in a}, MODES)
        for attrs in buttons:
            self.assertEqual(attrs.get("type"), "button")
            self.assertIn(attrs.get("aria-pressed"), {"true", "false"})
            self.assertIn(attrs.get("aria-controls"), ids)
        details = [a for _, a in page.elements if "data-detail" in a]
        self.assertEqual({a["data-detail"] for a in details}, NODES)
        self.assertTrue(all("hidden" not in a for a in details), "no-JS fallback must retain details")
        self.assertEqual(len([a for _, a in page.elements if "data-copy" in a]), len(NODES) * len(MODES))
        self.assertTrue(any(a.get("aria-live") == "polite" for _, a in page.elements))
        for tag, attrs in page.elements:
            for attribute in ("aria-labelledby", "aria-describedby"):
                for target in attrs.get(attribute, "").split():
                    self.assertIn(target, ids)
            if "href" in attrs:
                href = attrs["href"]
                if href.startswith(REPO_DOCS):
                    self.assertTrue((ROOT / "docs" / href.removeprefix(REPO_DOCS)).is_file(), href)
                elif not href.startswith("#"):
                    self.assertFalse(urlparse(href).scheme, "explanatory links must use repo docs URLs")
                    self.assertTrue((DOCS / href).is_file(), href)
            self.assertFalse(any(key.startswith("on") for key in attrs), "no inline event handlers")
            if tag == "script":
                self.assertNotIn("src", attrs)
            if tag == "link":
                self.fail("no external styles/fonts")
        self.assertIn("prefers-reduced-motion", source)
        self.assertIn(":focus-visible", source)
        self.assertIn("<noscript>", source)
        for warning in ("fail-closed", "CDN", "всех процессов", "NETWORK_VERIFIED", "CODEX_VERIFIED", "не подтверждает"):
            self.assertIn(warning, source)
        self.assertEqual(len(page.scripts), 1)
        if shutil.which("node"):
            result = subprocess.run(["node", "--check"], input=page.scripts[0], text=True, capture_output=True, check=False)
            self.assertEqual(result.returncode, 0, result.stderr)
        else:
            self.skipTest("Node.js unavailable: JS syntax check not run")

    def test_packet_flow_has_pause_control_and_reduced_motion_fallback(self):
        source = (DOCS / "index.html").read_text(encoding="utf-8")
        page = PageParser(source)
        controls = [a for tag, a in page.elements if tag == "button" and a.get("id") == "motion-toggle"]
        self.assertEqual(len(controls), 1, "packet motion needs an accessible pause control")
        self.assertEqual(controls[0].get("aria-controls"), "architecture-map")
        packets = [a for _, a in page.elements if "packet" in a.get("class", "").split()]
        self.assertEqual(len(packets), 5, "animate each of the five existing path segments")
        self.assertIn("@keyframes packet-travel", source)
        self.assertIn("animation-play-state:paused", source)
        self.assertIn("matchMedia('(prefers-reduced-motion: reduce)')", source)
        self.assertIn("data-motion", source)

    def test_readme_svg_animates_existing_paths_without_javascript(self):
        root = ET.parse(DOCS / "architecture.svg").getroot()
        ns = {"s": "http://www.w3.org/2000/svg"}
        packets = [e for e in root.findall(".//s:circle", ns) if "packet" in e.get("class", "").split()]
        self.assertEqual(len(packets), 5, "README preview should show both packet paths")
        self.assertTrue(all("offset-path:path(" in e.get("style", "") for e in packets))
        style_element = root.find("s:style", ns)
        self.assertIsNotNone(style_element)
        assert style_element is not None
        style = " ".join(style_element.itertext())
        self.assertIn("@keyframes packet-travel", style)
        self.assertIn("prefers-reduced-motion", style)
        self.assertIn(".packet { display:none; }", style)
        self.assertFalse(root.findall(".//s:script", ns))

    def test_diagrams_describe_guarded_launch_not_an_unprotected_codex(self):
        svg = ET.parse(DOCS / "architecture.svg").getroot()
        html = (DOCS / "index.html").read_text(encoding="utf-8")
        for source in (" ".join(svg.itertext()), html):
            with self.subTest(artifact="svg" if source != html else "html"):
                self.assertIn("login/launch", source)
                self.assertIn("SO_BINDTODEVICE", source)
                self.assertNotIn("Нет fail-closed", source)
                self.assertNotIn("Постоянного fail-closed нет", source)
                self.assertNotIn("Строгого fail-closed нет", source)
        ns = {"s": "http://www.w3.org/2000/svg"}
        labels = " ".join(e.text or "" for e in svg.findall(".//s:text", ns))
        for label in ("Приватный netns", "TCP/443 relay", "Другие процессы", "Fail-closed: login/launch"):
            self.assertIn(label, labels, "the visible README diagram must explain the guard")
        self.assertIn("Глобального kill switch для VM нет", labels)
        self.assertIn("Для остальных процессов VM fail-closed не установлен", html)

    def test_direct_path_starts_at_host_processes_not_guarded_relay(self):
        svg = ET.parse(DOCS / "architecture.svg").getroot()
        ns = {"s": "http://www.w3.org/2000/svg"}
        host = svg.find("s:rect[@id='host-processes']", ns)
        self.assertIsNotNone(host, "host traffic needs a separate source node")
        assert host is not None
        direct = svg.find("s:path[@class='direct']", ns)
        self.assertIsNotNone(direct)
        assert direct is not None
        self.assertEqual(direct.get("data-source"), "host-processes")
        x = float(host.attrib["x"]) + float(host.attrib["width"]) / 2
        y = float(host.attrib["y"]) + float(host.attrib["height"])
        self.assertTrue(direct.get("d", "").startswith(f"M{x:g} {y:g}V"))
        page = PageParser((DOCS / "index.html").read_text(encoding="utf-8"))
        self.assertTrue(any(a.get("id") == "host-processes" for _, a in page.elements))
        direct_paths = [a for tag, a in page.elements if tag == "path" and "direct-wire" in a.get("class", "").split()]
        self.assertEqual(len(direct_paths), 1)
        self.assertEqual(direct_paths[0].get("data-source"), "host-processes")

    def test_motion_is_visible_along_the_whole_flow_not_only_tiny_dots(self):
        svg = (DOCS / "architecture.svg").read_text(encoding="utf-8")
        html = (DOCS / "index.html").read_text(encoding="utf-8")
        for source in (svg, html):
            self.assertIn("@keyframes flow-stream", source, "long flow lines must visibly move")
            self.assertIn("stroke-dashoffset", source)
        self.assertIn('data-motion="paused"] .wire', html, "pause must stop the flow lines too")
        self.assertIn("architecture.svg?flow=4", (ROOT / "README.md").read_text(encoding="utf-8"))

    def test_static_preview_is_accessible_svg_with_local_interactive_link(self):
        self.assertTrue((DOCS / "architecture.svg").is_file(), "static preview is missing")
        root = ET.parse(DOCS / "architecture.svg").getroot()
        ns = {"s": "http://www.w3.org/2000/svg"}
        self.assertEqual(root.get("role"), "img")
        for element in ("s:title", "s:desc"):
            label = root.find(element, ns)
            self.assertIsNotNone(label)
            assert label is not None
            self.assertTrue(label.text)
        ids = {e.get("id") for e in root.iter() if e.get("id")}
        for target in root.get("aria-labelledby", "").split():
            self.assertIn(target, ids)
        self.assertFalse(root.findall(".//s:script", ns))
        self.assertFalse(root.findall(".//s:foreignObject", ns))
        self.assertTrue(any(a.get("href") == "index.html" for a in root.findall(".//s:a", ns)))
        words = " ".join(root.itertext())
        for label in ("tailscale0", "Docker", "HTTPS", "НЕ транзит", "Другие IP", "fail-closed", "NETWORK_VERIFIED"):
            self.assertIn(label, words)


if __name__ == "__main__":
    unittest.main()
