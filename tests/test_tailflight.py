import json
import os
import plistlib
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request
import zipfile
import zlib
from pathlib import Path
from unittest import mock

from tailflight import bundle, page, server, tailscale

INFO = {"CFBundleIdentifier": "com.example.demo", "CFBundleDisplayName": "Demo", "CFBundleShortVersionString": "1.2",
        "CFBundleVersion": "2612190013", "CFBundleSupportedPlatforms": ["iPhoneOS"],
        "CFBundleIcons": {"CFBundlePrimaryIcon": {"CFBundleIconFiles": ["Icon60x60"]}}}


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def cli_main(*args, cwd=None, env=None):
    """Runs the tool in a fresh process, as a person would."""
    code = "import sys; from tailflight.cli import main; sys.exit(main(sys.argv[1:]))"
    return subprocess.run([sys.executable, "-c", code, *args], capture_output=True, text=True, cwd=cwd,
                          env=dict(os.environ, PYTHONPATH=str(Path(bundle.__file__).resolve().parent.parent), **(env or {})))


def wait_until(condition, seconds=30):
    end = time.time() + seconds
    while time.time() < end:
        if condition():
            return True
        time.sleep(0.1)
    return False


def reachable(port):
    try:
        socket.create_connection(("127.0.0.1", port), timeout=0.5).close()
        return True
    except OSError:
        return False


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


def make_ipa(path, icon, info=INFO):
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("Payload/Demo.app/Info.plist", plistlib.dumps(info))
        z.writestr("Payload/Demo.app/embedded.mobileprovision", b"profile")
        z.writestr("Payload/Demo.app/Icon60x60@2x.png", icon)
        z.writestr("Payload/Demo.app/Icon60x60@3x.png", icon + b"")
        z.writestr("Payload/Demo.app/Frameworks/x/Info.plist", b"nested, not the app's")


