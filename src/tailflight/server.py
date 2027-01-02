"""The small web server on 127.0.0.1 that `tailscale serve` puts HTTPS in front of (the Tailscale app is sandboxed, so it cannot
read your folders itself). It runs on its own, counts downloads of the IPA, and stops serving after a time."""
from __future__ import annotations

import functools
import http.server
import json
import os
import signal
import socketserver
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import List, Optional

from . import tailscale

# What this tool's server has in its command line (so `stop` never touches anyone else's): it is started with
# `from tailflight.server import main`. A bare "tailflight" would also match any program run from a folder of that name.
MARKERS = ("tailflight.server",)


def make_handler(directory: str):
    downloads = {"ipa": 0}

    class Handler(http.server.SimpleHTTPRequestHandler):
        # iOS wants the manifest served as XML, which http.server does not know for .plist.
        extensions_map = {**http.server.SimpleHTTPRequestHandler.extensions_map,
                          ".plist": "text/xml", ".ipa": "application/octet-stream", ".svg": "image/svg+xml"}

        def end_headers(self):
            # A page and its build details are never worth keeping: the next send replaces them.
            if not self.path.split("?")[0].endswith((".ipa", ".png", ".svg")):
                self.send_header("Cache-Control", "no-store")
            super().end_headers()

        def do_GET(self):
            path = self.path.split("?")[0]
            if path == "/status.json":
                # Which the app reads to tell you the install has started once you tap Install on iOS's prompt.
                body = json.dumps({"ipa_downloads": downloads["ipa"]}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if path.endswith(".ipa"):
                downloads["ipa"] += 1
            super().do_GET()

        def log_message(self, fmt, *args):
            sys.stderr.write("%s - %s\n" % (self.log_date_time_string(), fmt % args))

    return functools.partial(Handler, directory=directory)


class Server(http.server.ThreadingHTTPServer):
    def server_bind(self):
        # http.server looks up the host's name here, which can take many seconds on a Mac and is never used.
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]


def run(directory: str, port: int, expire_seconds: float = 0, tailscale_path: Optional[str] = None, https_port: int = 0,
        state_file: Optional[str] = None) -> None:
    server = Server(("127.0.0.1", port), make_handler(directory))

    def finish(*_):
        threading.Thread(target=server.shutdown, daemon=True).start()

    def expire():
        # It is on your tailnet for as long as it is served, and nobody needs a build for long.
        if https_port:
            tailscale.unserve(tailscale_path, https_port)
        finish()

    signal.signal(signal.SIGTERM, finish)
    if expire_seconds > 0:
        timer = threading.Timer(expire_seconds, expire)
        timer.daemon = True
        timer.start()
    try:
        server.serve_forever(poll_interval=0.5)
    finally:
        server.server_close()
        if state_file and read_state(Path(state_file)).get("pid") == os.getpid():
            Path(state_file).unlink(missing_ok=True)


def main(argv: List[str]) -> int:
    import argparse
    p = argparse.ArgumentParser(prog="tailflight-server")
    p.add_argument("directory")
    p.add_argument("port", type=int)
    p.add_argument("--expire-seconds", type=float, default=0)
    p.add_argument("--tailscale")
    p.add_argument("--https-port", type=int, default=0)
    p.add_argument("--state-file")
    a = p.parse_args(argv)
    run(a.directory, a.port, a.expire_seconds, a.tailscale, a.https_port, a.state_file)
    return 0


def start(directory: Path, port: int, expire_seconds: float, tailscale_path: Optional[str], https_port: int,
          state_file: Path, log_file: Path, url: str) -> None:
    """Starts a server that outlives this command, and waits until it answers. `state_file` records what `status` and `stop` need."""
    import socket
    busy = ("The local server did not start: something else may be using port %d (set --local-port to another). "
            "See %s." % (port, log_file))
    # Checked first: a connection alone cannot tell our server from another that already has the port.
    with socket.socket() as probe:
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            probe.bind(("127.0.0.1", port))
        except OSError:
            raise RuntimeError(busy)
    package_parent = str(Path(__file__).resolve().parent.parent)
    code = "import sys; sys.path.insert(0, %r); from tailflight.server import main; sys.exit(main(sys.argv[1:]))" % package_parent
    argv = [sys.executable, "-c", code, str(directory), str(port), "--expire-seconds", str(expire_seconds),
            "--state-file", str(state_file)]
    if tailscale_path and https_port:
        argv += ["--tailscale", tailscale_path, "--https-port", str(https_port)]
    log_file.parent.mkdir(parents=True, exist_ok=True)
    with open(log_file, "wb") as log:
        proc = subprocess.Popen(argv, stdout=log, stderr=log, stdin=subprocess.DEVNULL, start_new_session=True)
    state_file.write_text(json.dumps({"pid": proc.pid, "port": port, "url": url,
                                      "expires": time.time() + expire_seconds if expire_seconds > 0 else 0}) + "\n")
    for _ in range(150):
        if proc.poll() is not None:
            break
        try:
            socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
            return
        except OSError:
            time.sleep(0.1)
    state_file.unlink(missing_ok=True)
    raise RuntimeError(busy)


def read_state(state_file: Path) -> dict:
    """What `start` recorded, or {} if there is nothing usable."""
    try:
        state = json.loads(state_file.read_text())
    except (OSError, ValueError):
        return {}
    return state if isinstance(state, dict) else {}


def running(state_file: Path) -> Optional[dict]:
    """The recorded state if the server it names is still running, else None."""
    state = read_state(state_file)
    pid = state.get("pid")
    return state if isinstance(pid, int) and _is_ours(pid) else None


def _output(argv: List[str]) -> str:
    try:
        return subprocess.run(argv, capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def _is_ours(pid: int) -> bool:
    """Whether the process is one of this tool's servers. A recorded PID alone is not enough: after a crash or a reboot the number
    can belong to any program."""
    command = _output(["ps", "-o", "command=", "-p", str(pid)])
    return any(marker in command for marker in MARKERS)


def stop(port: int, state_file: Path) -> None:
    """Stops this tool's server: the one in the state file, and anything on the port that is one of ours (a worktree and the main
    checkout share the port, and each keeps its own state file). Never a process that is not ours."""
    pids = set()
    pid = read_state(state_file).get("pid")
    if isinstance(pid, int):
        pids.add(pid)
    state_file.unlink(missing_ok=True)
    pids.update(int(p) for p in _output(["lsof", "-nP", "-tiTCP:%d" % port, "-sTCP:LISTEN"]).split())
    pids = {p for p in pids if _is_ours(p)}
    for pid in pids:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass
    # Until they are gone, so what comes next (a server on the same port, say) finds the port free.
    deadline = time.time() + 5
    while any(_alive(pid) for pid in pids) and time.time() < deadline:
        time.sleep(0.05)


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        pass
    return True
