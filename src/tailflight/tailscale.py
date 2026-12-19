"""The little of Tailscale this needs: this computer's name on the tailnet, and `tailscale serve` for a port."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from typing import Optional

APP_STORE_BUILD = "/Applications/Tailscale.app/Contents/MacOS/Tailscale"
TIMEOUT = 30  # seconds. `tailscale serve` waits for you when your tailnet has not enabled Serve yet; this never waits with it.


class TailscaleError(Exception):
    pass


def find() -> str:
    """The App Store build of Tailscale keeps its command inside the app."""
    path = shutil.which("tailscale") or (APP_STORE_BUILD if os.access(APP_STORE_BUILD, os.X_OK) else None)
    if not path:
        raise TailscaleError("Tailscale is required but not found. Install it from https://tailscale.com/download and sign in.")
    return path


def _run(argv, what: str) -> "subprocess.CompletedProcess[str]":
    """Runs a tailscale command, never for longer than TIMEOUT, and says what to do if it stalls."""
    try:
        return subprocess.run(argv, capture_output=True, text=True, timeout=TIMEOUT)
    except subprocess.TimeoutExpired as e:
        out = "\n".join(_text(x) for x in (e.stdout, e.stderr) if x).strip()
        raise TailscaleError("%s did not finish in %d seconds.%s If Tailscale is asking for something (for example to enable "
                             "Serve for your tailnet), run `%s` in a terminal and follow what it says."
                             % (what, TIMEOUT, (" It said: %s." % out) if out else "", " ".join(argv[:3])))
    except OSError as e:
        raise TailscaleError("Could not run %s: %s" % (argv[0], e))


def _text(value) -> str:
    return value.decode(errors="replace") if isinstance(value, bytes) else str(value)


def host(tailscale: str) -> str:
    """This computer's name on the tailnet, e.g. my-mac.my-tailnet.ts.net."""
    try:
        domains = json.loads(_run([tailscale, "status", "--json"], "tailscale status").stdout).get("CertDomains") or []
    except (TailscaleError, ValueError):
        domains = []
    if not domains:
        raise TailscaleError("Tailscale is not connected, or HTTPS certificates are off for your tailnet "
                             "(admin console -> DNS -> HTTPS Certificates).")
    return domains[0]


def serve(tailscale: str, https_port: int, local_port: int) -> None:
    """HTTPS on the tailnet name (a real certificate, which Safari needs for an install link) in front of the local server.
    Tailnet only: `serve`, never `funnel`. Running it again with the same port replaces the earlier setting."""
    done = _run([tailscale, "serve", "--bg", "--https=%d" % https_port, "http://127.0.0.1:%d" % local_port], "tailscale serve")
    if done.returncode != 0:
        raise TailscaleError("tailscale serve failed: %s" % (done.stderr.strip() or done.stdout.strip()))


def unserve(tailscale: Optional[str], https_port: int) -> bool:
    """Turns the port off. False if that could not be done (it is also what runs when the time is up, so it never raises)."""
    if not tailscale:
        return True
    try:
        return _run([tailscale, "serve", "--https=%d" % https_port, "off"], "tailscale serve off").returncode == 0
    except TailscaleError:
        return False


def status(tailscale: str) -> str:
    done = _run([tailscale, "serve", "status"], "tailscale serve status")
    return (done.stdout or done.stderr).strip()
