"""Sign-ins, altered tokens and cleanup behind staged-auth-tests.sh. Standard library only.

    staged_auth_tests.py prepare             lock out other runs, check Funnel, kcadm and the
                                             window, remove leftover users
    staged_auth_tests.py snapshot            print fingerprints of all client settings
    staged_auth_tests.py run [--host NAME]   run every case, one PASS or FAIL line each
    staged_auth_tests.py cleanup             delete every temporary user

Passwords, TOTP secrets, codes and tokens exist only in this process. Keycloak receives them
over loopback HTTP and kcadm through its standard input, so they reach no file, no argument
list and no output. Replies and error texts can quote a request or the private URL prefix.
Nothing prints those either. The client settings include the secret of kids-broker, so they
appear only inside a SHA-256.
"""

import argparse
import base64
import fcntl
import hashlib
import hmac
import json
import os
import re
import secrets
import signal
import struct
import subprocess
import sys
import time
from contextlib import suppress
from dataclasses import dataclass, field
from html.parser import HTMLParser
from http.client import HTTPConnection, HTTPMessage
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit

ROOT = "/opt/kids-harness"
PRIVATE = "/Users/silexbroker/private"
TAILSCALE = "/Applications/Tailscale.app/Contents/MacOS/Tailscale"
KEYCLOAK_PORT = 8080
EDGE_PORT = 8443
REALM = "silex-kids"
CLIENT = "muse-connector"
SCOPE = "kids.tools"
# Only this script creates users with such names, and never two runs at once. A run may therefore
# delete every one of them.
USER = "staged-test-"
# staged-auth-tests.sh opens its lock file under this number and keeps it open until it exits.
LOCK = 9
# The realm's failureFactor. A second failure within its quickLoginCheckMilliSeconds locks the
# user early and stops the count, so the attempts are spaced.
FAILURES = 5
PAUSE = 1.5
# The real token has to work this many seconds before it expires.
MARGIN = 10
# What Keycloak's error page says when no usable second factor exists. A wrong password shows the
# login page again, and other errors, such as a lost cookie, have other texts on the same page.
NO_FACTOR_TEXT = "Invalid username or password."

SIGN_IN = f"""kcadm cannot use its saved administrator sign-in, or Keycloak is not running.
To sign in again, run this and then repeat:

  (cd / && sudo -u silexbroker env JAVA_HOME={ROOT}/java \\
    {ROOT}/keycloak/bin/kcadm.sh config credentials --config {PRIVATE}/kcadm.config \\
    --server "http://127.0.0.1:{KEYCLOAK_PORT}/$(sudo sed -n 's/^PREFIX=//p' {ROOT}/config/pins.conf)" \\
    --realm master --user <administrator>)"""

REFUSED = (
    "Keycloak issued this token as designed. If the answer was 401, the pinned signing keys are"
    "\n      outdated or introspection refused it. For the latter, look for INTROSPECT_TOKEN_ERROR"
    "\n      in /var/log/kids-harness/keycloak.log."
)

NO_TOKEN = "test 5, no token"  # noqa: S105  # a case name
NO_FACTOR = "test 5, right password without a second factor"
THIRD_USER = "test 5, valid token of a third user"
UNSIGNED = "test 5, unsigned token"
ALG_NONE = "test 5, alg=none token"
OTHER_AUDIENCE = "test 5, token changed to another audience"
OTHER_ISSUER = "test 5, token changed to another issuer"
NO_AUDIENCE = "test 5, real token without the harness audience"
EXPIRED = "test 5, the same real token after it expired"
LOCKOUT = "test 16, lockout after wrong passwords"
LOCKED = "test 16, right password during the lockout"
JOBS = "zero jobs"
CASES = (
    NO_TOKEN,
    NO_FACTOR,
    THIRD_USER,
    UNSIGNED,
    ALG_NONE,
    OTHER_AUDIENCE,
    OTHER_ISSUER,
    NO_AUDIENCE,
    LOCKOUT,
    LOCKED,
    EXPIRED,
    JOBS,
)


