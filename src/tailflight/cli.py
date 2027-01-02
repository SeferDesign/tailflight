"""tailflight: publish | stop | status."""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import __version__, bundle, page, server, tailscale

CONFIG_NAME = "tailflight.json"
DEFAULTS = {"out": "build/ota", "port": 38443, "local_port": 38444, "minutes": 10}
# The keys a config file may have: each option's flag with underscores (`--local-port` is `local_port`). `version` is the older
# name of `app_version`, still read.
CONFIG_KEYS = ("app", "ipa", "title", "icon", "app_version", "build", "built_at", "bundle_id", "steps", "minutes", "on_ready", "out",
               "port", "local_port")
LEGACY_KEYS = {"app_version": "version"}


class UsageError(Exception):
    pass


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.run(args)
    except (UsageError, bundle.BundleError, tailscale.TailscaleError, RuntimeError, OSError, zipfile.BadZipFile,
            subprocess.SubprocessError) as e:
        print("tailflight: %s" % e, file=sys.stderr)
        return 64 if isinstance(e, UsageError) else 1


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="tailflight", description="Send an iOS build to your iPhone or iPad over your Tailscale network.")
    p.add_argument("--version", action="version", version="tailflight " + __version__)
    sub = p.add_subparsers(dest="command", required=True)

    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--config", help="a JSON file with any of these options (default: %s in this folder, if there is one)" % CONFIG_NAME)
    common.add_argument("--out", help="the folder the page and build are served from (default %s)" % DEFAULTS["out"])
    common.add_argument("--port", type=int, help="HTTPS port on your tailnet name (default %d; never 443)" % DEFAULTS["port"])
    common.add_argument("--local-port", type=int, help="port of the web server on 127.0.0.1 behind it (default %d)" % DEFAULTS["local_port"])

    pub = sub.add_parser("publish", parents=[common], help="stage a build and serve it on your tailnet",
                         description="Stages the build (an .app is zipped into an IPA), writes the install page and manifest, and "
                                     "serves them on your tailnet. Without --app or --ipa it serves the last build again.")
    src = pub.add_mutually_exclusive_group()
    src.add_argument("--app", help="a .app built for an iPhone or iPad, to zip into an IPA")
    src.add_argument("--ipa", help="an IPA to serve")
    pub.add_argument("--title", help="the app's name on the page (default: from the app)")
    pub.add_argument("--icon", help="the app's icon, an SVG or a PNG (default: the largest icon in the app)")
    pub.add_argument("--app-version", dest="app_version", metavar="VERSION", help="the version to show (default: from the app)")
    pub.add_argument("--build", help="the build number (default: from the app)")
    pub.add_argument("--built-at", help="when it was built, UTC like 2026-12-19T18:13:00Z (default: now)")
    pub.add_argument("--bundle-id", help="default: from the app")
    pub.add_argument("--step", action="append", dest="steps", help="a line of the page's instructions; repeat for each (replaces the defaults)")
    pub.add_argument("--minutes", type=float, help="serve for this long, 0 for until stopped (default %d; each send starts it again)" % DEFAULTS["minutes"])
    pub.add_argument("--on-ready", help="a shell command to run once it is up (a push to your device, say), with TAILFLIGHT_URL, "
                                        "_INSTALL_LINK, _TITLE, _VERSION and _BUILD set; its failure never fails the send")
    pub.add_argument("--no-serve", action="store_true", help="skip Tailscale: serve on 127.0.0.1 only (to look at the page or test)")
    pub.add_argument("--url", help="with --no-serve, the address the page and manifest name (default http://127.0.0.1:<local port>)")
    pub.set_defaults(run=publish)

    sub.add_parser("stop", parents=[common], help="stop serving (the files stay)").set_defaults(run=stop)
    sub.add_parser("status", parents=[common], help="show what is being served and the address to open").set_defaults(run=status)
    return p


# --- Options ------------------------------------------------------------------------------------------------------------


