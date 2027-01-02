"""What an app or IPA says about itself: its name, ids, versions and icon. Also zips an .app into an IPA."""
from __future__ import annotations

import plistlib
import re
import shutil
import struct
import subprocess
import tempfile
import zlib
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


@dataclass
class Bundle:
    title: str
    bundle_id: str
    short_version: str
    build: str
    icon: Optional[bytes] = None  # a PNG, ready for a browser
    platforms: Tuple[str, ...] = ()  # CFBundleSupportedPlatforms: "iPhoneOS", "iPhoneSimulator", "MacOSX"...
    has_profile: bool = False  # whether the app carries the provisioning profile iOS checks on install


class BundleError(Exception):
    pass


def read_bundle(path: Path) -> Bundle:
    """Reads an `.ipa` or an `.app` folder."""
    if path.is_dir():
        files = {p.name: p for p in path.iterdir() if p.is_file()}
        return _bundle(lambda name: files[name].read_bytes(), list(files))
    if not zipfile.is_zipfile(path):
        raise BundleError("%s is not an IPA (a zip with a Payload folder)." % path)
    with zipfile.ZipFile(path) as z:
        match = [n for n in z.namelist() if re.fullmatch(r"Payload/[^/]+\.app/Info\.plist", n)]
        if not match:
            raise BundleError("%s has no Payload/<name>.app/Info.plist inside." % path)
        root = match[0][: -len("Info.plist")]
        names = [n[len(root):] for n in z.namelist() if n.startswith(root) and "/" not in n[len(root):] and n != root]
        return _bundle(lambda name: z.read(root + name), names)


def _bundle(read: Callable[[str], bytes], names: List[str]) -> Bundle:
    if "Info.plist" not in names:
        raise BundleError("No Info.plist in the app.")
    try:
        info = plistlib.loads(read("Info.plist"))
    except Exception as e:  # plistlib raises several kinds for a damaged file
        raise BundleError("The app's Info.plist cannot be read: %s" % e)
    if not isinstance(info, dict):
        raise BundleError("The app's Info.plist cannot be read: it is not a dictionary.")
    icon = None
    try:
        icon = app_icon_png(info, names, read)
    except Exception:  # an icon is nice to have, never a reason to stop
        icon = None
    return Bundle(
        title=str(info.get("CFBundleDisplayName") or info.get("CFBundleName") or info.get("CFBundleExecutable") or ""),
        bundle_id=str(info.get("CFBundleIdentifier") or ""),
        short_version=str(info.get("CFBundleShortVersionString") or ""),
        build=str(info.get("CFBundleVersion") or ""),
        icon=icon,
        platforms=tuple(str(p) for p in (info.get("CFBundleSupportedPlatforms") or [])),
        has_profile="embedded.mobileprovision" in names,
    )


def check_installable(info: Bundle) -> List[str]:
    """Refuses a build that can never be installed from the page, and returns warnings for one that probably cannot.

    The page installs over the air (an `itms-services` link), which only iPhones and iPads do: not a simulator, a Mac or a TV."""
    if info.platforms and "iPhoneOS" not in info.platforms:
        if "iPhoneSimulator" in info.platforms:
            raise BundleError("This is a build for the iOS Simulator, which a device cannot install. Build for a device "
                              "(the folder is usually Debug-iphoneos or Release-iphoneos, not ...-iphonesimulator).")
        if "MacOSX" in info.platforms:
            raise BundleError("This is a Mac app. Only iPhones and iPads install over the air from a page like this one.")
        raise BundleError("This build is for %s, not for an iPhone or iPad." % ", ".join(info.platforms))
    if not info.has_profile:
        return ["There is no embedded.mobileprovision in the app, so it is not signed for installing on a device (development, "
                "ad hoc or enterprise). iOS will most likely say it cannot be installed."]
    return []


def make_ipa(app: Path, dest: Path) -> None:
    """An IPA is the app in a Payload folder, zipped. `zip -y` keeps symlinks and permissions, which a Python zip would not.
    `-1` (fast deflate) takes under half the time of the default for a build about 8% bigger."""
    with tempfile.TemporaryDirectory() as work:
        payload = Path(work) / "Payload"
        payload.mkdir()
        shutil.copytree(app, payload / app.name, symlinks=True)
        dest.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(["/usr/bin/zip", "-qry1", str(dest.resolve()), "Payload"], cwd=work, check=True)


# --- The app's own icon -------------------------------------------------------------------------------------------------