class Failed(Exception):
    """Its text is always written in this file and never taken from a reply, so it is printable."""


def say(text: str) -> None:
    print(text, flush=True)


# Commands on this Mac


def command(*arguments: str, data: str = "", seconds: float = 60, **options: Any) -> str | None:
    """Output of one finished command, or None if it failed. Its error text is dropped.

    Signals wait until it has finished, because a kcadm that outlived this process could still
    create a user behind the cleanup. Its own session keeps Ctrl-C away from it, and keeps sudo
    from taking over the terminal.
    """
    held = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGINT, signal.SIGTERM, signal.SIGHUP})
    try:
        result = subprocess.run(  # noqa: S603  # fixed commands
            arguments,
            input=data,
            capture_output=True,
            text=True,
            timeout=seconds,
            start_new_session=True,
            **options,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, held)
    return result.stdout if result.returncode == 0 else None


def as_broker(*arguments: str, data: str = "") -> str | None:
    # That account cannot read the owner's working directory.
    return command("sudo", "-u", "silexbroker", *arguments, data=data, cwd="/")


def kc(action: str, path: str, *arguments: str, data: str = "") -> str:
    output = as_broker(
        "env",
        f"JAVA_HOME={ROOT}/java",
        f"{ROOT}/keycloak/bin/kcadm.sh",
        *(action, path, "-r", REALM, *arguments),
        *("--config", f"{PRIVATE}/kcadm.config"),
        data=data,
    )
    if output is None:
        raise Failed(f"kcadm could not {action} {path.partition('/')[0]}")
    return output


def job_count() -> int:
    query = "select count(*) from jobs"
    output = as_broker("sqlite3", "-readonly", f"{PRIVATE}/authorization.db", query)
    if output is None or not output.strip().isdecimal():
        raise Failed("could not count the jobs in authorization.db")
    return int(output)


def funnel_is_off() -> bool:
    # macOS Tailscale.app acts as the CLI only with SHLVL set.
    environment = {"PATH": "/usr/bin:/bin", "SHLVL": "1"}
    status = command(TAILSCALE, "funnel", "status", seconds=5, env=environment)
    return status is not None and status.strip() == "No serve config"


# Realm state


def canonical(value: Any) -> Any:
    """Keycloak returns sets as lists in no fixed order. Sorting keeps equal settings equal."""
    if isinstance(value, dict):
        return {name: canonical(item) for name, item in value.items()}
    if isinstance(value, list):
        return sorted(map(canonical, value), key=lambda item: json.dumps(item, sort_keys=True))
    return value


def fingerprint(value: Any) -> str:
    return hashlib.sha256(json.dumps(canonical(value), sort_keys=True).encode()).hexdigest()


def clients() -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """All settings of every registered client, and those of muse-connector."""
    everything = json.loads(kc("get", "clients"))
    ids = [client["id"] for client in everything if client["clientId"] == CLIENT]
    if len(ids) != 1:
        raise Failed(f"the realm needs exactly one client {CLIENT}")
    return everything, json.loads(kc("get", f"clients/{ids[0]}"))


def snapshot() -> None:
    everything, client = clients()
    names = sorted(entry["clientId"] for entry in everything)
    say(f"  {CLIENT} SHA-256  {fingerprint(client)}")
    say(f"  all clients SHA-256     {fingerprint(everything)}")
    say(f"  {len(names)} clients: {', '.join(names)}")


def temporary_users() -> list[str]:
    found = json.loads(kc("get", "users", "-q", f"username={USER}", "--fields", "id,username"))
    return [user["id"] for user in found if re.fullmatch(USER + "[0-9a-f]{16}", user["username"])]


