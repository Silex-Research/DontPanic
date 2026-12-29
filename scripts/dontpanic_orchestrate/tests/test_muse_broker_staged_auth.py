"""Staged sign-in tests against a fake Keycloak behind the real edge and broker code.

The fake answers like Keycloak 26.8.4 with the packaged realm: the same pages, redirects,
token claims and brute-force counting. Everything runs on ephemeral loopback ports.
"""

import base64
import hashlib
import html
import importlib.util
import json
import os
import re
import secrets
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import ExitStack
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any
from urllib.parse import parse_qs, urlencode

import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from dontpanic_orchestrate.muse_broker import live, live_http
from dontpanic_orchestrate.muse_broker.edge_policy import EdgeRequest
from dontpanic_orchestrate.muse_broker.live_http import Reply
from dontpanic_orchestrate.muse_broker.oauth_boundary import encode
from dontpanic_orchestrate.tests.test_muse_broker_live import (
    HOST,
    MCP,
    ORIGIN,
    PREFIX,
    REALM,
    Rig,
    serving,
)
from dontpanic_orchestrate.tests.test_muse_broker_oauth import compact

pytestmark = pytest.mark.skipif(os.geteuid() == 0, reason="root bypasses file permissions")

DEPLOY = Path(__file__).resolve().parents[3] / "deploy/kids-harness"
SCRIPT = DEPLOY / "staged-auth-tests.sh"
HELPER = DEPLOY / "staged_auth_tests.py"
CALLBACK = "https://callback.example.com/oauth/callback"
LOGIN = REALM + "/login-actions/"
OPENID = REALM + "/protocol/openid-connect/"
ADMINISTRATOR = "administrator-sign-in-hidden"
UNCHANGED = "PASS  the settings of muse-connector and of all other clients are unchanged"
# What Keycloak 26.8.4 shows if a sign-in cannot go on. Several errors share status and page.
ERROR_PAGE = '<div id="kc-error-message">\n <p class="instruction">{}</p>\n</div>'
NO_COOKIE = "Restart login cookie not found. It may have expired."


def load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("staged_auth_tests", HELPER)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


staged = load()


class Clock:
    """Real time plus every pause, which returns at once. A file shares it with the script."""

    def __init__(self, path: Path) -> None:
        self.path = path
        path.write_text("0")

    def time(self) -> float:
        return time.time() + float(self.path.read_text() or 0)

    def sleep(self, seconds: float) -> None:
        new = self.path.with_suffix(".new")
        new.write_text(str(float(self.path.read_text()) + seconds))
        new.replace(self.path)


# The same clock for the helper's own process.
SHARED_CLOCK = """
import os, time as _real
class time:
    def time():
        with open({path!r}) as file:
            return _real.time() + float(file.read())
    def sleep(seconds):
        total = time.time() - _real.time() + seconds
        with open({path!r} + ".new", "w") as file:
            file.write(str(total))
        os.replace({path!r} + ".new", {path!r})
"""