def app_icon_png(info: Dict, names: List[str], read: Callable[[str], bytes]) -> Optional[bytes]:
    """The largest of the icon files Xcode puts loose in the app, as a PNG a browser can show (those are Apple's own flavor)."""
    prefixes = set()  # type: set
    for key in ("CFBundleIcons", "CFBundleIcons~ipad"):
        primary = (info.get(key) or {}).get("CFBundlePrimaryIcon") or {}
        if isinstance(primary, str):
            prefixes.add(primary)
        else:
            prefixes.update(primary.get("CFBundleIconFiles") or [])
            if primary.get("CFBundleIconName"):
                prefixes.add(primary["CFBundleIconName"])
    prefixes.update(info.get("CFBundleIconFiles") or [])
    candidates = [n for n in names if n.lower().endswith(".png") and any(n.startswith(p) for p in prefixes)]
    best, best_width = None, 0
    for name in candidates:
        data = read(name)
        width = png_size(data)[0]
        if width > best_width:
            best, best_width = data, width
    return standard_png(best) if best else None


def _chunks(data: bytes):
    if data[:8] != PNG_SIGNATURE:
        raise ValueError("not a PNG")
    pos = 8
    while pos + 8 <= len(data):
        length, kind = struct.unpack(">I4s", data[pos:pos + 8])
        yield kind, data[pos + 8:pos + 8 + length]
        pos += 12 + length


def png_size(data: bytes):
    for kind, body in _chunks(data):
        if kind == b"IHDR":
            return struct.unpack(">II", body[:8])
    raise ValueError("no IHDR")


def _chunk(kind: bytes, body: bytes) -> bytes:
    return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body) & 0xFFFFFFFF)


def standard_png(data: bytes) -> bytes:
    """Xcode's "CgBI" PNGs (premultiplied, BGRA, raw deflate) only open on Apple's own software; this makes an ordinary PNG of one."""
    chunks = list(_chunks(data))
    if not any(kind == b"CgBI" for kind, _ in chunks):
        return data
    ihdr = next(body for kind, body in chunks if kind == b"IHDR")
    width, height, depth, color = struct.unpack(">IIBB", ihdr[:10])
    if depth != 8 or color != 6 or ihdr[12] != 0:
        raise ValueError("only 8-bit RGBA, not interlaced")
    raw = zlib.decompress(b"".join(body for kind, body in chunks if kind == b"IDAT"), -15)
    stride = width * 4
    rows, prev = [], bytearray(stride)
    for y in range(height):
        kind, line = raw[y * (stride + 1)], bytearray(raw[y * (stride + 1) + 1:(y + 1) * (stride + 1)])
        for i in range(stride):
            a = line[i - 4] if i >= 4 else 0
            b = prev[i]
            c = prev[i - 4] if i >= 4 else 0
            if kind == 1:
                line[i] = (line[i] + a) & 255
            elif kind == 2:
                line[i] = (line[i] + b) & 255
            elif kind == 3:
                line[i] = (line[i] + ((a + b) >> 1)) & 255
            elif kind == 4:
                p = a + b - c
                pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                line[i] = (line[i] + (a if pa <= pb and pa <= pc else b if pb <= pc else c)) & 255
        rows.append(line)
        prev = line
    out = bytearray()
    for line in rows:
        out.append(0)
        for x in range(0, stride, 4):
            blue, green, red, alpha = line[x:x + 4]
            if 0 < alpha < 255:  # undo the premultiplication
                red, green, blue = (min(255, (v * 255 + alpha // 2) // alpha) for v in (red, green, blue))
            out += bytes((red, green, blue, alpha))
    return PNG_SIGNATURE + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", zlib.compress(bytes(out), 9)) + _chunk(b"IEND", b"")


def svg_to_png(svg: Path, size: int = 512) -> Optional[bytes]:
    """A PNG of an SVG, for the Home Screen icon (iOS takes no SVG there). Best effort: rsvg-convert, else macOS's own Quick Look."""
    try:
        if shutil.which("rsvg-convert"):
            done = subprocess.run(["rsvg-convert", "-w", str(size), "-h", str(size), str(svg)], capture_output=True, timeout=30)
            return done.stdout if done.returncode == 0 and done.stdout[:8] == PNG_SIGNATURE else None
        if shutil.which("qlmanage"):
            with tempfile.TemporaryDirectory() as work:
                subprocess.run(["qlmanage", "-t", "-s", str(size), "-o", work, str(svg)], capture_output=True, timeout=30)
                made = Path(work) / (svg.name + ".png")
                return made.read_bytes() if made.exists() else None
    except (OSError, subprocess.SubprocessError):
        pass
    return None