def cleanup() -> int:
    """Delete the temporary users of this and of any interrupted run, and confirm it."""
    deleted = 0
    users = temporary_users()
    # A kcadm that was still running may add a user meanwhile. Only Keycloak's own list, read
    # again after the last deletion too, decides whether any is left.
    for _ in range(3):
        if not users:
            break
        for user in users:
            try:
                kc("delete", f"users/{user}")
                deleted += 1
            except Failed:
                continue
        users = temporary_users()
    if users:
        raise Failed("Keycloak still lists a temporary user")
    return deleted


@dataclass(frozen=True, repr=False)
class User:
    name: str
    id: str
    password: str
    secret: str


def create_user(*, second_factor: bool) -> User:
    """An ordinary user without roles, whose ID the broker's configuration does not know.

    An administrator may store a TOTP credential together with a new user. The realm needs no
    change for it, and the sign-in flow then treats it like one enrolled through a link.
    """
    name = USER + secrets.token_hex(8)
    password, secret = secrets.token_urlsafe(24), secrets.token_hex(20)
    credentials = [dict(type="password", value=password, temporary=False)]
    if second_factor:
        kind = dict(subType="totp", digits=6, counter=0, period=30, algorithm="HmacSHA1")
        credentials.append(
            dict(
                type="otp",
                secretData=json.dumps(dict(value=secret)),
                credentialData=json.dumps(kind),
            )
        )
    user = json.dumps(dict(username=name, enabled=True, credentials=credentials))
    return User(name, kc("create", "users", "-i", "-f", "-", data=user).strip(), password, secret)


# Codes and tokens


