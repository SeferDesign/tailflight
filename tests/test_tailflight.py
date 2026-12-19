import io
import json
import os
import plistlib
import struct
import subprocess
import sys
import tempfile
import unittest
import urllib.request
import zipfile
import zlib
from pathlib import Path

from tailflight import bundle, cli, page

INFO = {"CFBundleIdentifier": "com.example.demo", "CFBundleDisplayName": "Demo", "CFBundleShortVersionString": "1.2",
        "CFBundleVersion": "2612190013", "CFBundleIcons": {"CFBundlePrimaryIcon": {"CFBundleIconFiles": ["Icon60x60"]}}}


def png(width, height, pixels):
    """An ordinary RGBA PNG; pixels is a flat list of (r, g, b, a)."""
    raw = b"".join(b"\0" + b"".join(bytes(p) for p in pixels[y * width:(y + 1) * width]) for y in range(height))
    return bundle.PNG_SIGNATURE + bundle._chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)) \
        + bundle._chunk(b"IDAT", zlib.compress(raw)) + bundle._chunk(b"IEND", b"")


def cgbi(width, height, pixels):
    """What Xcode makes of it: premultiplied BGRA, raw deflate, a CgBI chunk first."""
    raw = b""
    for y in range(height):
        raw += b"\0"
        for r, g, b, a in pixels[y * width:(y + 1) * width]:
            raw += bytes((b * a // 255, g * a // 255, r * a // 255, a))
    deflate = zlib.compressobj(9, zlib.DEFLATED, -15)
    body = deflate.compress(raw) + deflate.flush()
    return bundle.PNG_SIGNATURE + bundle._chunk(b"CgBI", b"\x50\x00\x20\x06") \
        + bundle._chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)) + bundle._chunk(b"IDAT", body) \
        + bundle._chunk(b"IEND", b"")


def decode(data):
    chunks = dict(bundle._chunks(data))
    width, height = struct.unpack(">II", chunks[b"IHDR"][:8])
    raw = zlib.decompress(chunks[b"IDAT"])
    return [tuple(raw[y * (width * 4 + 1) + 1 + x * 4:y * (width * 4 + 1) + 5 + x * 4]) for y in range(height) for x in range(width)]


def make_ipa(path, icon):
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("Payload/Demo.app/Info.plist", plistlib.dumps(INFO))
        z.writestr("Payload/Demo.app/Icon60x60@2x.png", icon)
        z.writestr("Payload/Demo.app/Icon60x60@3x.png", icon + b"")
        z.writestr("Payload/Demo.app/Frameworks/x/Info.plist", b"nested, not the app's")


class PageTests(unittest.TestCase):
    def test_page_has_everything_asked_for_and_escapes(self):
        html = page.render_page("https://m.ts.net:1", "A <b>&", "1.0", "42", "2026-12-19T18:13:00Z", "icon.svg", "t.png", None)
        for needle in ("A &lt;b&gt;&amp;", 'src="icon.svg"', "Version 1.0", "Build 42", 'datetime="2026-12-19T18:13:00Z"',
                       "Dec 19, 2026, 6:13 PM UTC", "How to install", 'rel="apple-touch-icon" href="t.png"',
                       'href="itms-services://?action=download-manifest&amp;url=https://m.ts.net:1/manifest.plist"'):
            self.assertIn(needle, html)
        self.assertNotIn("A <b>", html)

    def test_custom_steps_are_text_and_version_equal_to_build_is_shown_once(self):
        html = page.render_page("https://m.ts.net:1", "App", "42", "42", "2026-12-19T00:05:00Z", None, None, ["Do <this>"])
        self.assertIn("<li>Do &lt;this&gt;</li>", html)
        self.assertNotIn("Version", html)
        self.assertIn("12:05 AM UTC", html)

    def test_manifest(self):
        data = plistlib.loads(page.render_manifest("https://m.ts.net:1", "A-1.ipa", "com.example.a", "1.0", "A & B"))
        item = data["items"][0]
        self.assertEqual(item["assets"][0]["url"], "https://m.ts.net:1/A-1.ipa")
        self.assertEqual(item["metadata"]["title"], "A & B")


