"""The little of Tailscale this needs: this computer's name on the tailnet, and `tailscale serve` for a port."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from typing import Optional

APP_STORE_BUILD = "/Applications/Tailscale.app/Contents/MacOS/Tailscale"


class TailscaleError(Exception):
    pass


def find() -> str:
    """The App Store build of Tailscale keeps its command inside the app."""
    path = shutil.which("tailscale") or (APP_STORE_BUILD if os.access(APP_STORE_BUILD, os.X_OK) else None)
    if not path:
        raise TailscaleError("Tailscale is required but not found. Install it from https://tailscale.com/download and sign in.")
    return path


def host(tailscale: str) -> str:
    """This computer's name on the tailnet, e.g. my-mac.my-tailnet.ts.net."""
    try:
        done = subprocess.run([tailscale, "status", "--json"], capture_output=True, text=True, timeout=20)
        domains = json.loads(done.stdout).get("CertDomains") or []
    except (OSError, subprocess.SubprocessError, ValueError):
        domains = []
    if not domains:
        raise TailscaleError("Tailscale is not connected, or HTTPS certificates are off for your tailnet "
                             "(admin console -> DNS -> HTTPS Certificates).")
    return domains[0]


def serve(tailscale: str, https_port: int, local_port: int) -> None:
    """HTTPS on the tailnet name (a real certificate, which Safari needs for an install link) in front of the local server.
    Tailnet only: `serve`, never `funnel`. Running it again with the same port replaces the earlier setting."""
    done = subprocess.run([tailscale, "serve", "--bg", "--https=%d" % https_port, "http://127.0.0.1:%d" % local_port],
                          capture_output=True, text=True)
    if done.returncode != 0:
        raise TailscaleError("tailscale serve failed: %s" % (done.stderr.strip() or done.stdout.strip()))


def unserve(tailscale: Optional[str], https_port: int) -> None:
    if tailscale:
        subprocess.run([tailscale, "serve", "--https=%d" % https_port, "off"], capture_output=True)


def status(tailscale: str) -> str:
    done = subprocess.run([tailscale, "serve", "status"], capture_output=True, text=True)
    return (done.stdout or done.stderr).strip()
