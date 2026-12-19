"""The install page the iPhone or iPad shows, and the manifest iOS reads when you tap Install."""
from __future__ import annotations

import plistlib
from datetime import datetime, timezone
from html import escape
from typing import List, Optional

DEFAULT_STEPS = [
    "Keep Tailscale on. The build can only be reached from your tailnet.",
    "Open this page in Safari. An app can only be installed from a link opened there.",
    "Tap <b>Install</b>, then <b>Install</b> again on the prompt that appears.",
    "Watch the app's icon on your Home Screen: it shows the progress, and the app closes when the install is done.",
    "Open the app. The first launch of the new build says what it updated to.",
]

HELP = [
    ("Install does nothing, or cannot connect",
     "Tailscale is off on this device, or the computer that sent the build is asleep, offline or has stopped serving it "
     "(it does after a few minutes, unless it was sent to stay up). Turn Tailscale on, or send the build again."),
    ("It says the app cannot be installed",
     "A development build installs only on devices registered with its developer account. Install it once from Xcode "
     "to register this device."),
    ("The app will not open",
     "If iOS says the developer is untrusted, go to Settings, General, VPN &amp; Device Management and trust it. "
     "A development build also stops opening when its profile runs out (a year), so send a new build then."),
    ("Make this page one tap away",
     "In Safari, tap Share, then Add to Home Screen. The page always shows the latest build that was sent."),
]