def totp(secret: bytes, moment: float, digits: int = 6) -> str:
    """RFC 6238 with HMAC-SHA1 and 30-second steps."""
    digest = hmac.new(secret, struct.pack(">Q", int(moment) // 30), hashlib.sha1).digest()
    offset = digest[-1] & 15
    number = struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF
    return str(number % 10**digits).zfill(digits)


def encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def challenge(verifier: str) -> str:
    """PKCE S256."""
    return encode(hashlib.sha256(verifier.encode("ascii")).digest())


def read_token(token: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """Header and claims, not verified."""
    header, claims, _ = token.split(".")
    decoded = [json.loads(base64.urlsafe_b64decode(part + "==")) for part in (header, claims)]
    return decoded[0], decoded[1]


def unsigned(token: str) -> str:
    return token.rpartition(".")[0] + "."


def alg_none(token: str) -> str:
    header, _ = read_token(token)
    changed = encode(json.dumps(header | {"alg": "none"}).encode())
    return f"{changed}.{token.split('.')[1]}."


def altered(token: str, **claims: str) -> str:
    """Other claims under the original signature."""
    header, _, signature = token.split(".")
    changed = encode(json.dumps(read_token(token)[1] | claims).encode())
    return f"{header}.{changed}.{signature}"


@dataclass(frozen=True, repr=False)
class Site:
    origin: str
    prefix: str
    token_type: str
    control: Path

    @property
    def host(self) -> str:
        return self.origin.removeprefix("https://")

    @property
    def realm(self) -> str:
        return f"/{self.prefix}/realms/{REALM}"

    @property
    def mcp(self) -> str:
        return f"/{self.prefix}/mcp"

    def require_staging(self) -> None:
        """Refuse unless the window that the owner armed is an open staging window.

        The edge answers 401 in a public window too. Only the root helper's WINDOW marker tells
        the two apart, see muse_broker/control_directory.py. Whether the watchdog guards the
        window as well, the edge decides on every request.
        """
        marker = ""
        with suppress(OSError, ValueError):
            marker = (self.control / "WINDOW").read_text()
        window = re.fullmatch(r"([1-9][0-9]{0,11}) (staging|public)\n", marker)
        if window is None:
            reason = "no window is armed"
        elif window[2] != "staging":
            raise Failed("the armed window is public. These tests run only in a staging window")
        elif int(window[1]) <= time.time():
            reason = "the staging window has expired"
        elif any(os.path.lexists(self.control / name) for name in ("CLOSED", "KILL", "LOCKDOWN")):
            reason = "the staging window is closed"
        else:
            return
        raise Failed(f"{reason}. Open a staging window first, see step 8 of the rollout guide")


def installed_site(host: str = "") -> Site:
    try:
        config = json.loads(Path(ROOT, "config/live.json").read_text())
        control = Path(config["control_dir"])
        # The broker compares the token header with this value.
        token_type = config["broker"].get("token_type", "at+jwt")
    except (OSError, ValueError, LookupError, TypeError, AttributeError):
        raise Failed("the installed live.json is unreadable or incomplete") from None
    if not control.is_absolute() or token_type not in ("at+jwt", "JWT"):
        raise Failed("control_dir or token_type in the installed live.json is unsupported")
    try:
        lines = Path(ROOT, "config/pins.conf").read_text().splitlines()
    except OSError:
        raise Failed("the installed pins.conf is unreadable") from None
    pins = dict(line.split("=", 1) for line in lines if "=" in line)
    origin = f"https://{host}" if host else pins.get("ORIGIN", "")
    site = Site(origin, pins.get("PREFIX", ""), token_type, control)
    if not (
        re.fullmatch(r"https://[a-z0-9-]+(\.[a-z0-9-]+)+", site.origin)
        and re.fullmatch(r"[A-Za-z0-9_-]{43}", site.prefix)
    ):
        raise Failed("the pinned origin or prefix is missing or malformed")
    return site


def flaw(site: Site, user: User, token: str) -> str:
    """Name what is wrong with a token besides its user. Empty if nothing is.

    The broker answers 403 to a wrong scope too. Its 403 therefore proves that the user was
    refused only if everything else about the token is right.
    """
    header, claims = read_token(token)
    expected = {
        "iss": site.origin + site.realm,
        "aud": site.origin + site.mcp,
        "azp": CLIENT,
        "scope": SCOPE,
        "acr": "kids-mfa",
        "sub": user.id,
    }
    for name, value in expected.items():
        if claims.get(name) != value:
            return name
    if (header.get("alg"), header.get("typ")) != ("RS256", site.token_type):
        return "header"
    if not {"pwd", "otp"} <= set(claims.get("amr") or ()):
        return "amr"
    if not claims.get("sid"):
        return "sid"
    times = [claims.get(name) for name in ("auth_time", "iat", "exp")]
    if not all(type(value) is int for value in times):
        return "auth_time, iat or exp"
    return "" if times[0] <= times[1] < times[2] <= times[1] + 300 else "lifetime"


# Loopback HTTP


def send(
    port: int, method: str, target: str, headers: dict[str, str], body: str | None = None
) -> tuple[int, HTTPMessage, str]:
    connection = HTTPConnection("127.0.0.1", port, timeout=15)
    try:
        connection.request(method, target, body, headers)
        reply = connection.getresponse()
        return reply.status, reply.headers, reply.read(1 << 20).decode("utf-8", "replace")
    finally:
        connection.close()


@dataclass(repr=False)
class Form:
    action: str
    hidden: dict[str, str] = field(default_factory=dict)
    names: set[str] = field(default_factory=set)

    @property
    def kind(self) -> str:
        for kind, names in (
            ("login", {"username", "password"}),
            ("second factor", {"otp"}),
            ("factor setup", {"totp", "totpSecret"}),
            ("consent", {"accept"}),
        ):
            if names <= self.names:
                return kind
        return "unknown"


class Forms(HTMLParser):
    def __init__(self, text: str) -> None:
        super().__init__()
        self.found: list[Form] = []
        # The message of Keycloak's error page: the first paragraph in its kc-error-message.
        self.error = ""
        self._message = ""
        self._open = False
        self.feed(text)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = {name: value or "" for name, value in attrs}
        name = values.get("name", "")
        if values.get("id") == "kc-error-message":
            self._message = "expected"
        elif tag == "p" and self._message == "expected":
            self._message = "open"
        if tag == "form":
            self.found.append(Form(values.get("action", "")))
            self._open = True
        elif self._open and name and tag in ("input", "button"):
            self.found[-1].names.add(name)
            if values.get("type", "").lower() == "hidden":
                self.found[-1].hidden[name] = values.get("value", "")

    def handle_endtag(self, tag: str) -> None:
        if tag == "form":
            self._open = False
        elif self._message and tag in ("p", "div"):
            self._message = "read"

    def handle_data(self, data: str) -> None:
        if self._message == "open":
            self.error += data


class SignIn:
    """One browser sign-in of muse-connector, with Authorization Code and PKCE S256.

    It talks to the loopback Keycloak only. The redirect to the registered callback is read
    and never followed.
    """

    def __init__(self, site: Site, callback: str, scope: str = SCOPE) -> None:
        self._site = site
        self._callback = callback
        self._cookies: dict[str, str] = {}
        self._verifier = secrets.token_urlsafe(48)
        self._state = secrets.token_urlsafe(32)
        query = dict(
            response_type="code",
            client_id=CLIENT,
            redirect_uri=callback,
            state=self._state,
            code_challenge=challenge(self._verifier),
            code_challenge_method="S256",
        )
        if scope:
            query["scope"] = scope
        self._open(f"{site.realm}/protocol/openid-connect/auth?{urlencode(query)}")

    def _local(self, address: str) -> str:
        """Pages use relative addresses or the public origin. Anything else is not Keycloak."""
        path = address.removeprefix(self._site.origin)
        return path if path.startswith(self._site.realm + "/") else ""

    def _open(self, target: str, fields: dict[str, str] | None = None) -> None:
        for _ in range(10):
            headers = {"Host": self._site.host}
            if self._cookies:
                headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in self._cookies.items())
            method, body = "GET", None
            if fields is not None:
                method, body = "POST", urlencode(fields)
                headers["Content-Type"] = "application/x-www-form-urlencoded"
            self.status, reply, text = send(KEYCLOAK_PORT, method, target, headers, body)
            for cookie in reply.get_all("Set-Cookie", []):
                name, _, value = cookie.partition(";")[0].partition("=")
                self._cookies[name.strip()] = value.strip()
                if not value.strip() or re.search(r";\s*max-age=0\b", cookie, re.I):
                    del self._cookies[name.strip()]
            self._redirect, self._form = reply.get("Location", ""), None
            page = Forms(text)
            self.error = page.error.strip()
            if not self._redirect:
                known = [form for form in page.found if form.kind != "unknown"]
                self._form = known[0] if known else None
                return
            target, fields = self._local(self._redirect), None
            if not target:
                return
        raise Failed("Keycloak redirected too often")

    @property
    def page(self) -> str:
        """login, second factor, factor setup, consent, callback, or error without any form."""
        if self._redirect:
            return "callback"
        return self._form.kind if self._form else "error"

    def submit(self, page: str, **fields: str) -> None:
        if self._form is None or self.page != page:
            raise Failed(f"Keycloak showed its {self.page} page instead of the {page} page")
        target = self._local(self._form.action)
        if not target:
            raise Failed(f"the {page} form points away from Keycloak")
        self._open(target, self._form.hidden | fields)

    def redeem(self) -> str:
        """Exchange the authorization code for an access token."""
        if self.page != "callback":
            raise Failed(f"the sign-in ended on Keycloak's {self.page} page")
        if not self._redirect.startswith(self._callback + ("&" if "?" in self._callback else "?")):
            raise Failed("Keycloak redirected to another address than the registered callback")
        answer = parse_qs(urlsplit(self._redirect).query)
        if answer.get("state") != [self._state] or len(answer.get("code", [])) != 1:
            raise Failed("the callback carries no authorization code for this sign-in")
        fields = dict(
            grant_type="authorization_code",
            client_id=CLIENT,
            redirect_uri=self._callback,
            code=answer["code"][0],
            code_verifier=self._verifier,
        )
        headers = {"Host": self._site.host, "Content-Type": "application/x-www-form-urlencoded"}
        target = f"{self._site.realm}/protocol/openid-connect/token"
        status, _, text = send(KEYCLOAK_PORT, "POST", target, headers, urlencode(fields))
        if status != 200:
            raise Failed(f"Keycloak refused the authorization code with {status}")
        return json.loads(text)["access_token"]


# The cases


class StagedTests:
    def __init__(self, site: Site, callback: str) -> None:
        self._site = site
        self._callback = callback
        self._token = ""
        self.results: dict[str, bool] = {}

    def check(self, case: str, passed: bool, detail: str) -> None:
        self.results[case] = passed
        say(f"{'PASS' if passed else 'FAIL'}  {case}: {detail}")

    def call(self, token: str = "") -> int:
        """Status of one MCP call through the edge, after waiting out its shared rate limit."""
        headers = {"Host": self._site.host, "Content-Type": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        for _ in range(3):
            self._site.require_staging()
            status, reply, _ = send(EDGE_PORT, "POST", self._site.mcp, headers, "{}")
            if status != 429:
                break
            wait = reply.get("Retry-After", "")
            seconds = min(int(wait), 60) if wait.isdecimal() else 60
            self.wait(time.time() + seconds, "the edge accepts requests again")
        return status

    def expect(self, case: str, status: int, token: str = "") -> bool:
        answer = self.call(token)
        hint = ""
        if answer == 503:
            hint = ". The window just ended, its watchdog is silent, or introspection failed"
        self.check(case, answer == status, f"answered {answer}, expected {status}{hint}")
        return answer == status

    def wait(self, end: float, event: str) -> None:
        while (left := end - time.time()) > 0:
            say(f"      {left:.0f} s until {event}")
            time.sleep(min(left, 30))

    def token_for(self, user: User, scope: str = SCOPE) -> str:
        attempt = SignIn(self._site, self._callback, scope)
        attempt.submit("login", username=user.name, password=user.password)
        attempt.submit("second factor", otp=totp(user.secret.encode(), time.time()))
        if attempt.page == "consent":
            attempt.submit("consent", accept="Yes")
        return attempt.redeem()

    def second_factor(self) -> None:
        user = create_user(second_factor=False)
        attempt = SignIn(self._site, self._callback)
        attempt.submit("login", username=user.name, password=user.password)
        # The error page has neither a form nor a redirect, so nobody got a code.
        refused = (attempt.page, attempt.status) == ("error", 400)
        known = attempt.error == NO_FACTOR_TEXT
        detail = f"Keycloak answered {attempt.status} with its {attempt.page} page"
        if refused and not known:
            detail += ", but does not say that the sign-in failed"
        self.check(NO_FACTOR, refused and known, detail)

    def third_user(self) -> None:
        user = create_user(second_factor=True)
        token = self.token_for(user)
        if wrong := flaw(self._site, user, token):
            self.check(THIRD_USER, False, f"Keycloak issued a token with an unexpected {wrong}")
            return
        # Without this 403 the 401 answers below would say nothing about the changes.
        if not self.expect(THIRD_USER, 403, token):
            say(f"      {REFUSED}")
            return
        self._token = token
        self.expect(UNSIGNED, 401, unsigned(token))
        self.expect(ALG_NONE, 401, alg_none(token))
        other = "https://other.example.invalid"
        self.expect(OTHER_AUDIENCE, 401, altered(token, aud=other + self._site.mcp))
        self.expect(OTHER_ISSUER, 401, altered(token, iss=other + self._site.realm))

    def lockout(self) -> None:
        user = create_user(second_factor=True)
        # Also shows that this user's password and code are right before the lockout.
        token = self.token_for(user, scope="")
        if "aud" in read_token(token)[1]:
            self.check(NO_AUDIENCE, False, "Keycloak added an audience that nobody asked for")
        else:
            self.expect(NO_AUDIENCE, 401, token)

        attempt = SignIn(self._site, self._callback)
        for _ in range(FAILURES):
            time.sleep(PAUSE)
            attempt.submit("login", username=user.name, password=secrets.token_urlsafe(24))
        for _ in range(10):
            count, locked = self.failures(user)
            if locked:
                break
            time.sleep(1)
        self.check(
            LOCKOUT,
            locked and count >= FAILURES,
            f"Keycloak counts {count} failures, disabled: {str(locked).lower()}",
        )
        attempt.submit("login", username=user.name, password=user.password)
        still = self.failures(user)[1]
        self.check(
            LOCKED,
            locked and still and attempt.page == "login",
            f"Keycloak showed its {attempt.page} page, disabled: {str(still).lower()}",
        )

    def failures(self, user: User) -> tuple[int, bool]:
        state = json.loads(kc("get", f"attack-detection/brute-force/users/{user.id}"))
        return state["numFailures"], state["disabled"] is True

    def expiry(self) -> None:
        if not self._token:
            raise Failed("no real token got as far as 403")
        end = read_token(self._token)[1]["exp"]
        self.wait(end - MARGIN, "the real token is about to expire")
        before = self.call(self._token)
        self.wait(end + 1, "the real token has expired")
        after = self.call(self._token)
        self.check(
            EXPIRED,
            (before, after) == (403, 401),
            f"answered {before} shortly before and {after} after, expected 403 and 401",
        )

    def run(self) -> bool:
        jobs = job_count()
        if not self.expect(NO_TOKEN, 401):
            raise Failed(
                "the edge must answer 401 without a token, see step 8 of the rollout guide"
            )
        # Expiry comes last, so the other cases use up most of the token's five minutes.
        for step in (self.second_factor, self.third_user, self.lockout, self.expiry):
            try:
                step()
            except Failed as error:
                say(f"      {step.__name__} stopped: {error}")
            except Exception as error:  # Its text could quote a request.
                say(f"      {step.__name__} stopped: {type(error).__name__}")
        now = job_count()
        self.check(JOBS, jobs == now == 0, f"{jobs} before and {now} after")
        for case in CASES:
            if case not in self.results:
                self.check(case, False, "did not run")
        return all(self.results.values())


def prepare() -> None:
    try:
        # The lock belongs to the open file, so it outlives this process and ends with the script.
        fcntl.flock(LOCK, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise Failed("another run is still going. Wait until it has ended") from None
    if not funnel_is_off():
        raise Failed("Funnel must be off. Its status has to be exactly: No serve config")
    try:
        temporary_users()
    except Failed:
        raise Failed(SIGN_IN) from None
    if leftover := cleanup():
        say(f"Removed {leftover} temporary users that an interrupted run had left.")
    installed_site().require_staging()


def run(host: str) -> bool:
    site = installed_site(host)
    _, client = clients()
    callbacks = client.get("redirectUris") or []
    if client.get("enabled") is not True or len(callbacks) != 1 or "*" in callbacks[0]:
        raise Failed(
            f"{CLIENT} must be enabled with exactly one callback, without a wildcard."
            f" It has {len(callbacks)}. Finish that client first"
        )
    return StagedTests(site, callbacks[0]).run()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("command", choices=("prepare", "snapshot", "run", "cleanup"))
    parser.add_argument("--host", default="")
    args = parser.parse_args(argv)
    try:
        if args.command == "run":
            return 0 if run(args.host) else 1
        if args.command == "cleanup":
            say(f"Deleted {cleanup()} temporary users.")
        else:
            {"prepare": prepare, "snapshot": snapshot}[args.command]()
        return 0
    except Failed as error:
        print(f"staged tests: {error}", file=sys.stderr)
    except Exception as error:  # Its text could quote a request.
        print(f"staged tests: stopped by {type(error).__name__}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