class Options:
    """A flag wins over the config file, which wins over the default. Paths in a config file are relative to it."""

    def __init__(self, args: argparse.Namespace):
        self.args = args
        config = Path(args.config) if args.config else Path(CONFIG_NAME)
        self.data = {}  # type: Dict[str, Any]
        self.base = Path.cwd()
        if config.exists():
            self.base = config.resolve().parent
            try:
                self.data = json.loads(config.read_text())
            except ValueError as e:
                raise UsageError("%s is not valid JSON: %s" % (config, e))
            if not isinstance(self.data, dict):
                raise UsageError("%s must hold a JSON object." % config)
            known = set(CONFIG_KEYS) | set(LEGACY_KEYS.values())
            for key in sorted(set(self.data) - known):
                print("tailflight: ignoring %r in %s: not an option. The keys are %s." % (key, config, ", ".join(CONFIG_KEYS)), file=sys.stderr)
        elif args.config:
            raise UsageError("No config file at %s." % config)

    def get(self, name: str, default: Any = None) -> Any:
        value = getattr(self.args, name, None)
        if value is None:
            value = self.data.get(name)
        if value is None and name in LEGACY_KEYS:
            value = self.data.get(LEGACY_KEYS[name])
        return default if value is None else value

    def number(self, name: str, flag: str):
        """A number from the flag or the config file, or a usage error (a config file can hold anything)."""
        value = self.get(name, DEFAULTS[name])
        try:
            return float(value)
        except (TypeError, ValueError):
            raise UsageError("%s must be a number, not %r." % (flag, value))

    def path(self, name: str, default: Optional[str] = None) -> Optional[Path]:
        flag = getattr(self.args, name, None)
        if flag is not None:
            return Path(flag).expanduser().resolve()
        value = self.data.get(name, default)
        return (self.base / Path(value).expanduser()).resolve() if value else None


class Paths:
    def __init__(self, o: Options):
        self.out = o.path("out", DEFAULTS["out"])
        self.port = int(o.number("port", "--port"))
        self.local_port = int(o.number("local_port", "--local-port"))
        if self.port == 443:
            # 443 is the tailnet name's default HTTPS port, which anything else already served with `tailscale serve` may be using.
            # This never takes it over (not to serve, and not to turn off on stop).
            raise UsageError("The port cannot be 443: that port is left alone so it never conflicts with anything else on your "
                             "tailnet. Use another (default %d)." % DEFAULTS["port"])
        for n in (self.port, self.local_port):
            if not 0 < n < 65536:
                raise UsageError("Ports are numbers from 1 to 65535.")
        # One of each per local port, so two apps whose `out` folders share a parent never touch each other's server.
        self.state_file = self.out.parent / ("ota-server-%d.json" % self.local_port)
        self.log_file = self.out.parent / ("ota-server-%d.log" % self.local_port)


# --- Commands -----------------------------------------------------------------------------------------------------------


def publish(args: argparse.Namespace) -> int:
    o = Options(args)
    paths = Paths(o)
    minutes = o.number("minutes", "--minutes")
    if minutes < 0:
        raise UsageError("--minutes must be a number of minutes (0 keeps it up until you stop it).")

    steps = o.get("steps")
    if steps is not None and not (isinstance(steps, list) and all(isinstance(s, str) for s in steps)):
        raise UsageError("steps must be a list of strings, not %r." % (steps,))

    # A build named by a flag replaces whichever the config file names.
    flagged = bool(args.app or args.ipa)
    app = None if flagged and not args.app else o.path("app")
    ipa = None if flagged and not args.ipa else o.path("ipa")
    if not (app or ipa):
        # Serving the last build again changes nothing about it, so these would be accepted and dropped.
        ignored = [flag for flag, name in (("--app-version", "app_version"), ("--build", "build"), ("--bundle-id", "bundle_id"),
                                           ("--built-at", "built_at")) if getattr(args, name) is not None]
        if ignored:
            raise UsageError("%s describe a build being sent, and nothing is being sent: give --app or --ipa too." % ", ".join(ignored))

    check_out(paths.out)

    ts, url = None, None
    if args.no_serve:
        url = (args.url or "http://127.0.0.1:%d" % paths.local_port).rstrip("/")
    else:
        ts = tailscale.find()
        url = "https://%s:%d" % (tailscale.host(ts), paths.port)

    if app or ipa:
        stage(o, paths, app, ipa)
    elif o.path("icon"):
        replace_icon(paths.out, o.path("icon"))
    meta = read_latest(paths.out)
    write_site(paths.out, url, meta, steps, o.get("title"))

    # Started afresh on every send (a briefly unavailable page is fine), so it is always this version of the tool, with a fresh clock.
    server.stop(paths.local_port, paths.state_file)
    try:
        server.start(paths.out, paths.local_port, minutes * 60, ts, paths.port, paths.state_file, paths.log_file, url)
    except RuntimeError:
        # An earlier send's Tailscale setting must not be left pointing at whatever has the port now.
        if ts:
            tailscale.unserve(ts, paths.port)
        raise
    if ts:
        tailscale.serve(ts, paths.port, paths.local_port)

    duration = " for %g minutes" % minutes if minutes > 0 else ""
    print("Serving the build on your tailnet%s." % duration if ts else "Serving the build on %s%s." % (url, duration))
    print()
    print("  Open %s on the iPhone or iPad%s and tap Install." % (url, " (Tailscale on)" if ts else ""))
    sys.stdout.flush()

    command = o.get("on_ready")
    if command:
        env = dict(os.environ, TAILFLIGHT_URL=url, TAILFLIGHT_INSTALL_LINK=page.install_link(url), TAILFLIGHT_TITLE=meta["title"],
                   TAILFLIGHT_VERSION=meta["version"], TAILFLIGHT_BUILD=meta["build"])
        try:
            subprocess.run(command, shell=True, env=env, timeout=90)
        except (OSError, subprocess.SubprocessError) as e:
            print("tailflight: --on-ready did not finish: %s" % e, file=sys.stderr)
    return 0