class Keycloak:
    """The parts of Keycloak that the staged tests use. `faults` name what it does wrong."""

    def __init__(self, clock: Clock, key: rsa.RSAPrivateKey) -> None:
        self.clock = clock
        self.key = key
        self.faults: set[str] = set()
        self.users: dict[str, dict[str, Any]] = {}
        self.created = 0
        self.deletions = 0
        self.failing_deletions = 0
        self.on_create: Callable[[], None] = lambda: None
        self.on_delete: Callable[[], None] = lambda: None
        self.sessions: dict[str, dict[str, Any]] = {}
        self.grants: dict[str, dict[str, Any]] = {}
        self.secrets: set[str] = {ADMINISTRATOR}
        self.arguments: list[list[str]] = []
        self.signed_in = True
        self.header_type = "at+jwt"
        names = ("account", "admin-cli", "kids-broker")
        self.clients: list[dict[str, Any]] = [
            {"id": f"id-{name}", "clientId": name, "enabled": True} for name in names
        ]
        self.clients[-1]["secret"] = self.hide("client-secret-hidden")
        self.muse: dict[str, Any] = {
            "id": "id-muse-connector",
            "clientId": "muse-connector",
            "enabled": True,
            "redirectUris": [CALLBACK],
            "defaultClientScopes": ["basic", "acr"],
            "attributes": {"pkce.code.challenge.method": "S256"},
        }

    def hide(self, value: str) -> str:
        self.secrets.add(value)
        return value

    # kcadm

    def kcadm(self, arguments: list[str], data: str) -> tuple[int, str]:
        self.arguments.append(arguments)
        action, path, *rest = arguments
        assert rest[:2] == ["-r", "silex-kids"] and rest[-2] == "--config"
        if not self.signed_in:
            return 1, ""
        if action == "create":
            assert path == "users" and rest[2:5] == ["-i", "-f", "-"]
            self.on_create()
            user = json.loads(data) | {"id": str(secrets.token_hex(16)), "failures": 0}
            user |= {"last": 0.0, "locked": 0.0}
            for item in user["credentials"]:
                self.hide(item["value"] if "value" in item else item["secretData"])
                if "secretData" in item:
                    self.hide(json.loads(item["secretData"])["value"])
            self.created += 1
            self.users[user["id"]] = user
            return 0, user["id"] + "\n"
        if action == "delete":
            self.on_delete()
            self.deletions += 1
            if "undeletable" in self.faults or self.deletions <= self.failing_deletions:
                return 1, ""
            return (0, "") if self.users.pop(path.removeprefix("users/"), None) else (1, "")
        assert action == "get"
        if path == "users":
            assert "username=staged-test-" in rest
            named = [dict(id=u["id"], username=u["username"]) for u in self.users.values()]
            return 0, json.dumps([*named, dict(id="kept", username="my-staged-test-user")])
        # Sets come back in any order.
        self.muse["defaultClientScopes"].reverse()
        self.clients.reverse()
        if path == "clients":
            assert rest[2:-2] == [], "only the full settings show every change"
            return 0, json.dumps([*self.clients, self.muse])
        if path == "clients/id-muse-connector":
            return 0, json.dumps(self.muse)
        user = self.users[path.removeprefix("attack-detection/brute-force/users/")]
        return 0, json.dumps(
            dict(numFailures=user["failures"], disabled=user["locked"] > self.clock.time())
        )

    # Pages

    def page(self, session: str, step: str, fields: str, action: str = "") -> tuple[int, str, str]:
        query = urlencode(dict(session=session, step=step))
        action = html.escape(action or f"{ORIGIN}{LOGIN}authenticate?{query}")
        other = '<form action="/elsewhere"><input type="hidden" name="locale" value="en"></form>'
        return 200, "", f'{other}<form action="{action}" method="post">{fields}</form>'

    def login(self, session: str) -> tuple[int, str, str]:
        fields = '<input name="username"><input name="password" type="password"/>'
        return self.page(session, "password", fields)

    def start(self, query: dict[str, str]) -> tuple[int, str, str]:
        assert query["client_id"] == "muse-connector"
        assert [query["redirect_uri"]] == self.muse["redirectUris"]
        assert query["code_challenge_method"] == "S256" and query["response_type"] == "code"
        session = self.hide(secrets.token_urlsafe(16))
        self.sessions[session] = dict(query)
        return self.login(session)

    def password(self, session: str, form: dict[str, str]) -> tuple[int, str, str]:
        user = next(u for u in self.users.values() if u["username"] == form["username"])
        now = self.clock.time()
        if user["locked"] > now and "right password always works" not in self.faults:
            return self.login(session)
        right = user["credentials"][0]["value"] == form["password"]
        if not right:
            user["failures"] += 1
            # A second failure within one second locks early and stops the count.
            if now - user["last"] < 1 or user["failures"] >= 5:
                user["locked"] = now + 60
            if "no lockout" in self.faults:
                user["locked"] = 0.0
            user["last"] = now
            return self.login(session)
        self.sessions[session]["user"] = user
        if len(user["credentials"]) > 1:
            fields = '<input type="hidden" name="selectedCredentialId" value="a&amp;b">'
            return self.page(session, "code", fields + '<input name="otp">')
        if "no factor needed" in self.faults:
            return self.finish(session)
        if "factor setup" in self.faults:
            setup = '<input name="totp"><input type="hidden" name="totpSecret" value="x">'
            return self.page(session, "setup", setup)
        if "bare 400" in self.faults:
            return 400, "", "<h1>Bad Request</h1><p>Invalid username or password.</p>"
        if "other error" in self.faults:
            return 400, "", ERROR_PAGE.format(NO_COOKIE)
        status = 500 if "refusal with 500" in self.faults else 400
        return status, "", ERROR_PAGE.format("Invalid username or password.")

    def code(self, session: str, form: dict[str, str]) -> tuple[int, str, str]:
        assert form["selectedCredentialId"] == "a&b"
        self.hide(form["otp"])
        user = self.sessions[session]["user"]
        secret = json.loads(user["credentials"][1]["secretData"])["value"]
        now = self.clock.time()
        if form["otp"] not in {staged.totp(secret.encode(), now + skew) for skew in (-30, 0, 30)}:
            return self.page(session, "code", '<input name="otp">')
        user["failures"] = 0
        if "scope" not in self.sessions[session]:
            return self.finish(session)
        query = urlencode(dict(session=session, execution="OAUTH_GRANT"))
        return 302, f"{ORIGIN}{LOGIN}required-action?{query}", ""

    def consent(self, session: str) -> tuple[int, str, str]:
        buttons = '<button name="accept"></button><button name="cancel"></button>'
        hidden = '<input type="hidden" name="session_code" value="consent-code">'
        action = f"{LOGIN}consent?{urlencode(dict(session=session))}"
        return self.page(session, "", hidden + buttons, action)

    def finish(self, session: str) -> tuple[int, str, str]:
        code = self.hide(secrets.token_urlsafe(16))
        self.grants[code] = self.sessions[session]
        query = urlencode(
            dict(state=self.sessions[session]["state"], session_state=session, code=code)
        )
        # Only a comparison of the whole address tells these two apart.
        stray = "/stray" if "stray redirect" in self.faults else ""
        return 302, f"{self.sessions[session]['redirect_uri']}{stray}?{query}", ""

    def token(self, form: dict[str, str]) -> tuple[int, dict[str, Any]]:
        grant = self.grants.pop(form["code"])
        digest = hashlib.sha256(form["code_verifier"].encode()).digest()
        assert encode(digest) == grant["code_challenge"]
        assert form["grant_type"] == "authorization_code" and form["client_id"] == "muse-connector"
        assert form["redirect_uri"] == grant["redirect_uri"]
        now = int(self.clock.time())
        claims: dict[str, Any] = dict(iss=ORIGIN + REALM, azp="muse-connector", sid="one")
        claims |= dict(iat=now, exp=now + 300, scope=grant.get("scope", ""))
        if "scope" in grant:
            claims |= dict(aud=ORIGIN + MCP, sub=grant["user"]["id"], auth_time=now)
            claims |= dict(acr="kids-mfa", amr=["pwd", "otp"])
            if "wide scope" in self.faults:
                claims["scope"] = "openid kids.tools"
        elif "audience for everybody" in self.faults:
            claims["aud"] = ORIGIN + MCP
        header = dict(alg="RS256", kid="real", typ=self.header_type)
        token = self.hide(compact(header, claims, self.key))
        return 200, dict(access_token=token, refresh_token=self.hide(secrets.token_urlsafe(16)))

    def respond(
        self, target: str, form: dict[str, str] | None, cookies: str
    ) -> tuple[int, str, str]:
        path, _, text = target.partition("?")
        query = {name: values[0] for name, values in parse_qs(text).items()}
        if path == OPENID + "auth" and form is None:
            return self.start(query)
        if path == OPENID + "token" and form is not None:
            status, answer = self.token(form)
            return status, "", json.dumps(answer)
        if path == OPENID + "token/introspect":
            return 200, "", json.dumps(dict(active="inactive" not in self.faults))
        session = query["session"]
        # Without its cookie Keycloak does not continue a sign-in, and a cleared one stays gone.
        assert cookies == f"AUTH_SESSION_ID={session}", cookies
        if path == LOGIN + "required-action" and form is None:
            return self.consent(session)
        if path == LOGIN + "consent" and form == dict(session_code="consent-code", accept="Yes"):
            return self.finish(session)
        assert path == LOGIN + "authenticate" and form is not None
        return dict(password=self.password, code=self.code)[query["step"]](session, form)


def handler(keycloak: Keycloak) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_: object) -> None:
            pass

        def reply(self, status: int, location: str, body: str) -> None:
            self.send_response(status)
            if location:
                self.send_header("Location", location)
            session = re.search(r"session=([\w-]+)", self.path + body)
            if session:
                self.send_header("Set-Cookie", f"AUTH_SESSION_ID={session[1]};Path=/;HttpOnly")
                self.send_header("Set-Cookie", "KC_RESTART=;Path=/;Max-Age=0")
            self.send_header("Content-Length", str(len(body.encode())))
            self.end_headers()
            self.wfile.write(body.encode())

        def do_GET(self) -> None:
            assert self.headers["Host"] == HOST[1]
            self.reply(*keycloak.respond(self.path, None, self.headers.get("Cookie", "")))

        def do_POST(self) -> None:
            body = self.rfile.read(int(self.headers["Content-Length"])).decode()
            if self.path == "/kcadm":
                self.reply(200, "", json.dumps(keycloak.kcadm(**json.loads(body))))
                return
            assert self.headers["Host"] == HOST[1]
            form = {name: values[0] for name, values in parse_qs(body).items()}
            self.reply(*keycloak.respond(self.path, form, self.headers.get("Cookie", "")))

    return Handler