class BundleTests(unittest.TestCase):
    def test_cgbi_becomes_an_ordinary_png(self):
        pixels = [(200, 40, 10, 255), (0, 0, 0, 0), (100, 150, 200, 255), (255, 255, 255, 255)]
        out = bundle.standard_png(cgbi(2, 2, pixels))
        self.assertNotIn(b"CgBI", out)
        self.assertEqual(decode(out), pixels)
        plain = png(2, 2, pixels)
        self.assertIs(bundle.standard_png(plain), plain)

    def test_reads_an_ipa_and_picks_the_largest_icon(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "Demo.ipa"
            make_ipa(path, cgbi(2, 2, [(1, 2, 3, 255)] * 4))
            info = bundle.read_bundle(path)
        self.assertEqual((info.title, info.bundle_id, info.short_version, info.build), ("Demo", "com.example.demo", "1.2", "2612190013"))
        self.assertEqual(decode(info.icon), [(1, 2, 3, 255)] * 4)

    def test_not_an_ipa(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "x.ipa").write_text("nope")
            with self.assertRaises(bundle.BundleError):
                bundle.read_bundle(Path(d) / "x.ipa")


class PublishTests(unittest.TestCase):
    def run_cli(self, *args):
        return subprocess.run([sys.executable, "-c", "import sys; from tailflight.cli import main; sys.exit(main(sys.argv[1:]))", *args],
                              capture_output=True, text=True)

    def test_publish_serve_republish_stop(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            make_ipa(d / "Demo.ipa", png(2, 2, [(9, 9, 9, 255)] * 4))
            (d / "icon.svg").write_text('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1 1"><path d="M0 0h1v1H0z"/></svg>')
            common = ["--no-serve", "--out", str(d / "ota"), "--local-port", "38591"]
            done = self.run_cli("publish", *common, "--ipa", str(d / "Demo.ipa"), "--icon", str(d / "icon.svg"), "--app-version", "dev-1",
                                "--on-ready", "echo ready:$TAILFLIGHT_BUILD > %s" % (d / "hook"), "--minutes", "1")
            try:
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertEqual((d / "hook").read_text().strip(), "ready:2612190013")
                latest = json.loads((d / "ota/latest.json").read_text())
                # What the apps read stays as it was, with the title and files added.
                self.assertEqual({k: latest[k] for k in ("version", "build", "short_version", "bundle_id")},
                                 {"version": "dev-1", "build": "2612190013", "short_version": "1.2", "bundle_id": "com.example.demo"})
                self.assertEqual(latest["ipa"], "Demo-2612190013.ipa")
                base = "http://127.0.0.1:38591/"
                self.assertIn("Build 2612190013", urllib.request.urlopen(base).read().decode())
                self.assertEqual(urllib.request.urlopen(base + "icon.svg").headers["Content-Type"], "image/svg+xml")
                self.assertEqual(urllib.request.urlopen(base + "manifest.plist").headers["Content-Type"], "text/xml")
                self.assertEqual(json.load(urllib.request.urlopen(base + "status.json")), {"ipa_downloads": 0})
                urllib.request.urlopen(base + latest["ipa"]).read()
                self.assertEqual(json.load(urllib.request.urlopen(base + "status.json")), {"ipa_downloads": 1})

                # Serving the last build again, under another title, needs no app.
                again = self.run_cli("publish", *common, "--title", "Renamed", "--url", "http://127.0.0.1:38591")
                self.assertEqual(again.returncode, 0, again.stderr)
                self.assertIn("<h1>Renamed</h1>", urllib.request.urlopen(base).read().decode())
            finally:
                self.run_cli("stop", "--out", str(d / "ota"), "--local-port", "38591")
            with self.assertRaises(OSError):
                urllib.request.urlopen("http://127.0.0.1:38591/", timeout=2)

    def test_a_config_file_in_the_apps_repo_is_all_it_needs(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            (d / "assets").mkdir()
            (d / "assets/icon.png").write_bytes(png(1, 1, [(5, 5, 5, 255)]))
            make_ipa(d / "Demo.ipa", png(2, 2, [(9, 9, 9, 255)] * 4))
            (d / "tailflight.json").write_text(json.dumps({
                "title": "Configured", "icon": "assets/icon.png", "out": "dist/ota", "local_port": 38592, "steps": ["Tap it <now>"]}))
            elsewhere = d / "elsewhere"
            elsewhere.mkdir()
            run = lambda *a: subprocess.run([sys.executable, "-c", "import sys; from tailflight.cli import main; sys.exit(main(sys.argv[1:]))", *a],
                                            capture_output=True, text=True, cwd=str(d),
                                            env=dict(os.environ, PYTHONPATH=str(Path(bundle.__file__).resolve().parent.parent)))
            try:
                done = run("publish", "--no-serve", "--ipa", "Demo.ipa", "--minutes", "1")
                self.assertEqual(done.returncode, 0, done.stderr)
                html = (d / "dist/ota/index.html").read_text()
                self.assertIn("<h1>Configured</h1>", html)
                self.assertIn("<li>Tap it &lt;now&gt;</li>", html)
                self.assertTrue((d / "dist/ota/icon.png").exists())
                self.assertEqual(urllib.request.urlopen("http://127.0.0.1:38592/status.json").status, 200)
            finally:
                run("stop")

    def test_refuses_443_and_nothing_to_serve(self):
        self.assertEqual(self.run_cli("publish", "--no-serve", "--port", "443").returncode, 64)
        with tempfile.TemporaryDirectory() as d:
            done = self.run_cli("publish", "--no-serve", "--out", str(Path(d) / "ota"))
            self.assertEqual(done.returncode, 64)
            self.assertIn("Nothing to serve", done.stderr)


if __name__ == "__main__":
    unittest.main()