def stop(args: argparse.Namespace) -> int:
    paths = Paths(Options(args))
    ts = None
    try:
        ts = tailscale.find()
    except tailscale.TailscaleError:
        pass
    cleared = tailscale.unserve(ts, paths.port)
    server.stop(paths.local_port, paths.state_file)
    print("Stopped serving on port %d." % paths.port)
    if not cleared:
        print("tailflight: could not clear Tailscale's setting for port %d. Run `tailscale serve status` to check it." % paths.port,
              file=sys.stderr)
    return 0


def status(args: argparse.Namespace) -> int:
    paths = Paths(Options(args))
    state = server.running(paths.state_file)
    if state:
        expires = state.get("expires") or 0
        if expires:
            left = max(1, int((expires - time.time() + 59) // 60))
            print("Serving until %s (%d minute%s left)." % (time.strftime("%H:%M", time.localtime(expires)), left, "" if left == 1 else "s"))
        else:
            print("Serving until you run `tailflight stop`.")
        print("  Open %s on the iPhone or iPad." % state.get("url", "http://127.0.0.1:%d" % paths.local_port))
    else:
        print("Not serving. `tailflight publish` serves the last build again.")
    try:
        meta = read_latest(paths.out)
    except UsageError:
        return 0
    version = meta.get("version") or "?"
    print("\nLatest build: %s %s (build %s), built %s, in %s." % (meta["title"] or "App", version, meta.get("build", "?"),
                                                              meta.get("built_at", "?"), paths.out))
    return 0


# --- Staging and the site -----------------------------------------------------------------------------------------------


def safe(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "-", text).strip("-")


def check_out(out: Path) -> None:
    """`out` is replaced and served as a whole, so it has to be new, empty or tailflight's own."""
    if not out.exists():
        return
    if out.is_dir() and all(p.name == ".DS_Store" for p in out.iterdir()):
        return
    try:
        meta = json.loads((out / "latest.json").read_text())
    except (OSError, ValueError):
        meta = None
    if not (isinstance(meta, dict) and "build" in meta):
        raise UsageError("%s holds something else. Point --out at a new or empty folder." % out)


def stage(o: Options, paths: Paths, app: Optional[Path], ipa: Optional[Path]) -> None:
    """Puts the build in `out` by renaming a finished folder into place (the old one is renamed away just before), so a device that is
    installing never sees half of two. A request in the instant between the two renames gets a 404, and a failure puts the old one back."""
    source = app or ipa
    if not source or not source.exists():
        raise UsageError("%s does not exist." % source)
    if app and app.is_dir() and (app / "Contents" / "Info.plist").exists():
        # A Mac app keeps its files in Contents/; an iPhone or iPad app has them loose.
        raise UsageError("%s is a Mac app. Only iPhones and iPads install over the air from a page like this one." % app)
    if app and not (app.is_dir() and (app / "Info.plist").exists()):
        raise UsageError("%s is not a built .app (no Info.plist in it)." % app)
    info = bundle.read_bundle(source)
    for warning in bundle.check_installable(info):
        print("tailflight: warning: %s" % warning, file=sys.stderr)
    title = o.get("title") or info.title
    build = str(o.get("build") or info.build)
    bundle_id = o.get("bundle_id") or info.bundle_id
    if not (title and build and bundle_id):
        raise UsageError("Could not tell the app's name, build number and bundle id: give --title, --build and --bundle-id.")
    if not safe(build):
        raise UsageError("The build number %r is not usable in a file name." % build)
    built_at = o.get("built_at") or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        page.parse_time(built_at)
    except ValueError:
        raise UsageError("--built-at is a UTC time like 2026-12-19T18:13:00Z.")

    ipa_name = "%s-%s.ipa" % (safe(title) or "app", safe(build))
    # Fresh names, so nothing already beside `out` is ever removed.
    paths.out.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=paths.out.name + "-staging-", dir=paths.out.parent))
    staging.chmod(0o755)
    try:
        if app:
            bundle.make_ipa(app, staging / ipa_name)
        else:
            shutil.copy2(ipa, staging / ipa_name)
        icon, touch = stage_icon(staging, o.path("icon"), info.icon)
        meta = {"version": o.get("app_version") or info.short_version, "build": build, "short_version": info.short_version,
                "bundle_id": bundle_id, "built_at": built_at, "title": title, "ipa": ipa_name, "icon": icon, "touch_icon": touch}
        (staging / "latest.json").write_text(json.dumps(meta) + "\n")
        swap_in(staging, paths.out)
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def swap_in(staging: Path, out: Path) -> None:
    if not out.exists():
        staging.rename(out)
        return
    old = Path(tempfile.mkdtemp(prefix=out.name + ".old-", dir=out.parent))
    try:
        out.rename(old)  # onto the empty folder just made
        try:
            staging.rename(out)
        except OSError:
            old.rename(out)
            raise
    finally:
        # Still holding the old build only if it could not be put back: then it is kept.
        if out.exists():
            shutil.rmtree(old, ignore_errors=True)