def make_app(folder, info=INFO, profile=True):
    """A built .app folder like Xcode's: loose files, an executable, and a framework with a symlink in it."""
    app = Path(folder) / "Demo.app"
    version = app / "Frameworks/Lib.framework/Versions/A"
    version.mkdir(parents=True)
    (app / "Info.plist").write_bytes(plistlib.dumps(info))
    (app / "Icon60x60@2x.png").write_bytes(png(2, 2, [(1, 2, 3, 255)] * 4))
    (app / "Demo").write_bytes(b"#!/bin/sh\n")
    (app / "Demo").chmod(0o755)
    (version / "Lib").write_bytes(b"lib")
    (version.parent / "Current").symlink_to("A")
    if profile:
        (app / "embedded.mobileprovision").write_bytes(b"profile")
    return app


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
        return cli_main(*args)

    def test_publish_serve_republish_stop(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            make_ipa(d / "Demo.ipa", png(2, 2, [(9, 9, 9, 255)] * 4))
            (d / "icon.svg").write_text('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1 1"><path d="M0 0h1v1H0z"/></svg>')
            port = free_port()
            common = ["--no-serve", "--out", str(d / "ota"), "--local-port", str(port)]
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
                base = "http://127.0.0.1:%d/" % port
                self.assertIn("Build 2612190013", urllib.request.urlopen(base).read().decode())
                self.assertEqual(urllib.request.urlopen(base + "icon.svg").headers["Content-Type"], "image/svg+xml")
                self.assertEqual(urllib.request.urlopen(base + "manifest.plist").headers["Content-Type"], "text/xml")
                self.assertEqual(json.load(urllib.request.urlopen(base + "status.json")), {"ipa_downloads": 0})
                urllib.request.urlopen(base + latest["ipa"]).read()
                self.assertEqual(json.load(urllib.request.urlopen(base + "status.json")), {"ipa_downloads": 1})

                # Serving the last build again, under another title, needs no app.
                again = self.run_cli("publish", *common, "--title", "Renamed", "--url", "http://127.0.0.1:%d" % port)
                self.assertEqual(again.returncode, 0, again.stderr)
                self.assertIn("<h1>Renamed</h1>", urllib.request.urlopen(base).read().decode())
            finally:
                self.run_cli("stop", "--out", str(d / "ota"), "--local-port", str(port))
            self.assertFalse(reachable(port))

    def test_a_config_file_in_the_apps_repo_is_all_it_needs(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            (d / "assets").mkdir()
            (d / "assets/icon.png").write_bytes(png(1, 1, [(5, 5, 5, 255)]))
            make_ipa(d / "Demo.ipa", png(2, 2, [(9, 9, 9, 255)] * 4))
            port = free_port()
            (d / "tailflight.json").write_text(json.dumps({
                "title": "Configured", "icon": "assets/icon.png", "out": "dist/ota", "local_port": port, "steps": ["Tap it <now>"],
                "app_version": "7.7", "app_versoin": "typo"}))
            run = lambda *a: cli_main(*a, cwd=str(d))
            try:
                done = run("publish", "--no-serve", "--ipa", "Demo.ipa", "--minutes", "1")
                self.assertEqual(done.returncode, 0, done.stderr)
                html = (d / "dist/ota/index.html").read_text()
                self.assertIn("<h1>Configured</h1>", html)
                self.assertIn("<li>Tap it &lt;now&gt;</li>", html)
                self.assertTrue((d / "dist/ota/icon.png").exists())
                self.assertEqual(json.loads((d / "dist/ota/latest.json").read_text())["version"], "7.7")
                self.assertIn("ignoring 'app_versoin'", done.stderr)
                self.assertEqual(urllib.request.urlopen("http://127.0.0.1:%d/status.json" % port).status, 200)
            finally:
                run("stop")

    def test_the_older_version_key_and_a_bad_number_in_a_config_file(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            make_ipa(d / "Demo.ipa", png(2, 2, [(9, 9, 9, 255)] * 4))
            port = free_port()
            (d / "tailflight.json").write_text(json.dumps({"version": "8.8", "local_port": port}))
            try:
                self.assertEqual(cli_main("publish", "--no-serve", "--ipa", "Demo.ipa", "--minutes", "1", cwd=str(d)).returncode, 0)
                self.assertEqual(json.loads((d / "build/ota/latest.json").read_text())["version"], "8.8")
            finally:
                cli_main("stop", cwd=str(d))
            (d / "tailflight.json").write_text(json.dumps({"minutes": "ten"}))
            done = cli_main("publish", "--no-serve", cwd=str(d))
            self.assertEqual(done.returncode, 64)
            self.assertIn("--minutes must be a number", done.stderr)

    def test_re_serving_refuses_options_that_describe_a_build_it_is_not_sending(self):
        with tempfile.TemporaryDirectory() as d:
            done = self.run_cli("publish", "--no-serve", "--out", str(Path(d) / "ota"), "--build", "7", "--bundle-id", "x")
            self.assertEqual(done.returncode, 64)
            self.assertIn("--build, --bundle-id", done.stderr)
            self.assertIn("give --app or --ipa", done.stderr)

    def test_status_says_whether_it_is_serving_and_for_how_long(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            make_ipa(d / "Demo.ipa", png(2, 2, [(9, 9, 9, 255)] * 4))
            port = free_port()
            common = ["--out", str(d / "ota"), "--local-port", str(port)]
            self.assertIn("Not serving", self.run_cli("status", *common).stdout)  # needs neither Tailscale nor a build
            try:
                self.assertEqual(self.run_cli("publish", "--no-serve", *common, "--ipa", str(d / "Demo.ipa"), "--minutes", "5").returncode, 0)
                done = self.run_cli("status", *common)
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertIn("Serving until", done.stdout)
                self.assertIn("minutes left", done.stdout)
                self.assertIn("Open http://127.0.0.1:%d" % port, done.stdout)
                self.assertIn("Latest build: Demo 1.2 (build 2612190013)", done.stdout)
            finally:
                self.run_cli("stop", *common)
            self.assertIn("Not serving", self.run_cli("status", *common).stdout)
            self.assertIn("Latest build", self.run_cli("status", *common).stdout, "the files stay after stop")

    def test_two_apps_with_out_folders_in_one_parent_keep_their_own_servers(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            make_ipa(d / "Demo.ipa", png(2, 2, [(9, 9, 9, 255)] * 4))
            a, b = free_port(), free_port()
            send = lambda name, port: self.run_cli("publish", "--no-serve", "--ipa", str(d / "Demo.ipa"), "--minutes", "1",
                                                   "--out", str(d / name), "--local-port", str(port))
            try:
                self.assertEqual(send("ota-a", a).returncode, 0)
                self.assertEqual(send("ota-b", b).returncode, 0)
                self.assertTrue(reachable(a) and reachable(b), "sending B must not stop A")
            finally:
                self.run_cli("stop", "--out", str(d / "ota-a"), "--local-port", str(a))
                self.run_cli("stop", "--out", str(d / "ota-b"), "--local-port", str(b))

    def test_refuses_443_and_nothing_to_serve(self):
        self.assertEqual(self.run_cli("publish", "--no-serve", "--port", "443").returncode, 64)
        with tempfile.TemporaryDirectory() as d:
            done = self.run_cli("publish", "--no-serve", "--out", str(Path(d) / "ota"))
            self.assertEqual(done.returncode, 64)
            self.assertIn("Nothing to serve", done.stderr)


class AppFolderTests(unittest.TestCase):
    """The main way to use it: a .app folder from Xcode, which the tool zips into an IPA."""

    def publish(self, d, app, *extra):
        port = free_port()
        done = cli_main("publish", "--no-serve", "--app", str(app), "--out", str(d / "ota"), "--local-port", str(port), "--minutes", "1", *extra)
        self.addCleanup(cli_main, "stop", "--out", str(d / "ota"), "--local-port", str(port))
        return done

    def test_an_app_folder_becomes_an_ipa(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            done = self.publish(d, make_app(d))
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertEqual(done.stderr, "")
            latest = json.loads((d / "ota/latest.json").read_text())
            self.assertEqual((latest["title"], latest["build"], latest["ipa"]), ("Demo", "2612190013", "Demo-2612190013.ipa"))
            self.assertTrue((d / "ota/icon.png").exists())
            with zipfile.ZipFile(d / "ota" / latest["ipa"]) as z:
                names = z.namelist()
                self.assertIn("Payload/Demo.app/Info.plist", names)
                self.assertIn("Payload/Demo.app/embedded.mobileprovision", names)
                link = z.getinfo("Payload/Demo.app/Frameworks/Lib.framework/Versions/Current")
                self.assertTrue(stat.S_ISLNK(link.external_attr >> 16), "a symlink in the app must stay a symlink in the IPA")
                self.assertEqual(z.read(link), b"A")
                self.assertTrue(z.getinfo("Payload/Demo.app/Demo").external_attr >> 16 & stat.S_IXUSR, "the executable keeps its mode")
            self.assertEqual(bundle.read_bundle(d / "ota" / latest["ipa"]).bundle_id, "com.example.demo")

    def test_builds_that_a_device_cannot_install_are_refused_and_nothing_is_staged(self):
        for platform, words in (("iPhoneSimulator", "Simulator"), ("MacOSX", "Mac app"), ("AppleTVOS", "AppleTVOS")):
            with self.subTest(platform), tempfile.TemporaryDirectory() as d:
                d = Path(d)
                done = self.publish(d, make_app(d, dict(INFO, CFBundleSupportedPlatforms=[platform])))
                self.assertEqual(done.returncode, 1)
                self.assertIn(words, done.stderr)
                self.assertFalse((d / "ota").exists())

    def test_a_mac_app_folder_is_refused_as_one(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            (d / "Mac.app/Contents").mkdir(parents=True)
            (d / "Mac.app/Contents/Info.plist").write_bytes(plistlib.dumps(dict(INFO, CFBundleSupportedPlatforms=["MacOSX"])))
            done = self.publish(d, d / "Mac.app")
            self.assertEqual(done.returncode, 64)
            self.assertIn("is a Mac app", done.stderr)

    def test_a_build_without_a_profile_is_served_with_a_warning(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            done = self.publish(d, make_app(d, profile=False))
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertIn("embedded.mobileprovision", done.stderr)

    def test_the_old_build_is_put_back_if_the_new_one_cannot_be_moved_in(self):
        from tailflight import cli
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            out = d / "ota"
            out.mkdir()
            (out / "latest.json").write_text("old")
            real_rename = Path.rename

            def rename(self, target):
                if self.name.startswith("ota-staging"):
                    raise OSError("disk says no")
                return real_rename(self, target)

            app = make_app(d)
            args = cli.build_parser().parse_args(["publish", "--no-serve", "--app", str(app), "--out", str(out)])
            with mock.patch.object(Path, "rename", rename), self.assertRaises(OSError) as caught:
                cli.stage(cli.Options(args), cli.Paths(cli.Options(args)), app, None)
            self.assertIn("disk says no", str(caught.exception))
            self.assertEqual((out / "latest.json").read_text(), "old")


class SafetyTests(unittest.TestCase):
    def test_a_folder_holding_something_else_is_never_replaced(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            make_ipa(d / "Demo.ipa", png(2, 2, [(9, 9, 9, 255)] * 4))
            for folder in ("build", "ota.old", "ota-staging"):
                (d / folder).mkdir()
                (d / folder / "keep").write_text("mine")
            done = cli_main("publish", "--no-serve", "--ipa", str(d / "Demo.ipa"), "--out", str(d / "build"))
            self.assertEqual(done.returncode, 64, done.stderr)
            port = free_port()
            common = ["--out", str(d / "ota"), "--local-port", str(port)]
            try:
                for _ in range(2):
                    done = cli_main("publish", "--no-serve", "--ipa", str(d / "Demo.ipa"), "--minutes", "1", *common)
                    self.assertEqual(done.returncode, 0, done.stderr)
            finally:
                cli_main("stop", *common)
            for folder in ("build", "ota.old", "ota-staging"):
                self.assertEqual((d / folder / "keep").read_text(), "mine")

    def test_a_busy_local_port_is_never_put_on_the_tailnet(self):
        with tempfile.TemporaryDirectory() as d, socket.socket() as other:
            d = Path(d)
            other.bind(("127.0.0.1", 0))
            other.listen()
            fake = FakeTailscale(d)
            make_ipa(d / "Demo.ipa", png(2, 2, [(9, 9, 9, 255)] * 4))
            done = cli_main("publish", "--ipa", str(d / "Demo.ipa"), "--out", str(d / "ota"),
                            "--local-port", str(other.getsockname()[1]), env=fake.env)
            self.assertEqual(done.returncode, 1, done.stdout)
            self.assertIn("something else may be using port", done.stderr)
            self.assertFalse([c for c in fake.calls() if "--bg" in c])

    def test_an_ipa_flag_wins_over_an_app_in_the_config_file(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            make_ipa(d / "Demo.ipa", png(2, 2, [(9, 9, 9, 255)] * 4))
            port = free_port()
            (d / "tailflight.json").write_text(json.dumps({"app": "Missing.app", "local_port": port}))
            try:
                done = cli_main("publish", "--no-serve", "--ipa", "Demo.ipa", "--minutes", "1", cwd=str(d))
                self.assertEqual(done.returncode, 0, done.stderr)
            finally:
                cli_main("stop", cwd=str(d))

    def test_bad_steps_and_a_damaged_app_are_explained(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            (d / "tailflight.json").write_text(json.dumps({"steps": "Tap Install."}))
            done = cli_main("publish", "--no-serve", cwd=str(d))
            self.assertEqual(done.returncode, 64)
            self.assertIn("steps must be a list", done.stderr)
            app = make_app(d)
            (app / "Info.plist").write_text("<?xml version='1.0'?><plist><dict>")
            done = cli_main("publish", "--no-serve", "--app", str(app), "--out", str(d / "ota"))
            self.assertEqual(done.returncode, 1, done.stderr)
            self.assertIn("Info.plist cannot be read", done.stderr)


class FakeTailscale:
    """A stand-in `tailscale` on PATH that logs what it is asked, so the tests never touch a real tailnet."""

    def __init__(self, folder, serve_script="exit 0"):
        self.folder = Path(folder)
        self.log = self.folder / "calls.log"
        self.path = self.folder / "tailscale"
        self.path.write_text("#!/bin/sh\necho \"$@\" >> %s\n"
                             "case \"$1\" in\n"
                             "  status) echo '{\"CertDomains\": [\"my-mac.my-tailnet.ts.net\"]}';;\n"
                             "  serve) %s;;\n"
                             "esac\n" % (self.log, serve_script))
        self.path.chmod(0o755)
        self.env = {"PATH": "%s:%s" % (self.folder, os.environ["PATH"])}

    def calls(self):
        return self.log.read_text().splitlines() if self.log.exists() else []


class TailscaleTests(unittest.TestCase):
    def test_serves_on_the_tailnet_only_then_clears_the_port(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            fake = FakeTailscale(d)
            make_ipa(d / "Demo.ipa", png(2, 2, [(9, 9, 9, 255)] * 4))
            port, local = free_port(), free_port()
            common = ["--out", str(d / "ota"), "--port", str(port), "--local-port", str(local)]
            try:
                done = cli_main("publish", *common, "--ipa", str(d / "Demo.ipa"), "--minutes", "1", env=fake.env)
                self.assertEqual(done.returncode, 0, done.stderr)
                url = "https://my-mac.my-tailnet.ts.net:%d" % port
                self.assertIn("Open %s on the iPhone or iPad" % url, done.stdout)
                self.assertIn(url + "/Demo-2612190013.ipa", (d / "ota/manifest.plist").read_text())
                self.assertIn("serve --bg --https=%d http://127.0.0.1:%d" % (port, local), fake.calls())
                self.assertFalse([c for c in fake.calls() if "funnel" in c], "never the public internet")
            finally:
                done = cli_main("stop", *common, env=fake.env)
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertIn("serve --https=%d off" % port, fake.calls())
            self.assertFalse(reachable(local))

    def test_it_stops_serving_and_clears_the_port_when_the_time_is_up(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            fake = FakeTailscale(d)
            make_ipa(d / "Demo.ipa", png(2, 2, [(9, 9, 9, 255)] * 4))
            port, local = free_port(), free_port()
            common = ["--out", str(d / "ota"), "--port", str(port), "--local-port", str(local)]
            try:
                done = cli_main("publish", *common, "--ipa", str(d / "Demo.ipa"), "--minutes", "0.02", env=fake.env)
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertTrue(wait_until(lambda: not reachable(local)), "the server should stop by itself")
                self.assertTrue(wait_until(lambda: "serve --https=%d off" % port in fake.calls()))
            finally:
                cli_main("stop", *common, env=fake.env)

    def test_a_tailscale_that_stalls_is_given_up_on_with_what_to_do(self):
        with tempfile.TemporaryDirectory() as d:
            fake = FakeTailscale(d, serve_script="echo 'Serve is not enabled on your tailnet.'; exec sleep 10")
            with mock.patch.object(tailscale, "TIMEOUT", 0.5), self.assertRaises(tailscale.TailscaleError) as caught:
                tailscale.serve(str(fake.path), 1, 2)
            self.assertIn("did not finish", str(caught.exception))
            self.assertIn("tailscale serve --bg", str(caught.exception))
            with mock.patch.object(tailscale, "TIMEOUT", 0.5):
                self.assertFalse(tailscale.unserve(str(fake.path), 1), "unserve reports that it could not, and does not raise")

    def test_stop_only_ends_its_own_server(self):
        """Something else on the port, even one run from a folder named tailflight, must be left alone."""
        port = free_port()
        with tempfile.TemporaryDirectory() as d:
            folder = Path(d) / "tailflight"
            folder.mkdir()
            other = subprocess.Popen([sys.executable, "-m", "http.server", str(port), "--bind", "127.0.0.1", "--directory", str(folder)],
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            self.addCleanup(other.wait)
            self.addCleanup(other.terminate)
            self.assertTrue(wait_until(lambda: reachable(port)))
            server.stop(port, Path(d) / "pid")
            time.sleep(0.5)
            self.assertTrue(reachable(port), "a server that is not ours must be left alone")

    def test_stop_never_kills_a_process_that_only_has_a_recorded_pid(self):
        """After a crash or reboot the state file names a number that now belongs to some other program."""
        with tempfile.TemporaryDirectory() as d:
            state = Path(d) / "state.json"
            other = subprocess.Popen(["sleep", "30"])
            self.addCleanup(other.wait)
            self.addCleanup(other.kill)
            state.write_text(json.dumps({"pid": other.pid, "port": free_port(), "url": "x", "expires": 0}))
            server.stop(free_port(), state)
            time.sleep(0.3)
            self.assertIsNone(other.poll(), "a process that is not our server must be left alone")
            self.assertFalse(state.exists())
            self.assertIsNone(server.running(state))


if __name__ == "__main__":
    unittest.main()
