"""tailflight: publish | stop | status."""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import __version__, bundle, page, server, tailscale

CONFIG_NAME = "tailflight.json"
DEFAULTS = {"out": "build/ota", "port": 38443, "local_port": 38444, "minutes": 10}


class UsageError(Exception):
    pass


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.run(args)
    except (UsageError, bundle.BundleError, tailscale.TailscaleError, RuntimeError, subprocess.CalledProcessError) as e:
        print("tailflight: %s" % e, file=sys.stderr)
        return 64 if isinstance(e, UsageError) else 1


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="tailflight", description="Send an iOS build to your iPhone over your Tailscale network.")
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
    src.add_argument("--app", help="a built .app for iOS to zip into an IPA")
    src.add_argument("--ipa", help="an IPA to serve")
    pub.add_argument("--title", help="the app's name on the page (default: from the app)")
    pub.add_argument("--icon", help="the app's icon, an SVG or a PNG (default: the largest icon in the app)")
    pub.add_argument("--app-version", dest="version", metavar="VERSION", help="the version to show (default: from the app)")
    pub.add_argument("--build", help="the build number (default: from the app)")
    pub.add_argument("--built-at", help="when it was built, UTC like 2026-12-19T18:13:00Z (default: now)")
    pub.add_argument("--bundle-id", help="default: from the app")
    pub.add_argument("--step", action="append", dest="steps", help="a line of the page's instructions; repeat for each (replaces the defaults)")
    pub.add_argument("--minutes", type=float, help="serve for this long, 0 for until stopped (default %d; each send starts it again)" % DEFAULTS["minutes"])
    pub.add_argument("--on-ready", help="a shell command to run once it is up (a push to the phone, say), with TAILFLIGHT_URL, "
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
        elif args.config:
            raise UsageError("No config file at %s." % config)

    def get(self, name: str, default: Any = None) -> Any:
        value = getattr(self.args, name, None)
        if value is None:
            value = self.data.get(name)
        return default if value is None else value

    def path(self, name: str, default: Optional[str] = None) -> Optional[Path]:
        flag = getattr(self.args, name, None)
        if flag is not None:
            return Path(flag).expanduser().resolve()
        value = self.data.get(name, default)
        return (self.base / Path(value).expanduser()).resolve() if value else None


class Paths:
    def __init__(self, o: Options):
        self.out = o.path("out", DEFAULTS["out"])
        self.port = int(o.get("port", DEFAULTS["port"]))
        self.local_port = int(o.get("local_port", DEFAULTS["local_port"]))
        if self.port == 443:
            # 443 is the tailnet name's default HTTPS port, which anything else already served with `tailscale serve` may be using.
            # This never takes it over (not to serve, and not to turn off on stop).
            raise UsageError("The port cannot be 443: that port is left alone so it never conflicts with anything else on your "
                             "tailnet. Use another (default %d)." % DEFAULTS["port"])
        for n in (self.port, self.local_port):
            if not 0 < n < 65536:
                raise UsageError("Ports are numbers from 1 to 65535.")
        self.pid_file = self.out.parent / "ota-server.pid"
        self.log_file = self.out.parent / "ota-server.log"


# --- Commands -----------------------------------------------------------------------------------------------------------


def publish(args: argparse.Namespace) -> int:
    o = Options(args)
    paths = Paths(o)
    minutes = float(o.get("minutes", DEFAULTS["minutes"]))
    if minutes < 0:
        raise UsageError("--minutes must be a number of minutes (0 keeps it up until you stop it).")

    ts, url = None, None
    if args.no_serve:
        url = (args.url or "http://127.0.0.1:%d" % paths.local_port).rstrip("/")
    else:
        ts = tailscale.find()
        url = "https://%s:%d" % (tailscale.host(ts), paths.port)

    app, ipa = o.path("app"), o.path("ipa")
    if app or ipa:
        stage(o, paths, app, ipa)
    elif args.icon:
        replace_icon(paths.out, o.path("icon"))
    meta = read_latest(paths.out)
    write_site(paths.out, url, meta, o.get("steps"), o.get("title"))

    # Started afresh on every send (a briefly unavailable page is fine), so it is always this version of the tool, with a fresh clock.
    server.stop(paths.local_port, paths.pid_file)
    server.start(paths.out, paths.local_port, minutes * 60, ts, paths.port, paths.pid_file, paths.log_file)
    if ts:
        tailscale.serve(ts, paths.port, paths.local_port)

    duration = " for %g minutes" % minutes if minutes > 0 else ""
    print("Serving the build on your tailnet%s." % duration if ts else "Serving the build on %s%s." % (url, duration))
    print()
    print("  Open %s on the iPhone%s and tap Install." % (url, " (Tailscale on)" if ts else ""))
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
    tailscale.unserve(ts, paths.port)
    server.stop(paths.local_port, paths.pid_file)
    print("Stopped serving on port %d." % paths.port)
    return 0


def status(args: argparse.Namespace) -> int:
    paths = Paths(Options(args))
    ts = tailscale.find()
    print(tailscale.status(ts))
    latest = paths.out / "latest.json"
    if latest.exists():
        print("\nLatest build:\n%s\n\nOpen https://%s:%d on the iPhone." % (latest.read_text().strip(), tailscale.host(ts), paths.port))
    return 0


# --- Staging and the site -----------------------------------------------------------------------------------------------


def safe(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "-", text).strip("-")


def stage(o: Options, paths: Paths, app: Optional[Path], ipa: Optional[Path]) -> None:
    """Puts the build in `out` in one step (the old one goes in the same move), so a phone that is installing never sees half of two."""
    source = app or ipa
    if not source or not source.exists():
        raise UsageError("%s does not exist." % source)
    if app and not (app.is_dir() and (app / "Info.plist").exists()):
        raise UsageError("%s is not a built .app (no Info.plist in it)." % app)
    info = bundle.read_bundle(source)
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
    staging = paths.out.parent / (paths.out.name + "-staging")
    shutil.rmtree(staging, ignore_errors=True)
    staging.mkdir(parents=True)
    try:
        if app:
            bundle.make_ipa(app, staging / ipa_name)
        else:
            shutil.copy2(ipa, staging / ipa_name)
        icon, touch = stage_icon(staging, o.path("icon"), info.icon)
        meta = {"version": o.get("version") or info.short_version, "build": build, "short_version": info.short_version,
                "bundle_id": bundle_id, "built_at": built_at, "title": title, "ipa": ipa_name, "icon": icon, "touch_icon": touch}
        (staging / "latest.json").write_text(json.dumps(meta) + "\n")
        old = paths.out.parent / (paths.out.name + ".old")
        shutil.rmtree(old, ignore_errors=True)
        if paths.out.exists():
            paths.out.rename(old)
        staging.rename(paths.out)
        shutil.rmtree(old, ignore_errors=True)
    finally:
        shutil.rmtree(staging, ignore_errors=True)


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