def parse_time(built_at: str) -> datetime:
    return datetime.strptime(built_at, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


def install_link(url: str) -> str:
    return "itms-services://?action=download-manifest&url=%s/manifest.plist" % url


def render_manifest(url: str, ipa: str, bundle_id: str, bundle_version: str, title: str) -> bytes:
    return plistlib.dumps({"items": [{
        "assets": [{"kind": "software-package", "url": "%s/%s" % (url, ipa)}],
        "metadata": {"bundle-identifier": bundle_id, "bundle-version": bundle_version, "kind": "software", "title": title},
    }]})


def render_page(url: str, title: str, version: str, build: str, built_at: str, icon: Optional[str] = None,
                touch_icon: Optional[str] = None, steps: Optional[List[str]] = None) -> str:
    """`icon` and `touch_icon` are file names beside the page. `steps` are plain text (the defaults are not)."""
    steps_html = "\n".join("<li>%s</li>" % (escape(s) if steps else s) for s in (steps or DEFAULT_STEPS))
    help_html = "\n".join("<details><summary>%s</summary><p>%s</p></details>" % (q, a) for q, a in HELP)
    built = parse_time(built_at)
    fallback = "%s %d, %d, %d:%02d %s UTC" % (built.strftime("%b"), built.day, built.year,
                                              built.hour % 12 or 12, built.minute, "AM" if built.hour < 12 else "PM")
    version_line = ""
    if version and version != build:
        version_line = '<span>Version %s</span><span class="dot" aria-hidden="true">·</span>' % escape(version)
    icon_html = '<img class="icon" src="%s" width="112" height="112" alt="">' % escape(icon) if icon else ""
    head_icon = '<link rel="apple-touch-icon" href="%s">' % escape(touch_icon) if touch_icon else ""
    return PAGE.format(title=escape(title), home_title=escape("Install " + title), build=escape(build), icon=icon_html,
                       head_icon=head_icon, version_line=version_line, built_iso=escape(built_at), built_fallback=fallback,
                       install=escape(install_link(url)), steps=steps_html, help=help_html)


PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="color-scheme" content="light dark">
<meta name="apple-mobile-web-app-title" content="{home_title}">
<title>{title} build {build}</title>
{head_icon}
<style>
  :root {{
    color-scheme: light dark;
    --bg: #f2f2f7; --card: #fff; --text: #000; --muted: #6c6c70; --line: rgba(60, 60, 67, .16); --accent: #007aff;
  }}
  @media (prefers-color-scheme: dark) {{
    :root {{ --bg: #000; --card: #1c1c1e; --text: #fff; --muted: #98989f; --line: rgba(84, 84, 88, .55); --accent: #0a84ff; }}
  }}
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0; background: var(--bg); color: var(--text);
    font: 16px/1.45 -apple-system, BlinkMacSystemFont, system-ui, sans-serif; -webkit-text-size-adjust: 100%;
    padding: max(48px, env(safe-area-inset-top)) max(20px, env(safe-area-inset-right)) max(40px, env(safe-area-inset-bottom)) max(20px, env(safe-area-inset-left));
  }}
  main {{ max-width: 420px; margin: 0 auto; }}
  header {{ text-align: center; }}
  .icon {{
    display: block; margin: 0 auto 20px; width: 112px; height: 112px; border-radius: 25px; background: var(--card);
    box-shadow: 0 0 0 .5px var(--line), 0 10px 28px rgba(0, 0, 0, .18);
  }}
  h1 {{ margin: 0 0 6px; font-size: 30px; line-height: 1.15; letter-spacing: -.01em; }}
  .meta {{ margin: 0; color: var(--muted); font-size: 15px; font-variant-numeric: tabular-nums; }}
  .meta + .meta {{ margin-top: 2px; font-size: 14px; }}
  .dot {{ margin: 0 .4em; }}
  .install {{
    display: block; margin: 28px auto 36px; max-width: 280px; padding: 14px 24px; border-radius: 14px; text-align: center;
    background: var(--accent); color: #fff; font-size: 17px; font-weight: 600; text-decoration: none;
  }}
  .install:active {{ opacity: .75; }}
  h2 {{ margin: 0 0 8px 16px; color: var(--muted); font-size: 13px; font-weight: 400; letter-spacing: .02em; text-transform: uppercase; }}
  .card {{ background: var(--card); border-radius: 14px; margin: 0 0 28px; overflow: hidden; }}
  ol {{ list-style: none; counter-reset: step; margin: 0; padding: 4px 16px; }}
  ol li {{ counter-increment: step; position: relative; padding: 12px 0 12px 36px; font-size: 15px; }}
  ol li + li {{ border-top: .5px solid var(--line); }}
  ol li::before {{
    content: counter(step); position: absolute; left: 0; top: 12px; width: 24px; height: 24px; border-radius: 50%;
    background: var(--accent); color: #fff; font-size: 13px; font-weight: 600; line-height: 24px; text-align: center;
  }}
  details {{ padding: 0 16px; }}
  details + details {{ border-top: .5px solid var(--line); }}
  summary {{ padding: 12px 0; font-size: 15px; cursor: pointer; }}
  details p {{ margin: 0 0 12px; color: var(--muted); font-size: 14px; }}
</style>
</head>
<body>
<main>
<header>
{icon}
<h1>{title}</h1>
<p class="meta">{version_line}<span>Build {build}</span></p>
<p class="meta">Built <time datetime="{built_iso}" id="built">{built_fallback}</time></p>
</header>
<a class="install" href="{install}">Install</a>
<h2>How to install</h2>
<div class="card"><ol>
{steps}
</ol></div>
<h2>If something goes wrong</h2>
<div class="card">
{help}
</div>
</main>
<script>
  // Shown in this device's own time zone, with how long ago it was built.
  (function () {{
    var el = document.getElementById("built"), then = new Date(el.getAttribute("datetime"));
    if (isNaN(then)) return;
    var text = then.toLocaleString(undefined, {{ dateStyle: "medium", timeStyle: "short" }});
    var minutes = Math.round((Date.now() - then) / 60000);
    if (minutes >= 0 && typeof Intl.RelativeTimeFormat === "function") {{
      var rtf = new Intl.RelativeTimeFormat(undefined, {{ numeric: "auto" }});
      var ago = minutes < 60 ? rtf.format(-minutes, "minute") : minutes < 2880 ? rtf.format(-Math.round(minutes / 60), "hour") : rtf.format(-Math.round(minutes / 1440), "day");
      text += " (" + ago + ")";
    }}
    el.textContent = text;
  }})();
</script>
</body>
</html>
"""