def stage_icon(folder: Path, icon: Optional[Path], from_app: Optional[bytes]):
    """Copies the icon beside the page. Returns the page's icon and its Home Screen icon (iOS takes only a PNG there), as names."""
    if icon:
        if not icon.exists():
            raise UsageError("No icon at %s." % icon)
        if icon.suffix.lower() == ".svg":
            shutil.copyfile(icon, folder / "icon.svg")
            png = bundle.svg_to_png(icon)
            if png:
                (folder / "touch-icon.png").write_bytes(png)
            return "icon.svg", ("touch-icon.png" if png else None)
        shutil.copyfile(icon, folder / "icon.png")
        return "icon.png", "icon.png"
    if from_app:
        (folder / "icon.png").write_bytes(from_app)
        return "icon.png", "icon.png"
    return None, None


def replace_icon(out: Path, icon: Optional[Path]) -> None:
    if icon and not icon.exists():
        raise UsageError("No icon at %s." % icon)
    meta = read_latest(out)
    for name in (meta.get("icon"), meta.get("touch_icon")):
        if name:
            (out / name).unlink(missing_ok=True)
    meta["icon"], meta["touch_icon"] = stage_icon(out, icon, None)
    (out / "latest.json").write_text(json.dumps(meta) + "\n")


def read_latest(out: Path) -> Dict[str, Any]:
    """What the app reads (`latest.json`), with what an earlier version of this wrote nothing of filled in."""
    try:
        meta = json.loads((out / "latest.json").read_text())
    except (OSError, ValueError):
        raise UsageError("Nothing to serve in %s. Give --app or --ipa first." % out)
    if not meta.get("ipa"):
        ipas = sorted(out.glob("*.ipa"), key=lambda p: p.stat().st_mtime, reverse=True)
        if not ipas:
            raise UsageError("No IPA in %s. Give --app or --ipa first." % out)
        meta["ipa"] = ipas[0].name
    meta.setdefault("title", "")
    meta.setdefault("short_version", meta.get("version", ""))
    return meta


def write_site(out: Path, url: str, meta: Dict[str, Any], steps: Optional[List[str]], title_override: Optional[str]) -> None:
    """The page and manifest name this computer and port, so they are written on every run, not only after a build."""
    title = title_override or meta["title"] or "App"
    meta["title"] = title
    (out / "manifest.plist").write_bytes(page.render_manifest(url, meta["ipa"], meta["bundle_id"], meta["short_version"], title))
    (out / "index.html").write_text(page.render_page(url, title, meta["version"], meta["build"], meta["built_at"],
                                                     meta.get("icon"), meta.get("touch_icon"), steps), encoding="utf-8")
    (out / "latest.json").write_text(json.dumps(meta) + "\n")
