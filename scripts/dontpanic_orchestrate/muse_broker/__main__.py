"""Command-line entry point for the temporary attach probe."""

import argparse
import errno
import json
import os
import re
import secrets
import subprocess
import sys
import tempfile
import threading
from http.client import HTTPConnection
from pathlib import Path

from .protocol import VERSIONS
from .server import HOST, PORT, Probe

FAILURE = "Probe failed. Check configuration and loopback availability."


class Parser(argparse.ArgumentParser):
    def error(self, message):
        self.exit(2, "Invalid probe options. See --help.\n")


def number(value, error):
    try:
        return int(value)
    except ValueError:
        raise ValueError(error) from None


def allowed_host(runner=None):
    if runner is None:
        runner = subprocess.run
    for binary in ("/Applications/Tailscale.app/Contents/MacOS/Tailscale", "tailscale"):
        try:
            result = runner(
                [binary, "status", "--json"], capture_output=True, check=True, timeout=5
            )
        except OSError:
            continue
        except subprocess.SubprocessError:
            return None
        try:
            name = json.loads(result.stdout)["Self"]["DNSName"]
        except (ValueError, KeyError, TypeError):
            return None
        if isinstance(name, str) and re.fullmatch(r"[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.?", name):
            return name.rstrip(".")
        return None
    return None


def configured(args):
    if not re.fullmatch("[A-Za-z_][A-Za-z0-9_]*", args.prefix_env):
        raise ValueError("Invalid probe prefix")
    port = number(args.port, "Invalid probe port")
    if port == 0:
        raise ValueError("Invalid probe port")
    hosts = os.getenv("MUSE_PROBE_ALLOWED_HOSTS")
    allowed_hosts = [s.strip().lower().rstrip(".") for s in (hosts or "").split(",") if s.strip()]
    if hosts is not None and not any(allowed_hosts):
        raise ValueError("Invalid probe host list")
    return Probe(
        os.getenv(args.prefix_env),
        os.getenv("MUSE_PROBE_KILL_FILE"),
        host=args.host,
        port=port,
        minutes=number(args.minutes, "Invalid host or duration"),
        allowed_hosts=allowed_hosts,
        origins=[
            s.strip() for s in os.getenv("MUSE_PROBE_ALLOWED_ORIGINS", "").split(",") if s.strip()
        ],
        challenge=os.getenv("MUSE_PROBE_CHALLENGE", ""),
    )


def check(ok):
    if not ok:
        raise RuntimeError("Probe check failed")


def selftest():
    with tempfile.TemporaryDirectory() as directory:
        server = Probe(secrets.token_urlsafe(32), Path(directory) / "KILL", port=0)
        thread = threading.Thread(target=server.run)
        thread.start()
        try:

            def send(method, params, expected=200):
                message = {"jsonrpc": "2.0", "method": method, "params": params}
                if expected != 202:
                    message["id"] = 1
                client = HTTPConnection(*server.server_address, timeout=2)
                try:
                    path = "/other" if expected == 404 else server.route.decode()
                    client.request(
                        "POST",
                        path,
                        json.dumps(message) if expected != 404 else b"",
                        {
                            "Content-Type": "application/json",
                            "Accept": "application/json, text/event-stream",
                        },
                    )
                    response = client.getresponse()
                    data = response.read()
                    check(response.status == expected and "Server" not in response.headers)
                    if expected == 200:
                        return json.loads(data)["result"]
                    check(not data)
                finally:
                    client.close()

            check(
                send("initialize", {"protocolVersion": VERSIONS[0]})["protocolVersion"]
                == VERSIONS[0]
            )
            send("notifications/initialized", {}, 202)
            check(sorted(t["name"] for t in send("tools/list", {})["tools"]) == ["echo", "ping"])
            check(
                send("tools/call", {"name": "ping", "arguments": {}})["content"][0][
                    "text"
                ].startswith("pong ")
            )
            check(
                send("tools/call", {"name": "echo", "arguments": {"text": "tester"}})["content"][0][
                    "text"
                ]
                == "tester"
            )
            send("ping", {}, 404)
        finally:
            server.stop.set()
            thread.join()


def main(argv=None, *, runner=None):
    parser = Parser(allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True)
    serve = commands.add_parser("serve", allow_abbrev=False)
    serve.add_argument("--host", default=HOST)
    serve.add_argument("--port", default=PORT)
    serve.add_argument("--minutes", default=30)
    serve.add_argument("--prefix-env", default="MUSE_PROBE_PREFIX")
    commands.add_parser("gen-prefix")
    commands.add_parser("allowed-host")
    commands.add_parser("selftest")
    args = parser.parse_args(argv)
    try:
        if args.command == "gen-prefix":
            print(secrets.token_urlsafe(32))
        elif args.command == "allowed-host":
            name = allowed_host(runner)
            if not name:
                print("Funnel hostname unavailable.", file=sys.stderr)
                return 1
            print(name)
        elif args.command == "serve":
            try:
                probe = configured(args)
            except ValueError as exc:
                # Only emit fixed diagnostics, even for unexpected validation errors.
                messages = {
                    ("Invalid probe prefix",): "Invalid probe prefix.",
                    ("Invalid KILL path",): "Invalid KILL path.",
                    ("Invalid probe port",): "Invalid probe port.",
                    ("Invalid probe host list",): "Invalid probe host list.",
                    ("Invalid probe origin",): "Invalid probe origin.",
                    ("Invalid host or duration",): (
                        "Invalid probe host." if args.host != HOST else "Invalid probe duration."
                    ),
                }
                print(messages.get(exc.args, FAILURE), file=sys.stderr)
                return 1
            probe.run()
        else:
            selftest()
            print("selftest passed")
    except KeyboardInterrupt:
        return 130
    except PermissionError:
        print("Probe permission denied", file=sys.stderr)
        return 1
    except OSError as exc:
        if exc.errno == errno.EADDRINUSE:
            print("Port busy or recently closed. Check lsof, wait 60 s, retry.", file=sys.stderr)
        else:
            print(FAILURE, file=sys.stderr)
        return 1
    except Exception:
        print(FAILURE, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