def named(token: str) -> str:
    """Which case a token on its way to the broker belongs to."""
    if not token:
        return staged.NO_TOKEN
    head, body, signature = token.split(".")
    header, claims = (json.loads(base64.urlsafe_b64decode(p + "==")) for p in (head, body))
    if header["alg"] == "none":
        return staged.ALG_NONE
    if not signature:
        return staged.UNSIGNED
    if "aud" not in claims:
        return staged.NO_AUDIENCE
    if claims["aud"] != ORIGIN + MCP:
        return staged.OTHER_AUDIENCE
    return staged.OTHER_ISSUER if claims["iss"] != ORIGIN + REALM else staged.THIRD_USER


def default_signals() -> None:
    """A test run in the background ignores SIGINT, and bash cannot trap what it inherits so."""
    for number in (signal.SIGINT, signal.SIGHUP):
        signal.signal(number, signal.SIG_DFL)


class Stage:
    """The fake Keycloak, the real edge and broker, and copies of the scripts wired to them."""

    def __init__(
        self, root: Path, key: rsa.RSAPrivateKey, stack: ExitStack, header_type: str = "at+jwt"
    ) -> None:
        self.root = root
        self.clock = Clock(root / "clock")
        self.keycloak = Keycloak(self.clock, key)
        self.keycloak.header_type = header_type
        self.answers: dict[str, list[int]] = {}
        self.jobs = root / "jobs"
        self.jobs.write_text("0")

        server = ThreadingHTTPServer(("127.0.0.1", 0), handler(self.keycloak))
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
        stack.callback(server.server_close)
        stack.callback(server.shutdown)
        self.keycloak_port = server.server_address[1]

        self.rig = rig = Rig(root)
        # A staging window that the owner opens now. The edge sees it as of this second, so its
        # heartbeat stays fresh. The scripts read the same marker with the moving clock.
        rig.now = int(self.clock.time())
        rig.reopen()
        rig.data["broker"]["token_type"] = header_type
        numbers = key.public_key().public_numbers()
        n, e = (encode(v.to_bytes(size, "big")) for v, size in ((numbers.n, 256), (numbers.e, 3)))
        jwk = dict(kty="RSA", use="sig", alg="RS256", kid="real", n=n, e=e)
        rig.write("jwks.json", json.dumps(dict(keys=[jwk])))
        config = rig.config()
        ports = {live.KEYCLOAK_PORT: self.keycloak_port}

        def forward(port: int, *request: Any) -> Reply:
            return live_http.forward(ports[port], *request)

        service = live.build_service(config, forward, clock=self.clock.time)
        stack.callback(service.close)
        stops = (service.authenticate, service.apply_stops)
        broker = live.Broker(config, rig.store, *stops, log=rig.events.append, clock=rig.clock)
        ports[live.BROKER_PORT] = stack.enter_context(serving(broker))
        edge = live.Edge(config, rig.store, log=rig.events.append, forward=forward, clock=rig.clock)
        self.edge_port = stack.enter_context(
            serving(SimpleNamespace(respond=self.faulty(edge), label=edge.label))
        )

    def faulty(self, edge: live.Edge) -> Callable[[EdgeRequest], Reply]:
        """The real answer, unless a test planned other answers for this kind of token."""

        def respond(request: EdgeRequest) -> Reply:
            assert request.target == MCP and request.body == b"{}"
            headers = {name.lower(): value for name, value in request.headers}
            planned = self.answers.get(
                named(headers.get("authorization", "").removeprefix("Bearer "))
            )
            reply = edge.respond(request)
            if not planned:
                return reply
            status = planned.pop(0) if len(planned) > 1 else planned[0]
            return Reply(status, (("Retry-After", "7"),)) if status else reply

        return respond

    # Inside this process

    def patch(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def as_broker(*arguments: str, data: str = "") -> str | None:
            if arguments[0] == "sqlite3":
                return self.jobs.read_text()
            assert arguments[0] == "env" and arguments[2].endswith("/bin/kcadm.sh")
            code, output = self.keycloak.kcadm(list(arguments[3:]), data)
            return None if code else output

        monkeypatch.setattr(staged, "time", self.clock)
        monkeypatch.setattr(staged, "KEYCLOAK_PORT", self.keycloak_port)
        monkeypatch.setattr(staged, "EDGE_PORT", self.edge_port)
        monkeypatch.setattr(staged, "as_broker", as_broker)
        monkeypatch.setattr(staged, "funnel_is_off", lambda: True)
        self.configure()
        monkeypatch.setattr(staged, "ROOT", str(self.root / "opt"))

    def configure(self) -> None:
        """The two installed files that the helper reads."""
        config = self.root / "opt/config"
        config.mkdir(parents=True)
        (config / "pins.conf").write_text(f"ORIGIN={ORIGIN}\nPREFIX={PREFIX[1:]}\n")
        (config / "live.json").write_text(json.dumps(self.rig.data))

    def window(self, kind: str, seconds: int = 1800) -> None:
        """The marker that the root helper writes when the owner arms a window."""
        deadline = int(self.clock.time()) + seconds
        self.rig.mark("WINDOW", f"{deadline} {kind}\n".encode())
        self.rig.mark("HEARTBEAT", f"{deadline} {self.rig.now:.0f}\n".encode())

    # Through the shell script

    def install(self) -> None:
        """Copies of both scripts, with nothing but their constants changed."""
        root, commands = self.root, self.root / "bin"
        for path in (commands, root / "opt/keycloak/bin", root / "broker"):
            path.mkdir(parents=True)
        self.configure()
        (root / "broker/kcadm.config").write_text(ADMINISTRATOR)
        python = root / "opt/venv/bin/python"
        python.parent.mkdir(parents=True)
        kcadm = f"""#!{sys.executable} -IS
import json, sys
from http.client import HTTPConnection
connection = HTTPConnection("127.0.0.1", {self.keycloak_port})
call = dict(arguments=sys.argv[1:], data=sys.stdin.read())
connection.request("POST", "/kcadm", json.dumps(call))
code, output = json.load(connection.getresponse())
print(output, end="")
print("kcadm quotes {PREFIX} and {ADMINISTRATOR}", file=sys.stderr)
sys.exit(code)
"""
        calls = f"echo \"$0 $*\" >>'{root}/calls'\n"
        stubs = {
            python: f"{calls}exec '{sys.executable}' \"$@\"",
            commands / "uname": "echo Darwin",
            commands / "id": "echo 0",
            commands / "sudo": f'{calls}[ "$1 $2" = "-u silexbroker" ] && shift 2 && exec "$@"',
            commands / "sqlite3": f"cat '{self.jobs}'",
            commands / "tailscale": f"cat '{root}/funnel'",
        }
        for path, action in stubs.items():
            path.write_text(f"#!/bin/sh\n{action}\n")
            path.chmod(0o755)
        (root / "opt/keycloak/bin/kcadm.sh").write_text(kcadm)
        (root / "opt/keycloak/bin/kcadm.sh").chmod(0o755)
        (root / "funnel").write_text("No serve config\n")
        changes = {
            SCRIPT: [
                ("PATH=/usr/bin:", f"PATH={commands}:/usr/bin:"),
                ("PYTHON=/opt/kids-harness/venv/bin/python\n", f"PYTHON='{python}'\n"),
                ("LOCK=/opt/kids-harness/staged-auth.lock\n", f"LOCK='{root}/opt/lock'\n"),
            ],
            HELPER: [
                ('ROOT = "/opt/kids-harness"\n', f'ROOT = "{root}/opt"\n'),
                ('PRIVATE = "/Users/silexbroker/private"\n', f'PRIVATE = "{root}/broker"\n'),
                ("KEYCLOAK_PORT = 8080\n", f"KEYCLOAK_PORT = {self.keycloak_port}\n"),
                ("EDGE_PORT = 8443\n", f"EDGE_PORT = {self.edge_port}\n"),
                ("\nimport time\n", SHARED_CLOCK.format(path=str(self.clock.path))),
                (
                    'TAILSCALE = "/Applications/Tailscale.app/Contents/MacOS/Tailscale"\n',
                    f'TAILSCALE = "{commands}/tailscale"\n',
                ),
            ],
        }
        for source, replacements in changes.items():
            text = source.read_text()
            for old, new in replacements:
                assert text.count(old) == 1, old
                text = text.replace(old, new)
            (root / source.name).write_text(text)

    def command(self, *arguments: str) -> list[str]:
        return ["/bin/bash", str(self.root / SCRIPT.name), "--apply", *arguments]

    def apply(self, *arguments: str) -> tuple[int, str, str]:
        """Exit status, output and error output of one run in its own process group."""
        self.process = subprocess.Popen(
            self.command(*arguments),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
            preexec_fn=default_signals,
        )
        output, errors = self.process.communicate(timeout=60)
        return self.process.returncode, output, errors

    def assert_no_secrets(self, *texts: str) -> None:
        # Six digits can be part of a hash, so codes count only as separate words.
        for secret in self.keycloak.secrets | {PREFIX[1:]}:
            pattern = re.compile(rf"(?<!\w){re.escape(secret)}(?!\w)")
            for text in texts:
                assert pattern.search(text) is None, "a secret was printed"


@pytest.fixture(scope="module")
def key() -> rsa.RSAPrivateKey:
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture
def stage(tmp_path: Path, key: rsa.RSAPrivateKey) -> Iterator[Stage]:
    with ExitStack() as stack:
        yield Stage(tmp_path, key, stack)


@pytest.fixture
def inside(stage: Stage, monkeypatch: pytest.MonkeyPatch) -> Stage:
    stage.patch(monkeypatch)
    return stage


@pytest.fixture
def script(stage: Stage) -> Stage:
    stage.install()
    return stage


def failed(output: str) -> set[str]:
    return set(re.findall(r"^FAIL  (.+?): ", output, re.M))


def passed(output: str) -> set[str]:
    return set(re.findall(r"^PASS  (.+?): ", output, re.M))


# Arguments and the dry run


def test_dry_run_is_the_default_and_starts_nothing() -> None:
    result = subprocess.run(["/bin/bash", "-x", str(SCRIPT)], capture_output=True, text=True)
    assert result.returncode == 0 and result.stdout.startswith("DRY RUN: nothing is changed.")
    executed = {
        line.lstrip("+").split()[0].strip("'")
        for line in result.stderr.splitlines()
        if re.match(r"\++ \S", line) and "=" not in line.split()[1]
    }
    assert executed == {"set", "export", "dirname", "cd", "pwd", "[", "cat", "exit"}
    for promise in (
        "not\n     after SIGKILL",
        "never in a public window",
        "403",
        "401",
        "zero jobs",
    ):
        assert promise in result.stdout


@pytest.mark.parametrize(
    "arguments, code, message",
    [
        (["--help"], 0, "usage: staged-auth-tests.sh"),
        (["--host", "host.tailnet.ts.net"], 0, "DRY RUN"),
        (["--unknown"], 2, "usage: staged-auth-tests.sh"),
        (["apply"], 2, "usage: staged-auth-tests.sh"),
        (["--host"], 1, "--host needs a value"),
        (["--host", "https://host.ts.net"], 1, "must be the public host name"),
        (["--host", "host.ts.net:443"], 1, "must be the public host name"),
        (["--host", "host"], 1, "must be the public host name"),
        (["--host", ""], 1, "must be the public host name"),
    ],
)
def test_arguments(arguments: list[str], code: int, message: str) -> None:
    result = subprocess.run(["/bin/bash", str(SCRIPT), *arguments], capture_output=True, text=True)
    assert result.returncode == code and message in result.stdout + result.stderr


def test_apply_needs_root(script: Stage) -> None:
    (script.root / "bin/id").write_text("#!/bin/sh\necho 501\n")
    code, _, errors = script.apply()
    assert code == 1 and "must run as root, use sudo" in errors
    assert script.keycloak.arguments == []


def test_scripts_only_name_temporary_users_as_a_target_of_changes() -> None:
    text = HELPER.read_text()
    changes = re.findall(r'kc\("(\w+)", (f?"[^"]+")', text)
    assert {change for change in changes if change[0] != "get"} == {
        ("create", '"users"'),
        ("delete", 'f"users/{user}"'),
    }
    assert "kcadm" not in SCRIPT.read_text().split("PLAN\n    exit 0")[1].split("finish()")[0]


# Codes and tokens


@pytest.mark.parametrize(
    "moment, code",
    [
        (59, "94287082"),
        (1111111109, "07081804"),
        (1111111111, "14050471"),
        (1234567890, "89005924"),
        (2000000000, "69279037"),
        (20000000000, "65353130"),
    ],
)
def test_totp_matches_rfc_6238(moment: int, code: str) -> None:
    secret = b"12345678901234567890"
    assert staged.totp(secret, moment, digits=8) == code
    assert staged.totp(secret, moment + 0.9) == code[2:]


def test_pkce_matches_rfc_7636() -> None:
    verifier = "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"
    assert staged.challenge(verifier) == "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"


def test_altered_tokens_change_only_what_they_name(key: rsa.RSAPrivateKey) -> None:
    header = dict(alg="RS256", kid="real", typ="at+jwt")
    claims = dict(iss="issuer", aud="audience", sub="ü", exp=1)
    token = compact(header, claims, key)
    head, body, signature = token.split(".")
    assert staged.read_token(token) == (header, claims)
    assert staged.unsigned(token) == f"{head}.{body}."
    none = staged.alg_none(token)
    assert staged.read_token(none) == (header | {"alg": "none"}, claims)
    assert none.split(".")[1:] == [body, ""]
    for change in (dict(aud="other"), dict(iss="other")):
        changed = staged.altered(token, **change)
        assert staged.read_token(changed) == (header, claims | change)
        assert changed.split(".")[0] == head and changed.split(".")[2] == signature


@pytest.mark.parametrize(
    "change, name",
    [
        ({}, ""),
        (dict(iss="x"), "iss"),
        (dict(aud=None), "aud"),
        (dict(aud=[ORIGIN + MCP]), "aud"),
        (dict(azp="other-client"), "azp"),
        (dict(scope="openid kids.tools"), "scope"),
        (dict(acr="1"), "acr"),
        (dict(sub="someone"), "sub"),
        (dict(amr=["pwd"]), "amr"),
        (dict(amr=None), "amr"),
        (dict(sid=""), "sid"),
        (dict(auth_time=None), "auth_time, iat or exp"),
        (dict(exp=1301), "lifetime"),
        (dict(auth_time=1001), "lifetime"),
        (dict(alg="ES256"), "header"),
        (dict(typ="JWT"), "header"),
    ],
)
def test_only_the_user_may_be_wrong_with_the_third_token(change: dict[str, Any], name: str) -> None:
    site = staged.Site(ORIGIN, PREFIX[1:], "at+jwt", Path("/unused"))
    user = staged.User("staged-test-x", "third", "", "")
    header = dict(alg="RS256", typ="at+jwt")
    claims: dict[str, Any] = dict(iss=ORIGIN + REALM, aud=ORIGIN + MCP, azp="muse-connector")
    claims |= dict(scope="kids.tools", acr="kids-mfa", sub="third", amr=["pwd", "otp"])
    claims |= dict(sid="one", auth_time=1000, iat=1000, exp=1300)
    parts = [header | change if change.keys() & header.keys() else header, claims | change]
    token = ".".join([*(encode(json.dumps(part).encode()) for part in parts), "signature"])
    assert staged.flaw(site, user, token) == name
    # With token_type JWT the broker wants the other header, and nothing else changes.
    other = staged.Site(ORIGIN, PREFIX[1:], "JWT", Path("/unused"))
    if name in ("", "header"):
        assert staged.flaw(other, user, token) == ("" if change == dict(typ="JWT") else "header")


# Pages


@pytest.mark.parametrize(
    "fields, kind, hidden",
    [
        (
            '<input id="username" name="username" value="" autofocus aria-invalid=""/>'
            '<input name="password" type="password"/><input type="submit"/>',
            "login",
            {},
        ),
        (
            '<input type="hidden" name="selectedCredentialId" value="a&amp;b"><input name="otp"/>',
            "second factor",
            {"selectedCredentialId": "a&b"},
        ),
        (
            '<input name="totp"><input type="hidden" name="totpSecret" value="s"/>'
            '<input type="hidden" name="mode"/><input name="userLabel">',
            "factor setup",
            {"totpSecret": "s", "mode": ""},
        ),
        (
            '<input type="hidden" name="session_code" value="c">'
            '<button name="accept" type="submit">Yes</button><button name="cancel">No</button>',
            "consent",
            {"session_code": "c"},
        ),
        ('<input name="password-new"><input name="password-confirm">', "unknown", {}),
    ],
)
def test_forms(fields: str, kind: str, hidden: dict[str, str]) -> None:
    page = (
        f'<input name="otp"><form action="/a?b=1&amp;c=2" method="post"><div>{fields}</div></form>'
    )
    [form] = staged.Forms(page + '<button name="accept">').found
    assert (form.action, form.kind, form.hidden) == ("/a?b=1&c=2", kind, hidden)


@pytest.mark.parametrize(
    "page, message",
    [
        (ERROR_PAGE.format("Invalid username or password."), "Invalid username or password."),
        (ERROR_PAGE.format("One &amp; <b>two</b>") + "<p>three</p>", "One & two"),
        ('<div id="kc-error-message"><p>First.</p><p id="traceId">Second.</p></div>', "First."),
        ('<div id="kc-error-message"></div><p>Outside.</p>', ""),
        ("<p>Invalid username or password.</p>", ""),
        ("", ""),
    ],
)
def test_error_message(page: str, message: str) -> None:
    assert staged.Forms(page).error.strip() == message


def test_fingerprint_ignores_order_and_sees_every_change() -> None:
    client = dict(redirectUris=["a", "b"], attributes=dict(x="1", y="2"), mappers=[{"n": 1}, {}])
    same = dict(mappers=[{}, {"n": 1}], attributes=dict(y="2", x="1"), redirectUris=["b", "a"])
    assert staged.fingerprint(client) == staged.fingerprint(same)
    for change in (dict(redirectUris=["a"]), dict(attributes=dict(x="1")), dict(enabled=True)):
        assert staged.fingerprint(client | change) != staged.fingerprint(client)


# Every case, inside this process


def test_every_case_passes(inside: Stage, capsys: Any) -> None:
    start = inside.clock.time()
    assert staged.main(["run"]) == 0
    output = capsys.readouterr().out
    assert failed(output) == set() and passed(output) == set(staged.CASES)
    assert "answered 403 shortly before and 401 after" in output
    # The expired token really is one that Keycloak signed with five minutes to live.
    assert 300 <= inside.clock.time() - start < 330
    assert inside.keycloak.created == 3 == len(inside.keycloak.users)
    assert staged.main(["cleanup"]) == 0 and inside.keycloak.users == {}
    inside.assert_no_secrets(output, *capsys.readouterr())
    assert not any(inside.keycloak.secrets & set(call) for call in inside.keycloak.arguments)


THIRD = {staged.THIRD_USER, staged.EXPIRED}
ALTERED = {staged.UNSIGNED, staged.ALG_NONE, staged.OTHER_AUDIENCE, staged.OTHER_ISSUER}


@pytest.mark.parametrize(
    "faults, answers, expected",
    [
        ({"no factor needed"}, {}, {staged.NO_FACTOR}),
        ({"factor setup"}, {}, {staged.NO_FACTOR}),
        # Keycloak answers 400 to a lost cookie too, on the same error page.
        *(({fault}, {}, {staged.NO_FACTOR}) for fault in ("bare 400", "other error")),
        ({"refusal with 500"}, {}, {staged.NO_FACTOR}),
        # The broker answers 403 to this scope as well, but not because of the user.
        ({"wide scope"}, {}, THIRD | ALTERED),
        ({"inactive"}, {}, THIRD | ALTERED),
        ({"audience for everybody"}, {}, {staged.NO_AUDIENCE}),
        ({"no lockout"}, {}, {staged.LOCKOUT, staged.LOCKED}),
        ({"right password always works"}, {}, {staged.LOCKED}),
        (
            {"stray redirect"},
            {},
            THIRD | ALTERED | {staged.NO_AUDIENCE, staged.LOCKOUT, staged.LOCKED},
        ),
        (set(), {staged.THIRD_USER: [200]}, THIRD | ALTERED),
        (set(), {staged.THIRD_USER: [403]}, {staged.EXPIRED}),
        (set(), {staged.THIRD_USER: [403, 401]}, {staged.EXPIRED}),
        *((set(), {case: [403]}, {case}) for case in (*sorted(ALTERED), staged.NO_AUDIENCE)),
    ],
)
def test_every_fault_fails_its_own_case(
    inside: Stage,
    capsys: Any,
    faults: set[str],
    answers: dict[str, list[int]],
    expected: set[str],
) -> None:
    inside.keycloak.faults = faults
    inside.answers = {case: list(planned) for case, planned in answers.items()}
    assert staged.main(["run"]) == 1
    captured = capsys.readouterr()
    assert failed(captured.out) == expected
    assert passed(captured.out) == set(staged.CASES) - expected
    assert ("INTROSPECT_TOKEN_ERROR" in captured.out) is (
        "inactive" in faults or answers.get(staged.THIRD_USER) == [200]
    )
    inside.assert_no_secrets(*captured)


def test_unspaced_attempts_would_not_reach_the_limit(
    inside: Stage, monkeypatch: Any, capsys: Any
) -> None:
    monkeypatch.setattr(staged, "PAUSE", 0)
    assert staged.main(["run"]) == 1
    output = capsys.readouterr().out
    assert failed(output) == {staged.LOCKOUT} and "counts 2 failures, disabled: true" in output


@pytest.mark.parametrize("before, after", [(0, 1), (2, 2), (1, 0)])
def test_any_job_fails(inside: Stage, capsys: Any, before: int, after: int) -> None:
    inside.jobs.write_text(str(before))
    inside.keycloak.on_create = lambda: inside.jobs.write_text(str(after)) and None
    assert staged.main(["run"]) == 1
    output = capsys.readouterr().out
    assert failed(output) == {staged.JOBS} and f"{before} before and {after} after" in output


def test_unexpected_400_is_no_refusal(inside: Stage, capsys: Any) -> None:
    inside.keycloak.faults = {"bare 400"}
    assert staged.main(["run"]) == 1
    output = capsys.readouterr().out
    assert f"FAIL  {staged.NO_FACTOR}: Keycloak answered 400 with its error page, but" in output


@pytest.mark.parametrize("status", [503, 403, 200])
def test_nothing_is_created_without_a_401(inside: Stage, capsys: Any, status: int) -> None:
    inside.answers = {staged.NO_TOKEN: [status]}
    assert staged.main(["run"]) == 1
    captured = capsys.readouterr()
    assert failed(captured.out) == {staged.NO_TOKEN} and passed(captured.out) == set()
    assert "must answer 401 without a token" in captured.err and inside.keycloak.created == 0


def edge_admits(stage: Stage) -> bool:
    headers = {"Host": HOST[1], "Content-Type": "application/json"}
    return bool(staged.send(stage.edge_port, "POST", MCP, headers, "{}")[0] == 401)


def test_a_public_window_is_refused(inside: Stage, capsys: Any) -> None:
    inside.window("public")
    # The edge admits requests and answers 401 there as well, so its answer proves nothing.
    assert edge_admits(inside)
    assert staged.main(["run"]) == 1
    captured = capsys.readouterr()
    assert "the armed window is public" in captured.err and captured.out == ""
    assert inside.keycloak.created == 0


@pytest.mark.parametrize(
    "marker, reason",
    [
        (None, "no window is armed"),
        ("", "no window is armed"),
        ("{later} staging", "no window is armed"),
        ("{later} staging \n", "no window is armed"),
        ("{later} other\n", "no window is armed"),
        ("{later} staging\n{later} public\n", "no window is armed"),
        ("{now} staging\n", "the staging window has expired"),
        ("{now} public\n", "the armed window is public"),
        *((name, "the staging window is closed") for name in ("CLOSED", "KILL", "LOCKDOWN")),
    ],
)
def test_only_an_open_staging_window_counts(
    inside: Stage, capsys: Any, marker: str | None, reason: str
) -> None:
    # The edge keeps answering 401 here, so only the script's own look at the markers can refuse.
    inside.answers = {staged.NO_TOKEN: [401]}
    now = int(inside.clock.time())
    if marker is None:
        (inside.rig.control / "WINDOW").unlink()
    elif marker.isupper():
        inside.rig.mark(marker)
    else:
        inside.rig.mark("WINDOW", marker.format(now=now, later=now + 600).encode())
    assert staged.main(["run"]) == 1
    captured = capsys.readouterr()
    assert reason in captured.err and captured.out == "" and inside.keycloak.created == 0


def test_a_window_that_turns_public_meanwhile_stops_every_call(inside: Stage, capsys: Any) -> None:
    inside.keycloak.on_create = lambda: inside.window("public")
    assert staged.main(["run"]) == 1
    captured = capsys.readouterr()
    # The two cases that ask only Keycloak still count, and no token reaches the edge.
    assert passed(captured.out) == {
        staged.NO_TOKEN,
        staged.NO_FACTOR,
        staged.JOBS,
    }
    assert "third_user stopped: the armed window is public" in captured.out


def test_rate_limit_is_waited_out(inside: Stage, capsys: Any) -> None:
    inside.answers = {staged.NO_TOKEN: [429, 429, 0], staged.UNSIGNED: [429, 0]}
    assert staged.main(["run"]) == 0
    assert capsys.readouterr().out.count("7 s until the edge accepts requests again") == 3
    inside.answers = {staged.NO_TOKEN: [429]}
    assert staged.main(["run"]) == 1
    assert "answered 429, expected 401" in capsys.readouterr().out


def test_unexpected_errors_never_print_their_text(
    inside: Stage, monkeypatch: Any, capsys: Any
) -> None:
    def explode(*_: Any, **__: Any) -> str:
        raise ValueError(ADMINISTRATOR)

    monkeypatch.setattr(staged, "totp", explode)
    assert staged.main(["run"]) == 1
    captured = capsys.readouterr()
    assert "third_user stopped: ValueError" in captured.out
    monkeypatch.setattr(staged, "clients", explode)
    assert staged.main(["snapshot"]) == 1
    last = capsys.readouterr()
    assert last.err == "staged tests: stopped by ValueError\n"
    inside.assert_no_secrets(*captured, *last)


@pytest.mark.parametrize(
    "change",
    [
        dict(enabled=False),
        dict(redirectUris=[]),
        dict(redirectUris=["https://a/*"]),
        dict(redirectUris=[CALLBACK, CALLBACK + "/second"]),
    ],
)
def test_unfinished_client_is_refused(inside: Stage, capsys: Any, change: dict[str, Any]) -> None:
    inside.keycloak.muse |= change
    assert staged.main(["run"]) == 1
    captured = capsys.readouterr()
    assert "with exactly one callback" in captured.err and "Finish that client" in captured.err
    # Refused before the first request, not after a case has run.
    assert captured.out == "" and inside.keycloak.created == 0


def test_host_option_and_pins(inside: Stage, capsys: Any) -> None:
    assert staged.installed_site("other.example").host == "other.example"
    pins = Path(staged.ROOT, "config/pins.conf")
    for text in ("", f"PREFIX={PREFIX[1:]}\n", f"ORIGIN={ORIGIN}\nPREFIX=short\n"):
        pins.write_text(text)
        assert staged.main(["run"]) == 1
        assert "missing or malformed" in capsys.readouterr().err
    pins.write_text(f"ORIGIN={ORIGIN}:8443\nPREFIX={PREFIX[1:]}\n")
    assert staged.main(["run"]) == 1
    pins.unlink()
    assert staged.main(["run"]) == 1
    assert "pins.conf is unreadable" in capsys.readouterr().err


@pytest.mark.parametrize("token_type", ["JWT", "at+jwt"])
def test_configured_token_type(
    tmp_path: Path, key: rsa.RSAPrivateKey, monkeypatch: Any, capsys: Any, token_type: str
) -> None:
    with ExitStack() as stack:
        stage = Stage(tmp_path, key, stack, token_type)
        stage.patch(monkeypatch)
        # The real broker code has the same setting and accepts these tokens.
        assert staged.main(["run"]) == 0
        assert passed(capsys.readouterr().out) == set(staged.CASES)
        # Keycloak now issues the other type, which the broker would refuse.
        stage.keycloak.header_type = {"JWT": "at+jwt", "at+jwt": "JWT"}[token_type]
        assert staged.main(["run"]) == 1
        assert "a token with an unexpected header" in capsys.readouterr().out


def test_live_json(inside: Stage, capsys: Any) -> None:
    live_json = Path(staged.ROOT, "config/live.json")
    data = json.loads(live_json.read_text())
    del data["broker"]["token_type"]
    live_json.write_text(json.dumps(data))
    assert staged.installed_site() == staged.Site(ORIGIN, PREFIX[1:], "at+jwt", inside.rig.control)
    for value in ("jwt", None, ""):
        live_json.write_text(json.dumps(data | dict(broker={"token_type": value})))
        assert staged.main(["run"]) == 1
        assert "live.json is unsupported" in capsys.readouterr().err
    live_json.write_text(json.dumps(data | dict(control_dir="control")))
    assert staged.main(["run"]) == 1
    assert "live.json is unsupported" in capsys.readouterr().err
    for text in ("", "[]", "{}", json.dumps(data | dict(broker=None))):
        live_json.write_text(text)
        assert staged.main(["run"]) == 1
        assert "live.json is unreadable or incomplete" in capsys.readouterr().err
    live_json.unlink()
    assert staged.main(["run"]) == 1
    assert "live.json is unreadable or incomplete" in capsys.readouterr().err


@pytest.mark.parametrize("failing, code", [(0, 0), (1, 0), (2, 0), (3, 1)])
def test_cleanup_asks_again_after_its_last_deletion(
    inside: Stage, capsys: Any, failing: int, code: int
) -> None:
    name = "staged-test-" + "a" * 16
    inside.keycloak.users[name] = dict(id=name, username=name)
    inside.keycloak.failing_deletions = failing
    # The third and last deletion counts too, if Keycloak no longer lists the user after it.
    assert staged.main(["cleanup"]) == code
    captured = capsys.readouterr()
    assert (inside.keycloak.users == {}) is (code == 0)
    assert ("Deleted 1 temporary users.\n" == captured.out) is (code == 0)
    assert ("still lists a temporary user" in captured.err) is (code == 1)


def test_cleanup_sees_a_user_that_appears_meanwhile(inside: Stage, capsys: Any) -> None:
    names = ["staged-test-" + letter * 16 for letter in "abc"]
    users = inside.keycloak.users
    users[names[0]] = dict(id=names[0], username=names[0])

    def add() -> None:
        if late := next((name for name in names if name not in seen), None):
            seen.add(late)
            users[late] = dict(id=late, username=late)

    seen = {names[0]}
    inside.keycloak.on_delete = add
    assert staged.main(["cleanup"]) == 0 and users == {}
    assert capsys.readouterr().out == "Deleted 3 temporary users.\n"


def test_cleanup_deletes_only_temporary_users(inside: Stage, capsys: Any) -> None:
    for name in ("staged-test-" + "a" * 16, "staged-test-by-hand", "user-a"):
        inside.keycloak.users[name] = dict(id=name, username=name)
    assert staged.main(["cleanup"]) == 0
    assert capsys.readouterr().out == "Deleted 1 temporary users.\n"
    assert set(inside.keycloak.users) == {"staged-test-by-hand", "user-a"}


# The whole script


def test_script_passes_and_leaves_nothing_behind(script: Stage) -> None:
    keycloak = script.keycloak
    code, output, errors = script.apply("--host", HOST[1])
    assert code == 0, output + errors
    assert errors == "" and failed(output) == set() and passed(output) == set(staged.CASES)
    assert keycloak.created == 3 and keycloak.users == {}
    assert output.index("Clients before:") < output.index("PASS") < output.index("Clients after:")
    digests = re.findall(r"muse-connector SHA-256  ([0-9a-f]{64})\n", output)
    assert len(digests) == 2 and digests[0] == digests[1] == staged.fingerprint(keycloak.muse)
    assert UNCHANGED in output and "\nALL PASS: " in output
    # Neither the output nor an argument list or a file ever held a secret.
    script.assert_no_secrets(output, errors, (script.root / "calls").read_text())
    kept = {ADMINISTRATOR, PREFIX[1:]}
    for path in script.root.rglob("*"):
        if path.is_file():
            text = path.read_text(errors="replace")
            assert not any(secret in text for secret in keycloak.secrets - kept), path


@pytest.mark.parametrize("change", ["client", "list", "replaced", "other client"])
def test_script_fails_if_a_client_changes_meanwhile(script: Stage, change: str) -> None:
    keycloak = script.keycloak

    def tamper() -> None:
        if change == "client":
            keycloak.muse["redirectUris"] = [CALLBACK + "/second"]
        elif change == "list":
            keycloak.clients = [*keycloak.clients, dict(id="new", clientId="new")]
        elif change == "other client":
            next(c for c in keycloak.clients if c["clientId"] == "kids-broker")["enabled"] = False
        else:
            keycloak.clients[0]["id"] = "same-name-other-client"

    keycloak.on_delete = tamper
    code, output, _ = script.apply()
    # Every case passes, and only the comparison notices.
    assert code == 1 and passed(output) == set(staged.CASES)
    assert "FAIL  the settings of a client differ" in output
    single = re.findall(r"muse-connector SHA-256  ([0-9a-f]{64})\n", output)
    everything = re.findall(r"all clients SHA-256     ([0-9a-f]{64})\n", output)
    assert everything[0] != everything[1] and (single[0] != single[1]) is (change == "client")
    assert UNCHANGED not in output and "Do not record STAGED-PASS" in output


@pytest.mark.parametrize(
    "stop, user",
    [
        (signal.SIGINT, 3),
        (signal.SIGTERM, 1),
        (signal.SIGTERM, 3),
        (signal.SIGHUP, 2),
        (signal.SIGKILL, 3),
    ],
)
def test_script_deletes_the_users_after_a_signal(script: Stage, stop: int, user: int) -> None:
    keycloak = script.keycloak

    def interrupt() -> None:
        # While kcadm is about to create this user. The cleanup must still see it.
        if keycloak.created == user - 1:
            if stop == signal.SIGINT:
                os.killpg(script.process.pid, stop)
            elif stop == signal.SIGKILL:
                child = subprocess.run(
                    ["pgrep", "-P", str(script.process.pid)], capture_output=True, text=True
                )
                os.kill(int(child.stdout), stop)
            else:
                script.process.send_signal(stop)
            time.sleep(0.2)

    keycloak.on_create = interrupt
    code, output, errors = script.apply()
    assert code == (137 if stop == signal.SIGKILL else 130)
    if stop != signal.SIGKILL:
        # Nothing holds back SIGKILL, so only then may kcadm still run during the cleanup.
        assert keycloak.created == user and keycloak.users == {}
        assert f"Deleted {user} temporary users." in output
    assert UNCHANGED in output and "Do not record STAGED-PASS" in output
    script.assert_no_secrets(output, errors)


def test_script_reports_users_it_could_not_delete(script: Stage) -> None:
    script.keycloak.faults = {"undeletable"}
    code, output, errors = script.apply()
    assert code == 1 and passed(output) == set(staged.CASES)
    assert "TEMPORARY USERS MAY REMAIN" in errors and "Do not record STAGED-PASS" in output
    # The next run removes them before it does anything else.
    script.keycloak.faults = set()
    code, output, _ = script.apply()
    assert code == 0 and "Removed 3 temporary users" in output and script.keycloak.users == {}


def test_next_run_deletes_the_users_of_a_killed_one(script: Stage) -> None:
    keycloak = script.keycloak

    def kill() -> None:
        if keycloak.created == 1:
            os.killpg(script.process.pid, signal.SIGKILL)

    keycloak.on_create = kill
    code, output, _ = script.apply()
    # No trap runs, and the kcadm in progress still creates its user.
    assert code == -signal.SIGKILL and "Clients after:" not in output
    end = time.monotonic() + 10
    while keycloak.created < 2 and time.monotonic() < end:
        time.sleep(0.02)
    assert len(keycloak.users) == 2
    # The lock died with the killed run. Leftovers go first, whatever the window says.
    script.window("public")
    code, output, errors = script.apply()
    assert code == 1 and output == "Removed 2 temporary users that an interrupted run had left.\n"
    assert "the armed window is public" in errors and keycloak.users == {}


def test_a_second_run_leaves_the_users_of_the_first_alone(script: Stage) -> None:
    keycloak = script.keycloak
    second: list[tuple[int, str, str]] = []

    def start() -> None:
        # The first two users exist, and kcadm is creating the third.
        if keycloak.created == 2:
            calls, users = len(keycloak.arguments), set(keycloak.users)
            result = subprocess.run(script.command(), capture_output=True, text=True, timeout=30)
            second.append((result.returncode, result.stdout, result.stderr))
            assert len(keycloak.arguments) == calls and set(keycloak.users) == users

    keycloak.on_create = start
    code, output, errors = script.apply()
    assert code == 0, output + errors
    assert passed(output) == set(staged.CASES) and keycloak.users == {}
    [(status, printed, complaint)] = second
    assert status == 1 and printed == "" and "another run is still going" in complaint
    assert (script.root / "opt/lock").stat().st_mode & 0o777 == 0o600


def test_script_refuses_a_public_window(script: Stage) -> None:
    script.window("public")
    code, output, errors = script.apply()
    assert code == 1 and output == "" and "the armed window is public" in errors
    changes = [call for call in script.keycloak.arguments if call[0] != "get"]
    assert changes == [] and script.keycloak.created == 0


@pytest.mark.parametrize("status", ["", "https://h.example (Funnel on)\n", "# Funnel on:\n"])
def test_script_needs_funnel_off(script: Stage, status: str) -> None:
    (script.root / "funnel").write_text(status)
    code, output, errors = script.apply()
    assert code == 1 and output == "" and "Funnel must be off" in errors
    assert script.keycloak.arguments == []


def test_script_explains_how_to_sign_in_again(script: Stage) -> None:
    script.keycloak.signed_in = False
    code, output, errors = script.apply()
    assert code == 1 and output == "" and script.keycloak.created == 0
    assert "kcadm.sh config credentials" in errors and "--realm master --user" in errors
    # The command looks the private prefix up. Neither it nor kcadm's own error is printed.
    assert "s/^PREFIX=//p" in errors
    script.assert_no_secrets(errors)


# The guide


def test_guide_names_the_script_and_every_case() -> None:
    text = (DEPLOY.parents[1] / "docs/KIDS_HARNESS_LIVE_ROLLOUT.md").read_text()
    step = text[text.index("## 8. Staged tests") : text.index("## 9. First test window")]
    assert step.index("sudo $KH REOPEN") < step.index("staged-auth-tests.sh --apply")
    assert step.index("staged-auth-tests.sh --apply") < step.index("`sudo $KH STAGED-PASS`.")
    assert "has no script for" not in text
    for word in ("expired", "audience", "issuer", "unsigned", "`alg=none`", "third", "lockout"):
        assert word in step, word
    assert "Running it does not void" in step
    for word in ("SIGINT", "SIGTERM", "SIGKILL", "kc delete", "token_type", "exactly one callback"):
        assert word in step, word
    for claim in ("on every exit", "Only\nKeycloak's event log", "To prove that"):
        assert claim not in step, claim
