"""Packaged rollout checks. Scripts run in dry-run mode or against temporary stubs only."""

import fcntl
import grp
import hashlib
import json
import os
import plistlib
import pwd
import re
import shutil
import socket
import stat
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest

from dontpanic_orchestrate.muse_broker import live
from dontpanic_orchestrate.muse_broker.control_directory import (
    HEARTBEAT_LIMIT,
    ControlDirectory,
    ExposureWindow,
    Window,
)
from dontpanic_orchestrate.muse_broker.funnel_watchdog import PINS, FunnelWatchdog
from dontpanic_orchestrate.tests import test_muse_broker_live as live_tests
from dontpanic_orchestrate.tests.test_muse_broker_oauth import A, B
from dontpanic_orchestrate.tests.test_muse_broker_watchdog import EDGE, foreground, funnel, web

DEPLOY = Path(__file__).resolve().parents[3] / "deploy/kids-harness"
HELPER = DEPLOY / "helper/com.silex.kidsharness.control"
SCRIPTS = [HELPER, *sorted(DEPLOY.glob("*.sh"))]
LABEL = "com.silex.kidsharness."
UID = os.geteuid()
# render sets owner and mode itself, so tests name an owner this account may set.
OWNER_SPEC = f"{pwd.getpwuid(UID).pw_name}:{grp.getgrgid(os.getegid()).gr_name}"
# The interpreter running the tests, so these run on Linux CI as well as macOS.
SAFE_PYTHON = sys.executable
OWNER, BOT, BROKER, WORKER = 9001, 9002, 9003, 9004
STOPS = ("DISABLE-user-a", "DISABLE-user-b", "KILL", "LOCKDOWN")
RESTORES = ("CLEAR", "CLEAR-user-a", "CLEAR-user-b", "REOPEN")
WINDOWS = ("ARM-STAGING", "ARM-PUBLIC", "ARM-PERSISTENT", "DISARM", "STAGED-PASS")
DAEMONS = ("keycloak", "edge", "broker", "watchdog")
EXTERNAL = "external closure: UNVERIFIED"
DISARM = "sudo /Library/PrivilegedHelperTools/com.silex.kidsharness.control DISARM\n"
# Like a Go program, this one survives SIGALRM.
STALL = "trap '' ALRM; exec sleep 30"
PRIVILEGED = ("sudo", "dscl", "sysadminctl", "launchctl", "visudo", "chown", "tailscale", "funnel")


@pytest.fixture(scope="module")
def realm() -> dict[str, Any]:
    return json.loads((DEPLOY / "keycloak/silex-kids-realm.json").read_text())


# Realm


def test_realm_identity_policy(realm: dict[str, Any]) -> None:
    assert realm["realm"] == "silex-kids"
    for name in ("registrationAllowed", "resetPasswordAllowed", "rememberMe", "verifyEmail"):
        assert realm[name] is False
    assert realm["identityProviders"] == [] and realm["smtpServer"] == {}
    assert realm["bruteForceProtected"] is True and realm["failureFactor"] == 5
    assert realm["ssoSessionIdleTimeout"] == realm["clientSessionIdleTimeout"] == 600
    assert realm["ssoSessionMaxLifespan"] == realm["clientSessionMaxLifespan"] == 1800
    assert realm["accessTokenLifespan"] <= 300
    assert realm["revokeRefreshToken"] is True and realm["refreshTokenMaxReuse"] == 0
    # no-referrer would make browsers post the login form with "Origin: null",
    # which the edge rejects.
    assert realm["browserSecurityHeaders"]["referrerPolicy"] == "same-origin"


def test_realm_has_two_ordinary_users_and_no_credentials(realm: dict[str, Any]) -> None:
    assert [user["username"] for user in realm["users"]] == [A, B]
    for user in realm["users"]:
        assert user["credentials"] == [] and user["realmRoles"] == [] and user["clientRoles"] == {}
        assert user["requiredActions"] == ["UPDATE_PASSWORD", "CONFIGURE_TOTP"]
        assert user.keys().isdisjoint({"email", "firstName", "lastName"})
    assert "webauthn-register" in [a["alias"] for a in realm["requiredActions"] if a["enabled"]]
    text = json.dumps(realm)
    assert not re.search(r'"(secret|value|secretData|credentialData|privateKey)"', text)


def test_browser_flow_always_needs_two_factors(realm: dict[str, Any]) -> None:
    flows = {
        flow["alias"]: flow["authenticationExecutions"] for flow in realm["authenticationFlows"]
    }
    references = {
        c["alias"]: c["config"]["default.reference.value"] for c in realm["authenticatorConfig"]
    }

    def shape(alias: str) -> list[tuple[Any, ...]]:
        return [
            (row["requirement"], shape(row["flowAlias"]))
            if row["authenticatorFlow"]
            else (
                row["requirement"],
                row["authenticator"],
                references.get(row.get("authenticatorConfig")),
            )
            for row in flows[alias]
        ]

    second = [
        ("ALTERNATIVE", "auth-otp-form", "otp"),
        ("ALTERNATIVE", "webauthn-authenticator", "hwk"),
    ]
    forms = [("REQUIRED", "auth-username-password-form", "pwd"), ("REQUIRED", second)]
    assert shape(realm["browserFlow"]) == [("REQUIRED", forms)]
    closed = [("REQUIRED", "deny-access-authenticator", None)]
    for name in ("registration", "directGrant", "resetCredentials", "firstBrokerLogin"):
        assert shape(realm[name + "Flow"]) == closed
    # A cookie execution would skip both factors.
    assert "auth-cookie" not in json.dumps(realm)


def test_clients_and_registration_are_closed(realm: dict[str, Any]) -> None:
    clients = {client["clientId"]: client for client in realm["clients"]}
    assert set(clients) == {"muse-connector", "kids-broker"}
    for client in clients.values():
        for name in ("implicitFlow", "directAccessGrants", "serviceAccounts"):
            assert client[name + "Enabled"] is False
        assert client["redirectUris"] == [] and client["fullScopeAllowed"] is False
    muse = clients["muse-connector"]
    # Inert until the owner has observed the exact callback.
    assert muse["publicClient"] is True and muse["enabled"] is False
    assert muse["attributes"]["pkce.code.challenge.method"] == "S256"
    assert clients["kids-broker"]["publicClient"] is False
    (policies,) = realm["components"].values()
    config = {p["providerId"]: p["config"] for p in policies}
    assert config["trusted-hosts"]["trusted-hosts"] == []
    assert config["max-clients"]["max-clients"] == ["0"]
    assert {p["subType"] for p in policies} == {"anonymous"}


def test_realm_matches_the_live_configuration(realm: dict[str, Any]) -> None:
    config = live.load_config(DEPLOY / "config/live.example.json")
    (scope,) = realm["clientScopes"]
    mappers = {m["protocolMapper"]: m["config"] for m in scope["protocolMappers"]}
    audience = mappers["oidc-audience-mapper"]["included.custom.audience"]
    assert scope["name"] == "kids.tools" and audience == config.endpoints.resource
    assert {"oidc-sub-mapper", "oidc-acr-mapper", "oidc-amr-mapper"} <= mappers.keys()
    assert {u["id"]: u["username"] for u in realm["users"]} == config.broker.subjects
    assert list(json.loads(realm["attributes"]["acr.loa.map"])) == list(config.broker.approved_acr)
    clients = {client["clientId"] for client in realm["clients"]}
    assert clients == {*config.broker.clients, config.broker.introspection_client}
    conf = (DEPLOY / "keycloak/keycloak.conf").read_text()
    public = config.endpoints.issuer.removesuffix("/realms/silex-kids")
    assert f"\nhostname={public}\n" in conf
    assert f"\nhttp-relative-path=/{config.endpoints.prefix}\n" in conf


# LaunchDaemons


@pytest.mark.parametrize("name", DAEMONS)
def test_daemon(name: str) -> None:
    data = plistlib.loads((DEPLOY / f"launchd/{LABEL}{name}.plist").read_bytes())
    root = name == "watchdog"
    assert data["Label"] == LABEL + name
    assert data["UserName"] == ("root" if root else "silexbroker")
    assert data["RunAtLoad"] is True and data["KeepAlive"] is True
    assert data["Umask"] == (0o022 if root else 0o077)
    # Root must not write into the directory that the broker account owns.
    logs = "/var/log/kids-harness-watchdog.log" if root else f"/var/log/kids-harness/{name}.log"
    assert data["StandardErrorPath"] == data["StandardOutPath"] == logs
    assert data.get("EnvironmentVariables", {}).keys() <= {"JAVA_HOME"}
    arguments = " ".join(data["ProgramArguments"])
    if root:
        assert arguments.endswith("-m dontpanic_orchestrate.muse_broker.funnel_watchdog")
        assert data["WorkingDirectory"] == "/opt/kids-harness/app"
    elif name == "keycloak":
        assert "--http-host=127.0.0.1 --http-port=8080" in arguments
    else:
        assert f"muse_broker.live {name} --host 127.0.0.1 --config" in arguments
    assert len(list((DEPLOY / "launchd").iterdir())) == len(DAEMONS)


# Scripts


@pytest.mark.parametrize("script", SCRIPTS, ids=lambda path: path.name)
def test_shell_syntax(script: Path) -> None:
    assert os.access(script, os.X_OK)
    subprocess.run(["/bin/bash", "-n", str(script)], check=True)


TARGETS = [
    "/opt/kids-harness",
    "/Library/Application Support/KidsHarness",
    "/Library/PrivilegedHelperTools/com.silex.kidsharness.control",
    "/etc/sudoers.d/kids-harness",
    "/var/log/kids-harness",
    "/var/log/kids-harness-watchdog.log",
    "/Users/silexbroker",
    "/Users/silexkid-user-a",
    "/Users/silexkid-user-b",
    *(f"/Library/LaunchDaemons/{LABEL}{name}.plist" for name in DAEMONS),
]


@pytest.mark.parametrize(
    "arguments",
    [
        ["install.sh"],
        ["install.sh", "--start-services", "--owner-uid", "501", "--bot-uid", "502"],
        ["install.sh", "--replace-config"],
        ["uninstall.sh"],
        ["uninstall.sh", "--remove-accounts"],
    ],
)
def test_dry_run_changes_nothing(arguments: list[str]) -> None:
    def state() -> list[object]:
        return [os.lstat(t).st_mtime_ns if os.path.lexists(t) else None for t in TARGETS]

    before = state()
    script, *options = arguments
    result = subprocess.run(
        ["/bin/bash", "-x", str(DEPLOY / script), *options], capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr[-2000:]
    assert "Nothing was changed" in result.stdout and state() == before
    assert "\n+ " not in result.stdout
    # The trace names every command that really ran, with one plus sign per nesting level.
    executed = {
        line.lstrip("+").split()[0].rsplit("/", 1)[-1]
        for line in result.stderr.splitlines()
        if re.match(r"\++ \S", line)
    }
    assert "run" in executed
    if script == "uninstall.sh":
        assert "would do first" in result.stdout and "control directory now: " in result.stdout
        assert "/control/STATE until the end" in result.stdout and DISARM in result.stdout
        # Perl takes the lock. A dry run must not.
        assert "perl" not in executed
    writers = {"mkdir", "rm", "mv", "cp", "ln", "chmod", "touch", "tar", "sed", "pkill", "openssl"}
    assert executed.isdisjoint({*PRIVILEGED, *writers})


def test_apply_is_refused_without_root() -> None:
    if UID == 0:
        pytest.skip("needs an ordinary account")
    # Both scripts check this before their first change, on every platform.
    for script in ("install.sh", "uninstall.sh"):
        text = (DEPLOY / script).read_text()
        assert "[ \"$(id -u)\" = 0 ] || die '--apply must run as root, use sudo'" in text


def test_scripts_never_download_or_enable_funnel() -> None:
    install = (DEPLOY / "install.sh").read_text()
    assert "--no-index" in install and "--require-hashes" in install
    assert (
        re.findall(r"https?://(?!kids-harness\.example\.invalid|127\.0\.0\.1|\[|<)\S+", install)
        == []
    )
    for path in SCRIPTS:
        for line in path.read_text().splitlines():
            code = line.strip()
            if "funnel --https=443" in code and not code.startswith(("#", "say", "printf")):
                assert " off" in code or path.name == "funnel-kill-drill.sh", (path.name, code)


# From here on the drill closes what it opened.
SHUTDOWN = "\nstart_shutdown\nclosed || die"


def test_drill_disarms_before_it_opens() -> None:
    text = (DEPLOY / "funnel-kill-drill.sh").read_text()
    opening = text.index('"$TAILSCALE" funnel --https=443 "$TARGET"')
    assert text.index('exit 0\nfi\n\n[ "$(uname') < text.index("trap finish EXIT") < opening
    assert text.index("must answer 503") < opening and "LIMIT=10\n" in text
    # Staged test 4 runs while the edge still answers 503 to everybody.
    assert opening < text.index("only_entry || die") < text.index(SHUTDOWN)
    assert text.index("\nleft() {") < text.index("trap finish EXIT")


def test_drill_never_claims_external_closure() -> None:
    script = DEPLOY / "funnel-kill-drill.sh"
    plan = subprocess.run(["/bin/bash", str(script)], capture_output=True, text=True).stdout
    assert "External closure stays UNVERIFIED" in plan and "NOT READY" in plan
    text = script.read_text()
    assert EXTERNAL in text and "'LOCAL PASS: " in text
    assert re.search(r"(?<!LOCAL )PASS:|publicly unreachable|closure verified", text) is None


H = "h.example"
SESSION = json.dumps(foreground(funnel(H)), indent=2)


@pytest.mark.parametrize(
    "status, code, single",
    [
        (SESSION, 0, True),
        # A failed command proves nothing, however good its output looks.
        (SESSION, 1, False),
        (SESSION, 124, False),
        ("", 0, False),
        ("No serve config\n", 0, False),
        ("https://h.example (Funnel on)\n", 0, False),
        (SESSION[:-1], 0, False),
        ("{}", 0, False),
        ("[]", 0, False),
        *(
            (json.dumps(status), 0, False)
            for status in [
                # The drill runs in the foreground, so a background mapping is not its own.
                funnel(H),
                funnel(H, 8443) | foreground(funnel(H)),
                foreground(),
                foreground(funnel(H), funnel(H)),
                foreground(funnel(H), funnel(H, 8443)),
                foreground(funnel(H, 8443)),
                foreground(funnel("other.example")),
                foreground(funnel(H)) | {"Services": {}},
                foreground(funnel(H, Services={})),
                {"Foreground": [funnel(H)]},
                # Tailnet only.
                foreground({key: funnel(H)[key] for key in ("TCP", "Web")}),
                foreground(funnel(H, AllowFunnel={"h.example:443": False})),
                foreground(funnel(H, AllowFunnel={"h.example:443": 1})),
                foreground(funnel(H, TCP={"443": {"HTTPS": 1}})),
                foreground(
                    funnel(H, Web=web({"/": {"Proxy": "http://127.0.0.1:8080"}}, f"{H}:443"))
                ),
                foreground(funnel(H, Web=web({"/": EDGE, "/admin": EDGE}, f"{H}:443"))),
            ]
        ),
    ],
)
def test_drill_requires_exactly_one_entry(
    tmp_path: Path, status: str, code: int, single: bool
) -> None:
    (tmp_path / "status").write_text(status)
    stub = tmp_path / "stub"
    stub.write_text(
        f"#!/bin/sh\n[ \"$*\" = 'funnel status --json' ] || exit 9\n"
        f"cat '{tmp_path}/status'\nexit {code}\n"
    )
    stub.chmod(0o755)
    # Like the drill itself, without -e, which would hide an ignored exit status here.
    script = f"set +e\nTAILSCALE='{stub}' HOST={H} TARGET=http://127.0.0.1:8443\nonly_entry"
    result = lifted("limited only_entry", script, source="funnel-kill-drill.sh")
    assert (result.returncode == 0) is single


LIMIT = 4
UNMAPPED = "echo 'No serve config'"


@pytest.fixture
def drill(tmp_path: Path) -> Any:
    """The closing half of the drill with stubbed commands and LIMIT seconds to finish."""
    calls = tmp_path / "calls"

    def run(
        call: str,
        off: str = ":",
        status: str = UNMAPPED,
        curl: str = DEAD,
        final: str = "printf 503",
    ) -> Any:
        calls.write_text("")
        for name, action in [
            ("tailscale", f'if [ "$2" = status ]; then {status}; else {off}; fi'),
            ("curl", f'case "$*" in *h.example*) {curl} ;; *) {final} ;; esac'),
        ]:
            log = f"echo \"$(date +%s) {name} $*\" >>'{calls}'"
            (tmp_path / name).write_text(f"#!/bin/sh\n{log}\n{action}\n")
            (tmp_path / name).chmod(0o755)
        script = f"""set +e
            PATH='{tmp_path}':$PATH TAILSCALE='{tmp_path}/tailscale' TARGET=http://127.0.0.1:1
            HOST=h.example address=192.0.2.1 session='' deadline='' proven=0 LIMIT={LIMIT}
            die() {{ printf '%s\\n' "$*" >&2; exit 1; }}
            {call}"""
        names = "limited code mapped start_shutdown left funnel_off finish unreachable closed"
        start, clock = time.monotonic(), int(time.time())
        result = lifted(names, script, source="funnel-kill-drill.sh")
        # One budget for everything: the shutdown, its checks and the cleanup on exit.
        assert time.monotonic() - start < LIMIT + 1.5
        log = [line.split(" ", 1) for line in calls.read_text().splitlines()]
        assert all(int(second) <= clock + LIMIT for second, _ in log)
        return result, [line for _, line in log]

    return run


ON = "echo 'https://h.example (Funnel on)'"
DEAD = "printf 000; exit 7"
OFF = "tailscale funnel --https=443 off"


@pytest.mark.parametrize(
    "stubs, proven",
    [
        ({}, True),
        # "off" may fail when the ended session took the mapping along.
        (dict(off="exit 1"), True),
        (dict(off="exit 1", status=ON), False),
        (dict(off=STALL), False),
        (dict(status=STALL), False),
        (dict(status=ON), False),
        (dict(status=":"), False),
        (dict(status="echo unknown"), False),
        # Output without a mapping counts only if the command succeeded.
        (dict(status="echo 'No serve config'; exit 1"), False),
        (dict(status="echo 'No serve config'; exit 124"), False),
        (dict(curl="printf 503"), False),
        (dict(curl=STALL), False),
        # A probe that was killed or never ran proves nothing, whatever it printed.
        (dict(curl=f"printf 000; {STALL}"), False),
        (dict(curl="printf 000; exit 127"), False),
        (dict(final=STALL), False),
        (dict(final=f"printf 503; {STALL}"), False),
        (dict(final="printf 503; exit 1"), False),
        (dict(final="printf 200"), False),
    ],
)
def test_drill_passes_only_with_a_closure_proven_before_the_deadline(
    drill: Any, stubs: dict[str, str], proven: bool
) -> None:
    text = (DEPLOY / "funnel-kill-drill.sh").read_text()
    result, calls = drill("trap finish EXIT" + text[text.index(SHUTDOWN) :], **stubs)
    assert (result.returncode == 0) is proven, result.stderr
    assert ("LOCAL PASS" in result.stdout) is proven
    if stubs.get("off") == STALL:
        assert "timed out, closure is UNVERIFIED" in result.stderr
    # After a proven closure there is nothing left to clean up or to warn about.
    closed = proven or "final" in stubs
    assert ("FUNNEL MAY STILL BE ON" in result.stderr) is not closed
    assert not closed or calls.count(OFF) == 1


@pytest.mark.parametrize(
    "answer, accepted",
    [
        ("printf 503", True),
        ("printf 503; exit 1", False),
        ("printf 503; exit 124", False),
        ("printf 200", False),
    ],
)
def test_drill_opens_only_on_completed_probes(drill: Any, answer: str, accepted: bool) -> None:
    text = (DEPLOY / "funnel-kill-drill.sh").read_text()
    edge = text[text.index("\nmapped 3 && die") : text.index("\nsession='' deadline=''")]
    assert (drill(edge, final=answer)[0].returncode == 0) is accepted
    public = text[text.index("\naddress='' answer=''") : text.index("\nonly_entry || die")]
    # The first pause uses up the 60 seconds.
    stubs = "session=$$; public_address() { echo 192.0.2.1; }; sleep() { SECONDS=$end; }"
    assert (drill(stubs + public, curl=answer)[0].returncode == 0) is accepted


@pytest.mark.parametrize(
    "stubs, clean",
    [
        ({}, True),
        (dict(off=STALL), False),
        (dict(status=STALL), False),
        (dict(status=ON), False),
        (dict(status="exit 1"), False),
    ],
)
def test_drill_cleanup_after_an_early_exit(drill: Any, stubs: dict[str, str], clean: bool) -> None:
    result, calls = drill("(exit 3); finish", **stubs)
    # Cleaning up never turns a failure into a success.
    assert result.returncode == (3 if clean else 1) and calls[0] == OFF
    assert ("FUNNEL MAY STILL BE ON" in result.stderr) is not clean


def test_drill_cleanup_never_gets_a_second_deadline(drill: Any) -> None:
    result, calls = drill("deadline=$SECONDS; (exit 3); finish")
    assert result.returncode == 1 and "FUNNEL MAY STILL BE ON" in result.stderr and calls == []
    result, calls = drill("deadline=$SECONDS proven=1; (exit 3); finish")
    assert result.returncode == 3 and result.stderr == "" and calls == []


def test_every_funnel_command_has_a_limit() -> None:
    drill, helper = (DEPLOY / "funnel-kill-drill.sh").read_text(), HELPER.read_text()
    calls = [
        line for text in (drill, helper) for line in text.splitlines() if '"$TAILSCALE" f' in line
    ]
    # Only the foreground session that keeps Funnel open runs without one.
    unlimited = [
        line
        for line in calls
        if not re.search(r"(limited|bounded) (\S+|\"\$\(left [23]\)\") \"\$TAILSCALE", line)
    ]
    assert len(calls) == 7 and unlimited == [
        '"$TAILSCALE" funnel --https=443 "$TARGET" >/dev/null 2>&1 &'
    ]
    body = re.compile(r"^limited\(\) \{.*?^\}$", re.M | re.S)
    assert body.findall(drill) == body.findall(helper) != []
    lock = re.compile(r"^lock\(\) \{.*?^\}$", re.M | re.S)
    assert lock.findall((DEPLOY / "uninstall.sh").read_text()) == lock.findall(helper) != []


# Kill-switch helper, run as the test account with stubbed system commands


class Box:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.base = root / "base"
        self.control = self.base / "control"
        self.control.mkdir(parents=True)
        self.bin = root / "bin"
        self.bin.mkdir()
        self.calls = root / "calls"
        self.calls.write_text("")
        self.opt = root / "opt"
        (self.opt / "config").mkdir(parents=True)
        self.pins = self.opt / "config/pins.conf"
        self.pins.write_text(f"OWNER_UID={OWNER}\nBOT_UID={BOT}\nBROKER_UID={BROKER}\n")
        self.sudoers = root / "sudoers"
        shutil.copyfile(DEPLOY / "helper/sudoers.kids-harness", self.sudoers)
        self.sudoers.chmod(0o440)
        for name in ("launchctl", "lsof", "logger"):
            self.stub(name, "exit 1" if name == "lsof" else "exit 0")
        self.stub("tailscale", UNMAPPED)
        for path in (self.base, self.control):
            path.chmod(0o755)
        self.pins.chmod(0o600)
        self.write("STATE", "kids-harness-control v1\n")
        self.write("CLOSED", "CLOSED\n")
        text = HELPER.read_text()
        for old, new in [
            ("PATH=/usr/bin:", f"PATH={self.bin}:/usr/bin:"),
            ("ROOT_UID=0\n", f"ROOT_UID={UID}\n"),
            ("ROOT=/opt/kids-harness\n", f"ROOT='{self.opt}'\n"),
            ("SUDOERS=/etc/sudoers.d/kids-harness\n", f"SUDOERS='{self.sudoers}'\n"),
            ("BASE='/Library/Application Support/KidsHarness'\n", f"BASE='{self.base}'\n"),
            ("ADOPT_SECONDS=10\n", "ADOPT_SECONDS=2\n"),
            (
                "TAILSCALE=/Applications/Tailscale.app/Contents/MacOS/Tailscale\n",
                f"TAILSCALE='{self.bin}/tailscale'\n",
            ),
        ]:
            assert text.count(old) == 1, old
            text = text.replace(old, new)
        self.script = root / "helper"
        self.script.write_text(text)

    def stub(self, name: str, action: str) -> None:
        path = self.bin / name
        path.write_text(f'#!/bin/sh\necho "{name} $*" >>"{self.calls}"\n{action}\n')
        path.chmod(0o755)

    def write(self, name: str, text: str) -> None:
        (self.control / name).write_text(text)
        (self.control / name).chmod(0o644)

    def run(
        self, *command: str, uid: object = OWNER, **extra: str
    ) -> subprocess.CompletedProcess[str]:
        env = {"PATH": os.environ["PATH"]} | extra
        if uid is not None:
            env["SUDO_UID"] = str(uid)
        return subprocess.run(
            ["/bin/bash", "-p", str(self.script), *command],
            env=env,
            capture_output=True,
            text=True,
            timeout=20,
        )

    def ok(self, command: str, uid: int = OWNER) -> str:
        result = self.run(command, uid=uid)
        assert result.returncode == 0, result.stderr
        return result.stdout

    def arm(self, mode: str = "staging") -> None:
        """The state after a successful ARM command, without a watchdog process."""
        now = int(time.time())
        window = f"persistent {now}\n" if mode == "persistent" else f"{now + 1800} {mode}\n"
        self.write("WINDOW", window)

    def release(self) -> None:
        """Every file that the staged tests vouch for."""
        for name in (
            "config/live.json",
            "config/jwks.json",
            "keycloak/.archive-sha256",
            "keycloak/conf/keycloak.conf",
            "app/dontpanic_orchestrate/muse_broker/live.py",
        ):
            path = self.opt / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(name)

    @contextmanager
    def watched(self, mapped: Any = lambda: False) -> Iterator[None]:
        """Run the real watchdog logic against the real helper."""

        def expire() -> None:
            result = self.run("EXPIRE", uid=None)
            if result.returncode:
                raise OSError(result.stderr)

        dog = FunnelWatchdog(
            self.control, self.pins, owner_uid=UID, mapped=mapped, background=mapped, expire=expire
        )
        done = threading.Event()

        def loop() -> None:
            while not done.is_set():
                dog.tick()
                done.wait(0.02)

        thread = threading.Thread(target=loop)
        thread.start()
        try:
            yield
        finally:
            done.set()
            thread.join(10)

    @property
    def names(self) -> set[str]:
        return set(os.listdir(self.control))

    @property
    def stops(self) -> dict[str, str]:
        return ControlDirectory(self.control, UID).snapshot().stops

    @property
    def label(self) -> str:
        return ControlDirectory(self.control, UID).snapshot().label


@pytest.fixture
def box(tmp_path: Path) -> Box:
    return Box(tmp_path)


@pytest.mark.parametrize("uid", [BOT, BROKER, OWNER])
def test_helper_stop_and_restore_cycle(box: Box, uid: int) -> None:
    assert box.label == "CLOSED"
    # Reopening needs an armed window first.
    result = box.run("REOPEN")
    assert result.returncode == 1 and "arm a window" in result.stderr and box.label == "CLOSED"
    box.arm()
    box.ok("REOPEN")
    assert box.label == "OPEN"
    lines = box.ok("STATUS", uid).splitlines()
    assert lines[:2] == ["control: OPEN", "last reopened: 0 min ago"]
    assert re.fullmatch(r"armed window: staging, 1(800|7\d\d) s left", lines[2])
    assert lines[3] == "public window: NOT READY"
    box.ok("DISABLE-user-a", uid)
    box.ok("KILL", uid)
    snapshot = ControlDirectory(box.control, UID).snapshot()
    assert (snapshot.label, snapshot.disabled) == ("KILL", (A,))
    status = box.ok("STATUS", uid)
    assert "control: KILL" in status and "user-a: disabled" in status
    assert box.run("REOPEN").returncode == 1 and box.label == "KILL"
    box.ok("CLEAR")
    # Clearing the marker keeps the stop, and keeps the disabled user.
    assert box.label == "CLOSED" and "DISABLE-user-a" in box.names
    box.ok("REOPEN")
    assert box.label == "OPEN"
    box.ok("CLEAR-user-a")
    # The generations outlive their markers, so that no broker can miss a stop.
    assert box.names == {"STATE", "OPENED", "WINDOW", "REVOKE-all", "REVOKE-user-a"}


def test_every_stop_and_every_lift_is_a_new_generation(box: Box) -> None:
    seen = [box.stops]
    assert seen == [{}]
    for command, scope in [
        ("DISABLE-user-a", A),
        ("DISABLE-user-a", A),
        ("DISABLE-user-b", B),
        ("KILL", "all"),
        ("LOCKDOWN", "all"),
        ("KILL", "all"),
        ("CLEAR-user-a", A),
        ("CLEAR-user-b", B),
    ]:
        box.ok(command, OWNER if command in RESTORES else BOT)
        now = box.stops
        assert now.keys() == seen[-1].keys() | {scope}
        assert {s for s in now if now[s] != seen[-1].get(s)} == {scope}
        seen.append(now)
    # CLEAR lifts nothing yet, the harness stays closed until REOPEN.
    for command in ("CLEAR", "STATUS"):
        box.ok(command)
        assert box.stops == seen[-1]
    box.arm()
    box.ok("REOPEN")
    assert {s for s in box.stops if box.stops[s] != seen[-1][s]} == {"all"}


def reopened(box: Box) -> tuple[live_tests.Rig, list[int]]:
    """A broker rig on the control directory of the real helper, and its sign-in clock."""
    (box.root / "rig").mkdir()
    rig = live_tests.Rig(box.root / "rig")
    rig.control, rig.data["control_dir"] = box.control, str(box.control)
    rig.now = time.time() + 60
    rig.arm(int(rig.now) + 600)
    now = [5000]
    rig.auth_clock = lambda: now[0]
    box.ok("REOPEN")
    return rig, now


@pytest.mark.parametrize(
    "stop, lifts, denied",
    [
        ("DISABLE-user-a", ["CLEAR-user-a"], 403),
        ("KILL", ["CLEAR", "REOPEN"], 503),
        ("LOCKDOWN", ["CLEAR", "REOPEN"], 503),
    ],
)
def test_no_lift_restores_a_session_whose_revocation_failed(
    box: Box, stop: str, lifts: list[str], denied: int
) -> None:
    rig, now = reopened(box)
    app = live_tests.broker(rig)

    def ping(sid: str = "one", auth_time: int = 5001) -> int:
        return live_tests.call(app, rig, live_tests.rpc("ping"), sid=sid, auth_time=auth_time)[0]

    app.sync()
    now[0] = 5002
    assert ping() == 200
    box.stub("mv", 'case "$*" in *REVOKE*) exit 1 ;; esac; exec /bin/mv "$@"')
    result = box.run(stop)
    assert result.returncode == 1 and "could not write REVOKE" in result.stderr
    assert ping() == denied
    # As long as the revocation cannot be recorded, the denial cannot be lifted either.
    assert [box.run(command).returncode for command in lifts][-1] == 1
    assert ping() == denied
    (box.bin / "mv").unlink()
    now[0] = 5010
    for command in lifts:
        box.ok(command)
    assert ping() == 401
    now[0] = 5020
    assert ping("fresh", 5015) == 200


@pytest.mark.parametrize("followed", [False, True])
@pytest.mark.parametrize(
    "stop, during, expected, revoked",
    [
        # Disabled without a recorded generation, so that only the marker denies until the lift.
        ("DISABLE-user-a", ["CLEAR-user-a"], [200, 403, 401, 401], [(A, 2, "disabled")]),
        (
            None,
            ["KILL", "CLEAR", "REOPEN"],
            [200, 401, 401],
            [(A, 2, "kill"), (B, 2, "kill")],
        ),
        (
            None,
            ["LOCKDOWN", "CLEAR", "REOPEN"],
            [200, 401, 401],
            [(A, 2, "kill"), (B, 2, "kill")],
        ),
        # Not lifted, or without a window at the end of the introspection.
        (None, ["KILL", "CLEAR"], [200, 503, 503], [(A, 2, "kill"), (B, 2, "kill")]),
        (None, ["EXPIRE"], [200, 503, 503], [(A, 2, "kill"), (B, 2, "kill")]),
    ],
)
def test_no_lift_during_introspection_admits_a_stale_session(
    box: Box,
    monkeypatch: Any,
    stop: str | None,
    during: list[str],
    expected: list[int],
    revoked: list[tuple[str, int, str]],
    followed: bool,
) -> None:
    rig, now = reopened(box)
    barrier = threading.Barrier(2)
    paused = threading.Event()
    introspect = rig.introspection

    def introspection(*call: Any) -> Any:
        if paused.is_set():
            barrier.wait(30)
            barrier.wait(30)
        return introspect(*call)

    monkeypatch.setattr(rig, "introspection", introspection)
    app = live_tests.broker(rig)
    authenticate = app._authenticate

    def authenticated(token: str) -> Any:
        user = authenticate(token)
        if followed and paused.is_set():
            # The follower gets there first, so this request finds nothing new to revoke.
            app.sync()
        return user

    app._authenticate = authenticated
    dispatch = Mock(wraps=live._mcp)
    monkeypatch.setattr(live, "_mcp", dispatch)

    def ping(sid: str = "one", auth_time: int = 5001) -> int:
        return live_tests.call(app, rig, live_tests.rpc("ping"), sid=sid, auth_time=auth_time)[0]

    app.sync()
    before = live_tests.revocations(app)
    now[0] = 5002
    statuses = [ping()]
    if stop:
        box.stub("mv", 'case "$*" in *REVOKE*) exit 1 ;; esac; exec /bin/mv "$@"')
        assert box.run(stop).returncode == 1
        (box.bin / "mv").unlink()
        statuses.append(ping())
    paused.set()
    with ThreadPoolExecutor(1) as pool:
        request = pool.submit(ping)
        barrier.wait(30)
        for command in during:
            result = box.run(command, uid=None if command == "EXPIRE" else OWNER)
            assert result.returncode == 0, result.stderr
        assert live_tests.revocations(app) == before
        barrier.wait(30)
        statuses.append(request.result(30))
    paused.clear()
    statuses.append(ping())
    assert statuses == expected and dispatch.call_count == 1
    assert sorted(set(live_tests.revocations(app)) - set(before)) == revoked
    if statuses[-1] == 401:
        now[0] = 5020
        assert ping("fresh", 5015) == 200


def test_reopen_cannot_extend_a_window(box: Box) -> None:
    box.arm()
    box.ok("REOPEN")
    box.write("OPENED", "1000\n")
    result = box.run("REOPEN")
    assert result.returncode == 1 and "already open" in result.stderr
    assert ControlDirectory(box.control, UID).snapshot().opened == 1000


@pytest.mark.parametrize("uid", [WORKER, 9005, 0, 501, "", "9001 ", "-1", "9001\n9001", None])
@pytest.mark.parametrize("command", ["STATUS", "KILL", "REOPEN"])
def test_helper_refuses_other_callers(box: Box, uid: object, command: str) -> None:
    before = box.names
    assert box.run(command, uid=uid).returncode == 1
    assert box.names == before


@pytest.mark.parametrize("uid", [BOT, BROKER])
@pytest.mark.parametrize("command", RESTORES + WINDOWS)
def test_only_the_owner_restores(box: Box, uid: int, command: str) -> None:
    box.ok("KILL")
    result = box.run(command, uid=uid)
    assert result.returncode == 1 and "only the owner" in result.stderr
    assert box.label == "KILL"


@pytest.mark.parametrize(
    "command",
    [
        [],
        ["KILL", "KILL"],
        ["kill"],
        ["DISABLE-unknown-user"],
        ["CLEAR-../STATE"],
        ["KILL\n"],
        ["-h"],
        ["ARM"],
        # Reserved for the watchdog, which does not come through sudo.
        ["EXPIRE"],
    ],
)
def test_helper_accepts_fixed_commands_only(box: Box, command: list[str]) -> None:
    before = box.names
    assert box.run(*command).returncode == 1
    assert box.names == before


def test_helper_needs_trusted_pins_and_directory(box: Box) -> None:
    for text in ("", f"OWNER_UID={OWNER}\n", box.pins.read_text() + f"OWNER_UID={WORKER}\n"):
        original = box.pins.read_text()
        box.pins.write_text(text)
        assert box.run("DISABLE-user-a").returncode == 1
        box.pins.write_text(original)
    box.pins.chmod(0o666)
    assert box.run("DISABLE-user-a").returncode == 1
    box.pins.chmod(0o600)
    box.control.chmod(0o777)
    assert box.run("KILL").returncode == 1
    box.control.chmod(0o755)
    box.ok("KILL")


def test_reopen_needs_wellformed_state(box: Box) -> None:
    for name, text in [("STATE", "other\n"), ("UNKNOWN", "x\n")]:
        box.write(name, text)
        assert box.run("REOPEN").returncode == 1
        status = box.run("STATUS")
        assert status.returncode == 1 and "control: INVALID" in status.stdout
        # A stop still works, because more denial is always safe.
        box.ok("KILL")
        box.ok("CLEAR")
        box.write("STATE", "kids-harness-control v1\n")
    (box.control / "UNKNOWN").unlink()
    box.arm()
    box.ok("REOPEN")


def test_lockdown_reports_local_and_external_closure_apart(box: Box) -> None:
    result = box.run("LOCKDOWN", uid=BOT)
    assert result.returncode == 0 and "local closure: confirmed in" in result.stdout
    # This Mac cannot prove what the outside sees, however well the local checks went.
    assert EXTERNAL in result.stdout and "cellular" in result.stdout
    assert "closure verified" not in result.stdout.lower() + HELPER.read_text().lower()
    assert box.label == "LOCKDOWN"
    calls = box.calls.read_text()
    assert "tailscale funnel --https=443 off" in calls and "reset" not in calls
    for name in ("edge", "broker", "keycloak"):
        assert f"launchctl bootout system/{LABEL}{name}" in calls
    # The watchdog keeps guarding the deadline.
    assert f"bootout system/{LABEL}watchdog" not in calls


FOREGROUND = """case "$2" in
status) if [ -e "$0.reset" ]; then echo 'No serve config'; else echo 'https://x (Funnel on)'; fi ;;
reset) : >"$0.reset" ;;
*) exit 1 ;;
esac"""


def test_lockdown_resets_a_mapping_that_off_leaves_behind(box: Box) -> None:
    box.stub("tailscale", FOREGROUND)
    assert "local closure: confirmed" in box.ok("LOCKDOWN")
    calls = [line for line in box.calls.read_text().splitlines() if "tailscale" in line]
    assert [line.split()[2] for line in calls] == ["--https=443", "status", "reset", "status"]


@pytest.mark.parametrize("inherited", [{}, {"SHLVL": "7"}], ids=["unset", "nested"])
@pytest.mark.parametrize("command", ["EXPIRE", "DISARM", "LOCKDOWN"])
def test_every_tailscale_call_gets_shlvl(box: Box, command: str, inherited: dict[str, str]) -> None:
    # Not a shell stub, because bash sets and raises SHLVL itself. Its silence is no proof of
    # closure, so the helper goes through all of its Tailscale commands.
    stub = box.bin / "tailscale"
    stub.write_text(
        "#!/usr/bin/perl\n"
        'open my $log, ">>", "$0.log"; print $log $ENV{SHLVL} // "unset", " $ARGV[1]\\n";\n'
    )
    stub.chmod(0o755)
    result = box.run(command, uid=None if command == "EXPIRE" else OWNER, **inherited)
    assert result.returncode == 1
    calls = (box.bin / "tailscale.log").read_text().splitlines()
    assert calls == ["1 --https=443", "1 status", "1 reset", "1 status"]


def test_lockdown_closes_even_if_the_marker_cannot_be_written(box: Box) -> None:
    box.stub("mktemp", "exit 1")
    result = box.run("LOCKDOWN")
    assert result.returncode == 1 and "could not write" in result.stderr
    assert "LOCKDOWN recorded" not in result.stdout
    assert "local closure: confirmed" in result.stdout
    assert "tailscale funnel --https=443 off" in box.calls.read_text()


@pytest.mark.parametrize(
    "name, action, reason",
    [
        ("lsof", "exit 0", "port-8443"),
        # Only exit 1 without a word means that nobody listens.
        ("lsof", "echo 'lsof: no pwd entry' >&2; exit 1", "port-8443"),
        ("lsof", "exit 2", "port-8791"),
        ("lsof", f'case "$*" in *8080*) {STALL} ;; esac; exit 1', "port-8080"),
        ("launchctl", 'case "$*" in *broker) exit 5 ;; esac', "service-broker"),
        # launchd still knows the service, so the failure was real.
        ("launchctl", "[ $1 = print ]", "service-edge service-broker service-keycloak"),
        ("tailscale", f'if [ "$2" = status ]; then {STALL}; fi', "funnel"),
        ("tailscale", "[ \"$2\" != status ] || echo 'https://x (Funnel on)'", "funnel"),
        ("tailscale", "exit 1", "funnel"),
        ("tailscale", "exit 0", "funnel"),
        ("tailscale", "echo unknown", "funnel"),
    ],
)
def test_lockdown_never_claims_an_unproven_closure(
    box: Box, name: str, action: str, reason: str
) -> None:
    box.stub(name, action)
    result = box.run("LOCKDOWN")
    assert result.returncode == 1 and "local closure: NOT CONFIRMED" in result.stderr
    assert reason in result.stderr and "local closure: confirmed" not in result.stdout
    assert EXTERNAL in result.stdout
    assert box.label == "LOCKDOWN"


def test_lockdown_accepts_services_that_were_already_stopped(box: Box) -> None:
    box.stub("launchctl", "[ $1 = print ] && exit 113; exit 3")
    assert "local closure: confirmed" in box.ok("LOCKDOWN")


def test_lockdown_reports_a_closure_that_took_too_long(box: Box) -> None:
    checked = box.root / "checked"
    box.stub("lsof", f": >'{checked}'; exit 1")
    box.stub("date", f"[ -e '{checked}' ] && echo 1010 || echo 1000")
    result = box.run("LOCKDOWN")
    assert result.returncode == 1 and "LOCKDOWN recorded" in result.stdout
    assert "local closure: NOT CONFIRMED after 10 s: too slow" in result.stderr


def test_stalled_marker_write_never_holds_up_the_shutdown(box: Box) -> None:
    box.stub("tailscale", FOREGROUND)
    # The write waits for the whole shutdown, and then fails. Without the shutdown it gives up.
    box.stub(
        "mv",
        f"""for try in $(seq 120); do
    [ "$(grep -cE 'funnel reset|launchctl bootout' '{box.calls}')" = 4 ] && break; sleep 0.1
done
[ "$try" = 120 ] || : >'{box.root}/shut'; exit 1""",
    )
    result = box.run("LOCKDOWN")
    assert (box.root / "shut").exists()
    assert result.returncode == 1 and "LOCKDOWN persistence NOT CONFIRMED" in result.stderr
    assert "local closure: confirmed" in result.stdout and EXTERNAL in result.stdout


def test_stop_recorded_after_the_deadline_is_not_confirmed(box: Box) -> None:
    box.stub("mv", 'case "$3" in */CLOSED) sleep 9.5;; esac; exec /bin/mv "$@"')
    started = time.monotonic()
    result = box.run("LOCKDOWN")
    # Nothing but the write itself takes longer than the deadline.
    assert time.monotonic() - started < 11
    assert result.returncode == 1 and "LOCKDOWN persistence NOT CONFIRMED" in result.stderr
    assert "local closure: confirmed" in result.stdout and box.label == "LOCKDOWN"


def test_deadline_limits_the_checks_but_never_the_shutdown(box: Box) -> None:
    script = box.script.read_text()
    assert script.count("deadline=$((SECONDS + 9))") == 1
    box.script.write_text(script.replace("SECONDS + 9", "SECONDS - 1"))
    # Each step needs more time than any remainder of the deadline would leave it.
    for name in ("tailscale", "launchctl"):
        box.stub(name, f'sleep 1; echo "$*" >>"{box.root}/finished"')
    result = box.run("LOCKDOWN")
    assert result.returncode == 1 and "local closure: NOT CONFIRMED" in result.stderr
    assert sorted((box.root / "finished").read_text().splitlines()) == [
        *(f"bootout system/{LABEL}{name}" for name in ("broker", "edge", "keycloak")),
        "funnel --https=443 off",
        "funnel reset",
    ]


# Windows: the real helper together with the real watchdog logic


def test_window_from_arming_to_the_deadline(box: Box) -> None:
    with box.watched():
        box.ok("ARM-STAGING")
        window = ControlDirectory(box.control, UID).snapshot().window
        assert window is not None and not window.public
        assert 1790 < window.deadline - time.time() <= 1800
        # The deadline survives a stop and a reopening, and cannot be armed again.
        box.ok("REOPEN")
        box.ok("KILL", BOT)
        box.ok("CLEAR")
        box.ok("REOPEN")
        box.ok("KILL", BOT)
        assert "armed" in box.run("ARM-STAGING").stderr
        assert ControlDirectory(box.control, UID).snapshot().window == window
    # The next process does not know this window and ends it.
    box.ok("CLEAR")
    box.ok("REOPEN")
    before = box.stops
    with box.watched():
        wait_until(lambda: "WINDOW" not in box.names and "HEARTBEAT" not in box.names)
    assert box.label == "KILL" and box.stops != before
    assert "tailscale funnel --https=443 off" in box.calls.read_text()


def wait_until(condition: Any) -> None:
    end = time.monotonic() + 10
    while not condition() and time.monotonic() < end:
        time.sleep(0.02)
    assert condition()


def test_window_needs_a_running_watchdog(box: Box) -> None:
    result = box.run("ARM-STAGING")
    assert result.returncode == 1 and "watchdog did not take over" in result.stderr
    assert box.names == {"STATE", "CLOSED"}


def test_staging_ends_as_soon_as_funnel_is_on(box: Box) -> None:
    public = threading.Event()
    with box.watched(mapped=public.is_set):
        box.ok("ARM-STAGING")
        box.ok("REOPEN")
        public.set()
        wait_until(lambda: box.names == {"STATE", "CLOSED", "OPENED", "KILL", "REVOKE-all"})


def test_disarm_ends_a_window_early(box: Box) -> None:
    with box.watched():
        box.ok("ARM-STAGING")
        box.ok("REOPEN")
        assert EXTERNAL in box.ok("DISARM")
        assert box.label == "KILL" and "WINDOW" not in box.names
        wait_until(lambda: "HEARTBEAT" not in box.names)
        box.ok("ARM-STAGING")


# Persistent windows. This stub keeps one background mapping, as Tailscale does across reboots.
BACKGROUND = """on="$0.on"
case "$2 $3" in
'status '*) if [ -e "$on" ]; then
    printf '\\n# Funnel on:\\n#     - https://h.example\\n\\n'
    printf 'https://h.example (Funnel on)\\n|-- / proxy http://127.0.0.1:8443\\n'
    else echo 'No serve config'; fi ;;
'--https=443 off') [ ! -e "$0.stuck" ] && [ -e "$on" ] && rm "$on" ;;
'reset '*) rm -f "$on" ;;
*) exit 9 ;;
esac"""
LEFT = {"STATE", "CLOSED", "OPENED", "KILL", "REVOKE-all"}


class Persistent:
    def __init__(self, box: Box) -> None:
        self.box = box
        self.funnel = box.bin / "tailscale.on"
        box.stub("tailscale", BACKGROUND)
        box.release()
        box.ok("STAGED-PASS")

    def watched(self) -> Any:
        """A new watchdog process. Leaving it is like a crash or a reboot."""
        return self.box.watched(mapped=self.funnel.exists)

    def open(self) -> Window:
        self.box.ok("ARM-PERSISTENT")
        self.funnel.touch()
        self.box.ok("REOPEN")
        wait_until(lambda: self.admitted)
        return self.window

    @property
    def window(self) -> Window:
        window = ControlDirectory(self.box.control, UID).snapshot().window
        assert window is not None and window.persistent and window.public
        return window

    @property
    def admitted(self) -> bool:
        """What the edge decides, with the clock of this moment."""
        store = ControlDirectory(self.box.control, UID)
        state = store.snapshot()
        try:
            ExposureWindow(store, time.time, 30).check(state=state)
        except live.Denied:
            return False
        return not state.pending

    @property
    def status(self) -> str:
        (line,) = [s for s in self.box.ok("STATUS").splitlines() if s.startswith("armed window: ")]
        return line.removeprefix("armed window: ")


@pytest.fixture
def persistent(box: Box) -> Persistent:
    return Persistent(box)


def test_persistent_window_goes_on_after_a_restart(box: Box, persistent: Persistent) -> None:
    with persistent.watched():
        window = persistent.open()
        assert persistent.status == "persistent, no deadline"
        again = box.run("ARM-PERSISTENT")
        assert again.returncode == 1 and "starts closed" in again.stderr
    beat = (box.control / "HEARTBEAT").read_text()
    # The machine was off for a while.
    box.write("HEARTBEAT", f"{window.number} {window.number}\n")
    box.write("WINDOW", f"persistent {window.number}\n")
    with persistent.watched():
        wait_until(lambda: (box.control / "HEARTBEAT").read_text() >= beat)
        wait_until(lambda: persistent.admitted)
        assert persistent.window == window and persistent.funnel.exists()
    assert "KILL" not in box.names and "tailscale" not in box.calls.read_text()


@pytest.mark.parametrize("command", ["KILL", "LOCKDOWN"])
def test_stop_outlives_a_reboot_and_keeps_the_persistent_window(
    box: Box, persistent: Persistent, command: str
) -> None:
    with persistent.watched():
        window = persistent.open()
        box.ok(command, BOT)
        assert not persistent.admitted
    # KILL leaves Funnel alone, as in a timed window. LOCKDOWN ends the background mapping.
    assert persistent.funnel.exists() is (command == "KILL")
    with persistent.watched():
        time.sleep(0.2)
        assert box.label == command and not persistent.admitted
        box.ok("DISABLE-user-a", BOT)
        box.ok("CLEAR")
        assert box.label == "CLOSED" and not persistent.admitted
        persistent.funnel.touch()
        # The owner needs no new window, and the disabled user stays disabled.
        box.ok("REOPEN")
        wait_until(lambda: persistent.admitted)
        assert persistent.window == window and "DISABLE-user-a" in box.names


@pytest.mark.parametrize("command", STOPS)
@pytest.mark.parametrize(
    "fault",
    [
        lambda box, command: fail_sync(box, "file"),
        lambda box, command: fail_sync(box, "directory"),
        # The write reports success, but the record is not there or not what it should be.
        lambda box, command: box.stub(
            "mv", f'case "$3" in */{command}) exit 0;; esac; exec /bin/mv "$@"'
        ),
        lambda box, command: box.stub(
            "mv", f'/bin/mv "$@"; case "$3" in */{command}) : >"$3";; esac'
        ),
        lambda box, command: box.stub("mktemp", "exit 1"),
    ],
    ids=["file", "directory", "lost", "empty", "unwritable"],
)
def test_unconfirmed_stop_is_never_reported_as_recorded(box: Box, command: str, fault: Any) -> None:
    script = box.script.read_text()
    fault(box, command)
    result = box.run(command, uid=BOT)
    assert result.returncode == 1 and "recorded" not in result.stdout
    assert ("persistence NOT CONFIRMED" in result.stderr) or "could not write" in result.stderr
    if command == "LOCKDOWN":
        # Both closures are still attempted and reported on their own.
        assert "LOCKDOWN persistence NOT CONFIRMED" in result.stderr
        assert "local closure: confirmed" in result.stdout and EXTERNAL in result.stdout
        calls = box.calls.read_text()
        assert "tailscale funnel --https=443 off" in calls
        for name in ("edge", "broker", "keycloak"):
            assert f"launchctl bootout system/{LABEL}{name}" in calls
    for name in ("mv", "mktemp"):
        (box.bin / name).unlink(missing_ok=True)
    box.script.write_text(script)
    # A repeat confirms what the first attempt could not.
    assert f"{command} recorded" in box.ok(command, BOT)


def test_stop_is_recorded_only_after_closed_and_its_marker(box: Box) -> None:
    for command in ("KILL", "LOCKDOWN"):
        box.stub("mv", '/bin/mv "$@"; case "$3" in */CLOSED) : >"$3";; esac')
        result = box.run(command)
        assert result.returncode == 1 and "persistence NOT CONFIRMED" in result.stderr
        (box.bin / "mv").unlink()
        assert f"{command} recorded" in box.ok(command)


@pytest.mark.parametrize("command", ["KILL", "LOCKDOWN"])
def test_hanging_drive_does_not_hold_up_the_closure(box: Box, command: str) -> None:
    fail_sync(box, "directory", answer="sleep 60")
    for name in ("tailscale", "launchctl", "lsof"):
        box.stub(name, STALL)
    started = time.monotonic()
    result = box.run(command)
    assert time.monotonic() - started < 10
    assert result.returncode == 1 and "persistence NOT CONFIRMED" in result.stderr
    assert box.label == command
    assert (EXTERNAL in result.stdout) is (command == "LOCKDOWN")
    if command == "LOCKDOWN":
        calls = box.calls.read_text()
        assert "tailscale funnel --https=443 off" in calls and "tailscale funnel reset" in calls
        assert calls.count("launchctl bootout") == 3
        assert "local closure: NOT CONFIRMED" in result.stderr and "port-8080" in result.stderr


@pytest.mark.parametrize("command", ["DISARM", "EXPIRE"])
@pytest.mark.parametrize("stuck", [False, True])
def test_ending_a_persistent_window_ends_the_background_mapping(
    box: Box, persistent: Persistent, command: str, stuck: bool
) -> None:
    if stuck:
        (box.bin / "tailscale.stuck").touch()
    with persistent.watched():
        persistent.open()
        box.calls.write_text("")
        result = box.run(command, uid=None if command == "EXPIRE" else OWNER)
        assert result.returncode == 0, result.stderr
        assert (EXTERNAL in result.stdout) is (command == "DISARM")
        assert not persistent.funnel.exists() and box.label == "KILL"
        wait_until(lambda: box.names == LEFT)
    # Only a mapping that is still there needs the reset, which ends every mapping on this Mac.
    calls = box.calls.read_text()
    assert "tailscale funnel --https=443 off" in calls
    assert not stuck or "tailscale funnel reset" in calls
    # A reboot does not bring it back.
    with persistent.watched():
        time.sleep(0.2)
        assert box.names == LEFT
    assert box.run("REOPEN").returncode == 1


@pytest.mark.parametrize("command", ["DISARM", "EXPIRE"])
def test_restart_at_each_persistent_closure_write(box: Box, command: str) -> None:
    # Freeze the control directory after each atomic replacement or removal. Restart
    # from each prefix separately, as if the remaining writes never happened.
    now = int(time.time())
    box.write("WINDOW", f"persistent {now - 5}\n")
    box.write("OPENED", f"{now - 2}\n")
    box.write("HEARTBEAT", f"{now - 5} {now}\n")
    (box.control / "CLOSED").unlink()
    for op in ("mv", "rm"):
        box.stub(
            op,
            f'/bin/{op} "$@" || exit 1\n'
            "for target do :; done\n"
            f'cp -R "{box.control}" "{box.root}/{op}-${{target##*/}}"',
        )
    result = box.run(command, uid=None if command == "EXPIRE" else OWNER)
    assert result.returncode == 0, result.stderr
    writes = ["mv-WINDOW", "mv-CLOSED", "mv-REVOKE-all", "mv-KILL", "rm-WINDOW"]
    if command == "EXPIRE":
        writes.append("rm-HEARTBEAT")
    for write in writes:
        control = box.root / write
        state = ControlDirectory(control, UID).snapshot()
        assert state.window is None or not state.window.persistent, write
        if write == "mv-WINDOW":
            assert not state.pending and not state.stops
        expired, mapped = Mock(), Mock(return_value=True)
        dog = FunnelWatchdog(
            control, box.pins, owner_uid=UID, mapped=mapped, background=mapped, expire=expired
        )
        dog.tick()
        mapped.assert_not_called()
        assert expired.call_count == int(write != "rm-HEARTBEAT"), write


@pytest.mark.parametrize("can_remove", [True, False])
def test_failed_window_replacement_still_retires_and_attempts_shutdown(
    box: Box, can_remove: bool
) -> None:
    box.arm("persistent")
    box.ok("KILL", BOT)
    stops = box.stops
    box.stub("mv", "exit 1")
    if not can_remove:
        box.stub("rm", "exit 1")
    box.stub("tailscale", "exit 1")
    assert box.run("DISARM").returncode == 1
    state = ControlDirectory(box.control, UID).snapshot()
    assert state.window is None or state.window == Window(1, True)
    assert state.marker == "KILL" and state.stops == stops
    assert "tailscale funnel --https=443 off" in box.calls.read_text()


SYNCS = {
    "file": "$file->sync",
    "directory": '($^O eq "darwin" ? fcntl($directory, 51, 0) : $directory->sync)',
}


def fail_sync(box: Box, kind: str, name: str | None = None, answer: str = "0") -> None:
    """Let the helper's own sync fail, for every record or only when the first one has that name."""
    script = box.script.read_text()
    assert script.count(SYNCS[kind]) == script.count("my $dir = shift;") == 1
    script = script.replace("my $dir = shift;", "my $dir = shift; my $first = $ARGV[0];")
    other = f'($first ne "{name}" && {SYNCS[kind]})'
    box.script.write_text(script.replace(SYNCS[kind], other if name else answer))


def test_helper_reaches_the_drive_and_not_only_its_cache() -> None:
    assert HELPER.read_text().count(SYNCS["directory"]) == 1
    assert getattr(fcntl, "F_FULLFSYNC", 51) == 51


@pytest.mark.parametrize("command", ["DISARM", "EXPIRE"])
@pytest.mark.parametrize("failed_sync", ["file", "directory"])
@pytest.mark.parametrize("both", [False, True])
def test_unconfirmed_retirement_never_skips_shutdown(
    box: Box, command: str, failed_sync: str, both: bool
) -> None:
    box.write("WINDOW", "persistent 1000\n")
    box.write("OPENED", "1002\n")
    box.write("HEARTBEAT", "1000 1004\n")
    (box.control / "CLOSED").unlink()
    # Fail the selected sync on WINDOW alone, or on both independent records.
    fail_sync(box, failed_sync, None if both else "WINDOW")
    # Capture the on-disk fallback just before the stop, even if EXPIRE cleans it up.
    box.stub(
        "mv",
        f'case "$3" in */CLOSED) cp "{box.control}/HEARTBEAT" "{box.root}/before-stop";; esac\n'
        'exec /bin/mv "$@"',
    )
    for _ in range(2 if both else 1):
        result = box.run(command, uid=None if command == "EXPIRE" else OWNER)
        assert result.returncode == int(both), result.stderr
        assert ("not closed yet" in result.stderr) is both
        assert box.label == "KILL" and "all" in box.stops
        assert "tailscale funnel --https=443 off" in box.calls.read_text()
        if both:
            assert "WINDOW" in box.names and "HEARTBEAT" in box.names
    assert (box.root / "before-stop").read_text() == "2 1\n"


@pytest.mark.parametrize("command", ["DISARM", "EXPIRE"])
@pytest.mark.parametrize("both", [False, True])
def test_unwritable_window_uses_independent_heartbeat_retirement(
    box: Box, command: str, both: bool
) -> None:
    box.write("WINDOW", "persistent 1000\n")
    box.write("HEARTBEAT", "1000 1004\n")
    # Prevent replacement, removal and the last-resort in-place write.
    blocked = ["WINDOW", "HEARTBEAT"] if both else ["WINDOW"]
    for name in blocked:
        (box.control / name).chmod(0o444)
    targets = "|".join(f"*/{name}" for name in blocked)
    for op in ("mv", "rm"):
        box.stub(
            op, f'for arg do case "$arg" in {targets}) exit 1;; esac; done\nexec /bin/{op} "$@"'
        )
    result = box.run(command, uid=None if command == "EXPIRE" else OWNER)
    # Even with a retired heartbeat, cleanup cannot remove the blocked WINDOW.
    assert result.returncode == 1 and box.label == "KILL"
    assert "tailscale funnel --https=443 off" in box.calls.read_text()
    assert ("not closed yet" in result.stderr) is both
    state = ControlDirectory(box.control, UID).snapshot()
    assert state.window == Window(1000, True, persistent=True)
    assert state.heartbeat == ((1000, 1004) if both else (2, 1))
    if not both:
        # The retirement heartbeat of the helper, and that of the watchdog.
        for beat in ("2 1", "1000 999"):
            box.write("HEARTBEAT", f"{beat}\n")
            assert "armed window: closing, repeat DISARM" in box.ok("STATUS")
            refused_by_the_next_process(box)


def refused_by_the_next_process(box: Box) -> None:
    expired, mapped = Mock(), Mock(return_value=True)
    dog = FunnelWatchdog(box.control, box.pins, owner_uid=UID, background=mapped, expire=expired)
    dog.tick()
    mapped.assert_not_called()
    expired.assert_called_once()


def unwritable_window(box: Box) -> None:
    """Prevent the replacement, the removal and the last-resort write of WINDOW."""
    (box.control / "WINDOW").chmod(0o444)
    for op in ("mv", "rm"):
        box.stub(
            op, f'for arg do case "$arg" in */WINDOW) exit 1;; esac; done\nexec /bin/{op} "$@"'
        )


@pytest.mark.parametrize("mode", [fcntl.LOCK_EX, fcntl.LOCK_SH], ids=["exclusive", "shared"])
def test_no_other_account_can_hold_up_a_persistent_window(
    box: Box, persistent: Persistent, mode: int
) -> None:
    # Every account can open the control directory for reading, and so lock it.
    directory = os.open(box.control, os.O_RDONLY)
    try:
        fcntl.flock(directory, mode | fcntl.LOCK_NB)
        with persistent.watched():
            persistent.open()
            before = (box.control / "HEARTBEAT").read_text()
            wait_until(lambda: (box.control / "HEARTBEAT").read_text() > before)
            assert persistent.admitted and "KILL" not in box.names
        # The fallback of the helper does not wait for it either.
        unwritable_window(box)
        assert box.run("DISARM").returncode == 1
        assert ControlDirectory(box.control, UID).snapshot().heartbeat == (2, 1)
    finally:
        os.close(directory)
    refused_by_the_next_process(box)


def busy(pins: Path) -> int:
    file = os.open(pins, os.O_RDONLY)
    fcntl.flock(file, fcntl.LOCK_EX)
    return file


PIN_FAULTS: dict[str, Any] = {
    "missing": lambda pins: pins.unlink(),
    "symlink": lambda pins: pins.symlink_to(pins.rename(pins.with_name("moved"))),
    "group": lambda pins: pins.chmod(0o640),
    "world": lambda pins: pins.chmod(0o604),
    "directory": lambda pins: (pins.unlink(), pins.mkdir(0o700)),
    "fifo": lambda pins: (pins.unlink(), os.mkfifo(pins, 0o600)),
    "busy": busy,
}


def rewrite(change: Any) -> Any:
    return lambda pins: pins.write_text(change(pins.read_text()), newline="")


# With a regular private file the watchdog goes on, whatever the file contains.
UNUSABLE_PINS: dict[str, Any] = {
    "missing": PIN_FAULTS["missing"],
    "symlink": PIN_FAULTS["symlink"],
    "fifo": PIN_FAULTS["fifo"],
    "writable": lambda pins: pins.chmod(0o666),
    "empty": rewrite(lambda text: ""),
    "cut off": rewrite(lambda text: text[: text.index("BROKER")]),
    # What is left still looks like a number.
    "cut off in a number": rewrite(lambda text: text[:-2]),
    "crlf": rewrite(lambda text: text.replace("\n", "\r\n")),
    "duplicated": rewrite(lambda text: text + f"BOT_UID={BOT}\n"),
}


@pytest.mark.parametrize("fault", UNUSABLE_PINS.values(), ids=UNUSABLE_PINS.keys())
@pytest.mark.parametrize("command", ["KILL", "LOCKDOWN", "DISARM"])
def test_emergency_stops_check_installed_uids_without_pins(
    box: Box, fault: Any, command: str
) -> None:
    box.arm("persistent")
    fault(box.pins)
    before = box.names
    denied = [WORKER, 9005, 0, None]
    if command == "DISARM":
        denied.extend([BOT, BROKER])
    for uid in denied:
        assert box.run(command, uid=uid).returncode == 1
    assert box.names == before and not box.calls.read_text()
    for uid in [OWNER] if command == "DISARM" else [OWNER, BOT, BROKER]:
        box.ok(command, uid)
    assert box.label == ("KILL" if command == "DISARM" else command)
    assert ("WINDOW" in box.names) is (command != "DISARM")
    assert ("tailscale funnel --https=443 off" in box.calls.read_text()) is (command != "KILL")


@pytest.mark.parametrize("command", ["KILL", "LOCKDOWN", "DISARM"])
def test_slow_files_never_refuse_an_emergency_stop(box: Box, command: str) -> None:
    for name, call in (("perl", "-sne"), ("grep", "-Fxq")):
        path = box.bin / name
        path.write_text(f'#!/bin/sh\n[ "$1" != {call} ] || sleep 1.5\nexec /usr/bin/{name} "$@"\n')
        path.chmod(0o755)
    box.ok(command)
    assert box.label == ("KILL" if command == "DISARM" else command)


@pytest.mark.parametrize("fault", UNUSABLE_PINS.values(), ids=UNUSABLE_PINS.keys())
def test_unusable_pins_allow_no_other_commands_or_untrusted_rules(box: Box, fault: Any) -> None:
    fault(box.pins)
    for command in ("STATUS", *RESTORES, *WINDOWS, "DISABLE-user-a", "DISABLE-user-b"):
        if command != "DISARM":
            result = box.run(command)
            assert result.returncode == 1 and "pinned UIDs are missing" in result.stderr
    box.sudoers.chmod(0o666)
    for command in ("KILL", "LOCKDOWN", "DISARM"):
        assert box.run(command).returncode == 1
    assert not box.calls.read_text()


@pytest.mark.parametrize("fault", PIN_FAULTS.values(), ids=PIN_FAULTS.keys())
@pytest.mark.parametrize("writable", [True, False])
def test_unusable_pins_never_hold_up_expire(box: Box, fault: Any, writable: bool) -> None:
    box.write("WINDOW", "persistent 1000\n")
    box.write("OPENED", "1002\n")
    box.write("HEARTBEAT", "1000 1004\n")
    (box.control / "CLOSED").unlink()
    if not writable:
        unwritable_window(box)
    held = fault(box.pins)
    try:
        started = time.monotonic()
        result = box.run("EXPIRE", uid=None)
        assert time.monotonic() - started < 20
    finally:
        if fault is busy:
            os.close(held)
    assert box.label == "KILL" and "tailscale funnel --https=443 off" in box.calls.read_text()
    if writable:
        # The lock only matters for the fallback.
        assert result.returncode == 0, result.stderr
        assert not {"WINDOW", "HEARTBEAT"} & box.names
        return
    # Without the lock the fallback is written, but never reported as confirmed.
    assert result.returncode == 1 and "not closed yet" in result.stderr
    assert ControlDirectory(box.control, UID).snapshot().heartbeat == (2, 1)


def test_both_sides_lock_the_private_pins_of_the_installation(tmp_path: Path) -> None:
    text = HELPER.read_text()
    assert f"\nROOT={PINS.parents[1]}\n" in text and '\nPINS="$ROOT/config/pins.conf"\n' in text
    pins = tmp_path / "pins.conf"
    script = """
        umask 022
        step() { :; }; say() { :; }; chown() { [ "$1" = root:wheel ]; }
        id() { case $2 in silexbroker) echo 601 ;; *-a) echo 602 ;; *) echo 603 ;; esac; }
        pin_identity
    """
    values = dict(PINS=str(pins), APPLY="1", BROKER="silexbroker", ORIGIN=NEW_ORIGIN)
    values |= dict(OWNER_UID="501", BOT_UID="502")
    for _ in range(2):
        result = lifted("saved pinned matches pin_identity", script, **values)
        assert result.returncode == 0, result.stderr
        assert mode_of(pins) == 0o600


@pytest.mark.parametrize("command", ["DISARM", "EXPIRE"])
def test_reboot_never_undoes_an_interrupted_closure(
    box: Box, persistent: Persistent, command: str
) -> None:
    with persistent.watched():
        persistent.open()
    # Tailscale does not answer, for example because the Mac is shutting down.
    box.stub("tailscale", "exit 1")
    result = box.run(command, uid=None if command == "EXPIRE" else OWNER)
    assert result.returncode == 1 and "not closed yet" in result.stderr
    window = ControlDirectory(box.control, UID).snapshot().window
    assert window is not None and not window.persistent and window.number <= time.time()
    assert persistent.funnel.exists() and box.label == "KILL"
    assert persistent.status == "closing, repeat DISARM"
    # Even the owner's own CLEAR and REOPEN do not save what has been given up.
    box.ok("CLEAR")
    box.ok("REOPEN")
    assert not persistent.admitted and persistent.status == "closing, repeat DISARM"
    box.stub("tailscale", BACKGROUND)
    with persistent.watched():
        wait_until(lambda: box.names == LEFT)
    assert not persistent.funnel.exists()


def test_persistent_status_requires_an_open_post_reopen_heartbeat(
    box: Box, persistent: Persistent
) -> None:
    now = int(time.time())
    armed, opened = now - 4, now - 2
    box.write("WINDOW", f"persistent {armed}\n")
    box.write("OPENED", f"{opened}\n")
    box.write("HEARTBEAT", f"{armed} {now}\n")
    assert persistent.status == "persistent, closed" and not persistent.admitted
    (box.control / "CLOSED").unlink()
    for beat in (armed, opened - 1, opened, now + 60):
        box.write("HEARTBEAT", f"{armed} {beat}\n")
        assert "NO HEARTBEAT" in persistent.status and not persistent.admitted
    box.write("HEARTBEAT", f"{armed} {now}\n")
    assert persistent.status == "persistent, no deadline" and persistent.admitted
    box.ok("KILL", BOT)
    box.ok("CLEAR")
    box.ok("REOPEN")
    assert "NO HEARTBEAT" in persistent.status and not persistent.admitted


def test_helper_ends_a_persistent_window_that_has_no_watchdog(
    box: Box, persistent: Persistent
) -> None:
    with persistent.watched():
        armed = persistent.open().number - 60
    # Armed a minute ago, so that every beat below is from after that.
    box.write("WINDOW", f"persistent {armed}\n")
    for age, expected in [
        (0, "persistent, no deadline"),
        (HEARTBEAT_LIMIT + 1, "persistent, NO HEARTBEAT, every request is denied"),
    ]:
        box.write("HEARTBEAT", f"{armed} {int(time.time()) - age}\n")
        assert persistent.status == expected and persistent.admitted is (age == 0)
    for text in (f"{armed + 1} {int(time.time())}\n", f"{armed}\n", ""):
        box.write("HEARTBEAT", text)
        assert "NO HEARTBEAT" in persistent.status
    (box.control / "HEARTBEAT").unlink()
    assert "NO HEARTBEAT" in persistent.status and not persistent.admitted
    box.ok("DISARM")
    assert box.names == LEFT and not persistent.funnel.exists()
    assert f"\nHEARTBEAT_LIMIT={HEARTBEAT_LIMIT}\n" in HELPER.read_text()


def test_persistent_window_needs_a_running_watchdog(box: Box, persistent: Persistent) -> None:
    result = box.run("ARM-PERSISTENT")
    assert result.returncode == 1 and "watchdog did not take over" in result.stderr
    assert box.names == {"STATE", "CLOSED"}


# Knows every service until its bootout.
LOADED = 'case $1 in bootout) gone=$2 ;; print) [ "${gone:-}" != "$2" ] || return 113 ;; esac'


@pytest.fixture
def rollback(box: Box) -> Iterator[Any]:
    """uninstall.sh up to the removal of the accounts. It runs the installed check for real and
    moves the enrollment data below the box, while every other step is only recorded."""
    python = box.opt / "venv/bin/python"
    python.parent.mkdir(parents=True)
    # The test account stands in for root as the owner of the control directory.
    python.write_text(f"""#!/bin/sh
        exec "{sys.executable}" -B -E -s -c "
from dontpanic_orchestrate.muse_broker.control_directory import ControlDirectory
ControlDirectory.__init__.__defaults__ = ({UID},)
$5" "$6"\n""")
    python.chmod(0o755)
    # The files that install.sh copies. Never a link, because Box.release() writes below app.
    source, package = DEPLOY.parents[1] / "scripts", "dontpanic_orchestrate/muse_broker"
    (box.opt / "app" / package).mkdir(parents=True)
    for path in [source / "dontpanic_orchestrate/__init__.py", *(source / package).glob("*.py")]:
        shutil.copy(path, box.opt / "app" / path.relative_to(source))
    text = (DEPLOY / "uninstall.sh").read_text()
    teardown = text[text.index("\nrequire_disarm\n") : text.index('\nif [ "$REMOVE" = 1 ]')]
    assert 'run rm -f /etc/sudoers.d/kids-harness "$HELPER"' in teardown
    homes = box.root / "Users"
    (homes / "silexbroker").mkdir(parents=True)
    assert teardown.count("/Users/") == 1
    teardown = teardown.replace("/Users/", f"{homes}/")

    def run(
        apply: str = "1", last: str = ":", launchd: str = LOADED, move: str = '"$@"'
    ) -> subprocess.CompletedProcess[str]:
        script = f"""
            say() {{ printf '%s\\n' "$*"; }}
            die() {{ say "$*" >&2; exit 1; }}
            launchctl() {{ {launchd}; }}
            sleep() {{ :; }}
            run() {{
                say "RUN $*"
                [ "$APPLY" = 1 ] || return 0
                case "$*" in *sudoers*) {last} ;; mv*) {move} ;; launchctl*) "$@" ;; esac
            }}
            {teardown}
        """
        values = dict(CONTROL=str(box.control), ROOT=str(box.opt), HELPER=DISARM.split()[1])
        values |= dict(BROKER="silexbroker", STAMP="now")
        values["PATH"] = f"{box.bin}:{os.environ['PATH']}"
        return lifted(
            "lock check_disarm require_disarm state unloaded outside_root",
            script,
            "uninstall.sh",
            APPLY=apply,
            **values,
        )

    yield run
    # A test may have made it unlistable, which would also stop pytest from removing it.
    box.control.chmod(0o755)


def files(**contents: str) -> Any:
    def write(box: Box) -> None:
        for name, text in contents.items():
            box.write(name.replace("_", "-"), text)

    return write


def refused(result: subprocess.CompletedProcess[str], reason: str) -> None:
    assert result.returncode == 1 and "RUN" not in result.stdout, result.stdout
    assert "NOT DISARMED, nothing was changed" in result.stderr
    assert reason in result.stderr and DISARM in result.stderr


@pytest.mark.parametrize(
    "damage, reason",
    [
        (files(), None),
        (files(KILL="KILL\n", REVOKE_all="0" * 32 + "\n"), None),
        (files(WINDOW="1 staging\n"), "a window is armed"),
        (files(WINDOW="1 public\n", HEARTBEAT="1 1\n"), "a window is armed"),
        (files(WINDOW="persistent 1\n", HEARTBEAT="1 1\n"), "a window is armed"),
        (files(WINDOW="persistent\n"), "damaged"),
        (files(HEARTBEAT="1 1\n"), "not finished"),
        (files(STATE="other\n"), "damaged"),
        (files(UNKNOWN=""), "damaged"),
        # Damaged or cut off in the middle.
        (files(STATE="kids-harness-control"), "damaged"),
        (files(WINDOW=""), "damaged"),
        (files(HEARTBEAT="1 "), "damaged"),
        (files(REVOKE_all="0" * 31), "damaged"),
        (lambda box: (box.control / "STATE").unlink(), "missing"),
        # STATE is readable in both cases, but the rest is not.
        (lambda box: (box.control / "CLOSED").chmod(0), "unreadable"),
        (lambda box: box.control.chmod(0o311), "unreadable"),
        # The check itself cannot run.
        (lambda box: (box.opt / "app").rename(box.opt / "moved"), "app: No such file"),
        (lambda box: (box.opt / "venv/bin/python").unlink(), "python: No such file"),
        (lambda box: (box.opt / "venv/bin/python").write_text("#!/bin/sh\nexit 1\n"), ""),
    ],
)
def test_uninstall_needs_a_confirmed_disarm(
    box: Box, rollback: Any, damage: Any, reason: str | None
) -> None:
    if UID == 0:
        pytest.skip("needs an ordinary account")

    def state() -> list[object]:
        mode = box.control.stat().st_mode
        box.control.chmod(0o755)
        found = [(p.name, p.stat().st_mtime_ns, p.stat().st_mode) for p in box.control.iterdir()]
        box.control.chmod(mode)
        return [mode, *sorted(found)]

    damage(box)
    before = state()
    result = rollback()
    if reason is None:
        assert result.returncode == 0 and "disarm confirmed" in result.stdout, result.stderr
        steps = [line for line in result.stdout.splitlines() if line.startswith("RUN")]
        assert steps[0].startswith("RUN touch") and steps[1].endswith(
            f"bootout system/{LABEL}watchdog"
        )
        assert steps[-2].startswith("RUN rm -f /etc/sudoers.d/kids-harness")
        assert steps[-1] == f"RUN rm -rf {box.opt}"
    else:
        refused(result, reason)
    # The dry run describes the same steps and tells what the check finds now.
    result = rollback(apply="0")
    assert result.returncode == 0 and "would do first" in result.stdout, result.stderr
    assert ("control directory now: disarmed\n" in result.stdout) is (reason is None)
    assert state() == before and box.calls.read_text() == ""


@pytest.mark.parametrize(
    "launchd, bootouts, problem",
    [
        (LOADED, 4, None),
        # Stopped before, so there is nothing to boot out.
        ("[ $1 = disable ] || return 113", 0, None),
        # Still shutting down at first.
        (LOADED.replace("|| return", "|| [ $((tries += 1)) -lt 3 ] || return"), 4, None),
        # The bootout failed, even though launchd does not know the service afterwards.
        (LOADED.replace("gone=$2", "gone=$2; return 5"), 1, "could not unload watchdog"),
        (LOADED.replace("gone=$2", "gone=$2; return 113"), 1, "could not unload watchdog"),
        (":", 1, "does not confirm that watchdog is unloaded"),
        # An error of launchctl itself says nothing about the service.
        ("[ $1 = disable ] || return 1", 0, "does not say whether watchdog is loaded"),
        ("[ $1 != print ] || return 127", 0, "does not say whether watchdog is loaded"),
        (
            'case "$*" in *disable*) ;; print*keycloak) return 5 ;; *) return 113 ;; esac',
            0,
            "does not say whether keycloak is loaded",
        ),
    ],
)
def test_rollback_removes_nothing_before_every_service_is_gone(
    box: Box, rollback: Any, launchd: str, bootouts: int, problem: str | None
) -> None:
    (box.opt / "keycloak/data").mkdir(parents=True)
    result = rollback(launchd="tries=${tries:-0}; " + launchd)
    steps = [line for line in result.stdout.splitlines() if line.startswith("RUN")]
    assert sum("bootout" in step for step in steps) == bootouts
    first = next((i for i, step in enumerate(steps) if step.startswith("RUN rm")), len(steps))
    if problem is None:
        assert result.returncode == 0, result.stderr
        assert sum("launchctl disable" in step for step in steps[:first]) == len(DAEMONS)
        assert all(f"{LABEL}{name}.plist" in steps[first] for name in DAEMONS)
    else:
        assert result.returncode == 1 and problem in result.stderr
        assert "no file was removed" in result.stderr and first == len(steps)
        assert (box.opt / "keycloak/data").is_dir()
        # A failed bootout ends the script at once.
        assert "unload " not in problem or steps[-1].startswith("RUN launchctl bootout")


@pytest.mark.parametrize(
    "prepare, move, problem",
    [
        (lambda data, home: None, '"$@"', None),
        (lambda data, home: shutil.rmtree(data), "return 1", None),
        (lambda data, home: home.rmdir(), '"$@"', "silexbroker is missing"),
        (lambda data, home: (home / "keycloak-data-now").mkdir(), '"$@"', "exists already"),
        (
            lambda data, home: (home / "keycloak-data-now").symlink_to("absent"),
            '"$@"',
            "exists already",
        ),
        (
            lambda data, home: data.symlink_to(data.rename(data.with_name("real"))),
            '"$@"',
            "is not a directory",
        ),
        (lambda data, home: None, "return 1", "could not be moved"),
        # Claims success, but the copy is missing or the source is still there.
        (lambda data, home: None, ":", "could not be verified"),
        (lambda data, home: None, 'mv "$2" "$2.lost"', "could not be verified"),
        (lambda data, home: None, 'cp -R "$2" "$3"', "could not be verified"),
        (lambda data, home: None, 'mv "$2" "$2.lost"; mkdir "$3"', "could not be verified"),
        # Even a genuine move must not leave the backup under the removal tree.
        (
            lambda data, home: None,
            'rmdir "$home"; ln -s "$ROOT" "$home"; mv "$2" "$3"',
            "could not be verified",
        ),
    ],
)
def test_rollback_removes_nothing_before_the_enrollment_data_is_safe(
    box: Box, rollback: Any, prepare: Any, move: str, problem: str | None
) -> None:
    data, home = box.opt / "keycloak/data", box.root / "Users/silexbroker"
    data.mkdir(parents=True)
    (data / "factors").write_text("enrolled")
    prepare(data, home)
    existed = data.exists()
    # A dry run only names the step.
    dry = rollback(apply="0", move=move)
    assert dry.returncode == 0 and f"RUN mv {data} {home}/keycloak-data-now\n" in dry.stdout
    assert data.exists() is existed
    result = rollback(move=move)
    steps = [line for line in result.stdout.splitlines() if line.startswith("RUN")]
    removals = [i for i, step in enumerate(steps) if step.startswith("RUN rm")]
    if problem is None:
        assert result.returncode == 0 and len(removals) == 3, result.stderr
        moves = [i for i, step in enumerate(steps) if step.startswith("RUN mv")]
        assert len(moves) == int(existed) and all(i < removals[0] for i in moves)
        if existed:
            assert (home / "keycloak-data-now/factors").read_text() == "enrolled"
    else:
        assert result.returncode == 1 and problem in result.stderr
        assert "no file was removed" in result.stderr and removals == []
        assert [p.read_text() for p in box.root.rglob("factors") if not p.is_symlink()]


@pytest.mark.parametrize("link_parent", [False, True])
def test_rollback_checks_the_resolved_backup_home(
    box: Box, rollback: Any, link_parent: bool
) -> None:
    data = box.opt / "keycloak/data"
    data.mkdir(parents=True)
    home = box.root / "Users/silexbroker"
    link = home.parent if link_parent else home
    link.symlink_to(link.rename(box.opt / "inside"))
    result = rollback()
    assert result.returncode == 1 and "not safely outside" in result.stderr
    assert data.is_dir() and "RUN mv" not in result.stdout and "RUN rm" not in result.stdout


@pytest.mark.parametrize("damage", ["enrolled", "unreadable", "dangling", "loop"])
def test_repair_and_rollback_require_conclusive_enrollment_checks(
    box: Box, rollback: Any, damage: str
) -> None:
    keycloak = box.opt / "keycloak"
    data = keycloak / "data"
    keycloak.mkdir()
    if damage == "dangling":
        data.symlink_to("absent")
    elif damage == "loop":
        keycloak.rmdir()
        keycloak.symlink_to("keycloak")
    else:
        data.mkdir()
        if damage == "unreadable":
            keycloak.chmod(0)
    try:
        script = """
            step() { :; }
            die() { echo "$*" >&2; exit 1; }
            run() { echo "RUN $*"; exit 2; }
            install_keycloak
        """
        result = lifted(
            "require_no_enrollment install_keycloak", script, ROOT=str(box.opt), APPLY="1"
        )
        assert result.returncode == 1 and "cannot confirm" in result.stderr
        assert "RUN" not in result.stdout
        if damage != "enrolled":
            result = rollback()
            assert result.returncode == 1 and "no file was removed" in result.stderr
            assert "RUN rm" not in result.stdout
    finally:
        if damage == "unreadable":
            keycloak.chmod(0o755)


def test_repair_rechecks_enrollment_after_unpacking(tmp_path: Path) -> None:
    script = """
        step() { :; }
        die() { echo "$*" >&2; exit 1; }
        shasum() { echo verified; }
        run() {
            echo "RUN $*"
            if [ "$1" = tar ]; then
                mkdir -p "$ROOT/keycloak.new/bin" "$ROOT/keycloak/data"
                touch "$ROOT/keycloak.new/bin/kc.sh"
            fi
        }
        ARCHIVE=stub ARCHIVE_SHA=verified
        install_keycloak
    """
    values = dict(ROOT=str(tmp_path), APPLY="1", BROKER="silexbroker")
    result = lifted("require_no_enrollment install_keycloak", script, **values)
    assert result.returncode == 1 and "cannot confirm" in result.stderr
    assert "RUN tar" in result.stdout and f"RUN rm -rf {tmp_path}/keycloak\n" not in result.stdout


# Every command that reaches run is only recorded. So is a chown that bypasses it.
REPEAT_KEYCLOAK = """
    step() { :; }
    say() { :; }
    die() { echo "$*" >&2; exit 1; }
    run() { echo "RUN $*"; }
    chown() { run chown "$@"; }
    install_keycloak
"""


def repeat_keycloak(root: Path) -> subprocess.CompletedProcess[str]:
    values = dict(ROOT=str(root), APPLY="1", BROKER="silexbroker", ARCHIVE_SHA="")
    return lifted("install_keycloak", REPEAT_KEYCLOAK, **values)


@pytest.fixture
def installed(tmp_path: Path) -> Path:
    root = tmp_path / "opt"
    for name in ("bin", "data/import", "lib/quarkus"):
        (root / "keycloak" / name).mkdir(parents=True)
    (root / "keycloak/bin/kc.sh").touch()
    return root


@pytest.mark.parametrize("directory", ["data", "data/import", "lib/quarkus"])
def test_repeat_never_changes_a_hard_link_planted_by_the_broker(
    tmp_path: Path, installed: Path, directory: str
) -> None:
    sentinel = tmp_path / "sentinel"
    sentinel.write_text("untouched\n")
    sentinel.chmod(0o644)
    os.link(sentinel, installed / "keycloak" / directory / "planted")
    before = sentinel.stat()

    result = repeat_keycloak(installed)

    assert result.returncode == 0, result.stderr
    assert result.stdout == ""
    after = sentinel.stat()
    for field in ("st_uid", "st_gid", "st_mode", "st_ctime_ns"):
        assert getattr(after, field) == getattr(before, field), field


@pytest.mark.parametrize("directory", ["", "data", "data/import", "lib", "lib/quarkus"])
def test_repeat_refuses_a_replaced_directory(
    tmp_path: Path, installed: Path, directory: str
) -> None:
    path = installed / "keycloak" / directory
    path.rename(tmp_path / "elsewhere")
    path.symlink_to(tmp_path / "elsewhere")

    result = repeat_keycloak(installed)

    assert result.returncode == 1 and "is not a real directory" in result.stderr
    assert result.stdout == ""
    if directory:
        path.unlink()
        result = repeat_keycloak(installed)
        assert result.returncode == 1 and "is not a real directory" in result.stderr
        assert result.stdout == "" and not path.exists()


def test_fresh_install_hands_over_directories_before_the_move(tmp_path: Path) -> None:
    release = tmp_path / "release"
    for name in ("bin/kc.sh", "lib/quarkus/build.dat"):
        (release / name).parent.mkdir(parents=True)
        (release / name).touch()
    archive = tmp_path / "keycloak.tar.gz"
    subprocess.run(["tar", "-czf", archive, "-C", tmp_path, "release"], check=True)
    root = tmp_path / "opt"
    root.mkdir()
    script = """
        step() { :; }
        die() { echo "$*" >&2; exit 1; }
        run() { echo "RUN $*"; "$@"; }
        chown() { :; }
        install_keycloak
    """
    values = dict(ROOT=str(root), APPLY="1", BROKER="silexbroker", ARCHIVE=str(archive))
    values["ARCHIVE_SHA"] = hashlib.sha256(archive.read_bytes()).hexdigest()

    result = lifted("require_no_enrollment install_keycloak", script, **values)

    assert result.returncode == 0, result.stderr
    commands = result.stdout.splitlines()
    staged = f"{root}/keycloak.new"
    everything = commands.index(f"RUN chown -R root:wheel {staged}")
    handover = commands.index(f"RUN chown -R silexbroker:staff {staged}/data {staged}/lib/quarkus")
    assert everything < handover < len(commands) - 1
    # The finished tree appears in one step, and nothing touches it afterwards.
    assert commands[-1] == f"RUN mv {staged} {root}/keycloak"
    assert mode_of(root / "keycloak/data") == 0o700
    assert (root / "keycloak/data/import").is_dir()
    assert (root / "keycloak/lib/quarkus/build.dat").is_file()
    assert repeat_keycloak(root).stdout == ""


def test_arming_and_rollback_exclude_each_other(box: Box, rollback: Any) -> None:
    before = box.names
    with (box.control / "STATE").open() as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        refused(rollback(), "being armed right now")
        for command in ("ARM-STAGING", "ARM-PUBLIC", "ARM-PERSISTENT"):
            result = box.run(command)
            assert result.returncode == 1 and "a rollback is running" in result.stderr
        # Neither a dry run nor a stop needs the lock.
        assert "control directory now: disarmed\n" in rollback(apply="0").stdout
        assert box.names == before and "tailscale" not in box.calls.read_text()
        box.ok("KILL")
    assert rollback().returncode == 0


@pytest.mark.parametrize("mode", ["STAGING", "PUBLIC", "PERSISTENT"])
def test_no_window_can_be_armed_during_a_rollback(box: Box, rollback: Any, mode: str) -> None:
    box.release()
    box.ok("STAGED-PASS")
    arm = f"SUDO_UID={OWNER} /bin/bash -p '{box.script}' ARM-{mode} && say ARMED || :"
    # The helper loses against the last step of the teardown, just before it is removed.
    result = rollback(last=arm)
    assert result.returncode == 0 and "ARMED" not in result.stdout
    assert "a rollback is running" in result.stderr and "WINDOW" not in box.names
    # The other way round, the rollback loses until the helper knows whether the window stands.
    thread = threading.Thread(target=box.run, args=(f"ARM-{mode}",))
    thread.start()
    wait_until(lambda: "WINDOW" in box.names)
    refused(rollback(), "being armed right now")
    thread.join()
    assert "WINDOW" not in box.names and rollback().returncode == 0
    with box.watched():
        box.ok(f"ARM-{mode}")
        refused(rollback(), "a window is armed")
    assert "tailscale" not in box.calls.read_text()


@pytest.mark.parametrize("mode", ["STAGING", "PUBLIC", "PERSISTENT"])
@pytest.mark.parametrize(
    "owner, reason", [(None, "pinned UIDs are missing"), (WORKER, "caller is not permitted")]
)
def test_arming_reads_the_pins_only_under_the_lock(
    box: Box, mode: str, owner: int | None, reason: str
) -> None:
    box.release()
    box.ok("STAGED-PASS")
    # A rollback, and perhaps a new installation, ends just before ARM gets the lock.
    changed = box.root / "pins"
    if owner is not None:
        changed.write_text(box.pins.read_text().replace(str(OWNER), str(owner)))
        changed.chmod(0o600)
    change = f"rm -f '{box.pins}'; [ ! -e '{changed}' ] || cp -p '{changed}' '{box.pins}'"
    box.stub("perl", f'case "$*" in *flock*) {change} ;; esac; exec /usr/bin/perl "$@"')
    with box.watched():
        result = box.run(f"ARM-{mode}")
    assert result.returncode == 1 and reason in result.stderr
    assert "WINDOW" not in box.names


def test_uninstall_checks_the_disarm_before_it_changes_anything() -> None:
    text = (DEPLOY / "uninstall.sh").read_text()
    body = text[text.index("\ndone\n") :]
    assert body.count("\nrequire_disarm\n") == 1
    first = re.search(r"^\s*(run|rm|mv|touch|launchctl) ", body, re.M)
    assert first is not None and body.index("\nrequire_disarm\n") < first.start()
    # No new window can be armed once the watchdog is gone.
    assert body.index("for service in watchdog edge broker keycloak") < body.index("rm -f")
    assert re.search(r"^\s*(run )?\S*tailscale", text, re.M | re.I) is None


def test_stopping_the_watchdog_after_disarm_does_not_touch_funnel(box: Box) -> None:
    def expire() -> None:
        assert box.run("EXPIRE", uid=None).returncode == 0

    dog = FunnelWatchdog(box.control, box.pins, owner_uid=UID, mapped=lambda: False, expire=expire)
    dog.tick()
    box.arm()
    dog.tick()
    assert "HEARTBEAT" in box.names
    box.ok("DISARM")
    (box.control / "HEARTBEAT").unlink()
    before = box.calls.read_text()
    # Told to end before its next tick, so it still believes in the window.
    dog.stop()
    assert box.calls.read_text() == before


@pytest.mark.parametrize("command", ["ARM-PUBLIC", "ARM-PERSISTENT"])
def test_public_window_is_blocked_until_staged_tests_are_recorded(box: Box, command: str) -> None:
    def blocked(reason: str) -> None:
        result = box.run(command)
        assert result.returncode == 1 and "public window NOT READY" in result.stderr
        assert reason in result.stderr and "WINDOW" not in box.names
        assert "public window: NOT READY\n  - " + reason in box.ok("STATUS")

    staged = "staged tests 4, 5, 16 and 18 are not recorded"
    blocked(staged)
    # Nothing can vouch for an incomplete installation.
    assert box.run("STAGED-PASS").returncode == 1
    box.release()
    blocked(staged)
    box.ok("STAGED-PASS")
    assert "public window: READY\n" in box.ok("STATUS")
    # Any later change to the tested files takes the approval back.
    config = box.opt / "config/live.json"
    config.write_text("changed")
    blocked(staged)
    config.write_text("config/live.json")
    record = box.opt / "config/staged-pass"
    record.chmod(0o666)
    blocked(staged)
    record.chmod(0o644)
    box.stub("launchctl", "exit 1")
    blocked("the watchdog is not loaded")
    box.stub("launchctl", "exit 0")
    with box.watched(mapped=lambda: True):
        box.ok(command)
        window = ControlDirectory(box.control, UID).snapshot().window
        assert window is not None
        assert window == Window(window.number, True, command == "ARM-PERSISTENT")


@pytest.mark.parametrize("command", ["ARM-STAGING", "ARM-PERSISTENT"])
def test_window_starts_closed(box: Box, command: str) -> None:
    box.arm()
    box.ok("REOPEN")
    (box.control / "WINDOW").unlink()
    result = box.run(command)
    assert result.returncode == 1 and "starts closed" in result.stderr


def test_expire_stops_once_and_retries_the_funnel(box: Box) -> None:
    box.arm()
    box.ok("REOPEN")
    box.stub("tailscale", "exit 1")
    assert box.run("EXPIRE", uid=None).returncode == 1
    first = box.stops
    # The stop holds, the window stays on record, and a retry is no new generation.
    assert box.label == "KILL" and "WINDOW" in box.names
    assert box.run("EXPIRE", uid=None).returncode == 1 and box.stops == first
    box.stub("tailscale", UNMAPPED)
    assert box.run("EXPIRE", uid=None).returncode == 0
    assert box.stops == first and "WINDOW" not in box.names


def test_expire_closes_funnel_without_a_usable_control_directory(box: Box) -> None:
    box.control.chmod(0o777)
    box.pins.unlink()
    assert box.run("EXPIRE", uid=None).returncode == 1
    assert "tailscale funnel --https=443 off" in box.calls.read_text()
    box.control.chmod(0o755)


@pytest.mark.parametrize("uid", [OWNER, BOT, BROKER, WORKER, 0])
def test_expire_is_out_of_reach_through_sudo(box: Box, uid: int) -> None:
    before = box.names
    assert box.run("EXPIRE", uid=uid).returncode == 1
    assert box.names == before and "tailscale" not in box.calls.read_text()


def test_sudoers_rules_match_the_helper() -> None:
    text = (DEPLOY / "helper/sudoers.kids-harness").read_text().replace("\\\n", " ")
    path = "/Library/PrivilegedHelperTools/com.silex.kidsharness.control"
    aliases = {
        name: [item.strip().removeprefix(path + " ") for item in value.split(",")]
        for name, value in re.findall(r"^Cmnd_Alias (\w+) = (.*)$", text, re.M)
    }
    assert aliases == {
        "KIDS_STOP": ["STATUS", *STOPS],
        "KIDS_REOPEN": [*RESTORES, *WINDOWS],
    }
    rules = re.findall(r"^#(\d+) ALL = \(root\) (\w+): (\w+)$", text, re.M)
    assert rules == [
        ("9001", "NOPASSWD", "KIDS_STOP"),
        ("9001", "PASSWD", "KIDS_REOPEN"),
        ("9002", "NOPASSWD", "KIDS_STOP"),
        ("9003", "NOPASSWD", "KIDS_STOP"),
    ]


def test_pinned_wheels_match_the_lock() -> None:
    lock = (DEPLOY.parents[1] / "uv.lock").read_text()
    lines = (DEPLOY / "requirements.txt").read_text()
    names = re.findall(r"^(\S+)==(\S+) \\$", lines, re.M)
    assert [name for name, _ in names] == ["cryptography", "cffi", "pycparser"]
    for name, version in names:
        assert f'name = "{name}"\nversion = "{version}"' in lock
    for digest in re.findall(r"--hash=(sha256:[0-9a-f]{64})", lines):
        assert digest in lock


# Installer functions that a dry run never reaches, lifted out and run in isolation


def lifted(
    names: str, script: str, source: str = "install.sh", **variables: str
) -> subprocess.CompletedProcess[str]:
    text = (DEPLOY / source).read_text()
    functions = [f". '{DEPLOY}/checks.bash'"]
    for name in names.split():
        match = re.search(rf"^{name}\(\) \{{[^\n]*\n.*?^\}}$", text, re.M | re.S)
        assert match is not None, name
        functions.append(match[0])
    return subprocess.run(
        ["/bin/bash", "-c", "\n".join(["set -euo pipefail", *functions, script])],
        env={"PATH": os.environ["PATH"]} | variables,
        capture_output=True,
        text=True,
    )


def test_rendered_files_are_consistent(tmp_path: Path) -> None:
    values = dict(
        OWNER_UID="501",
        BOT_UID="502",
        BROKER_UID="601",
        USER_A_UID="602",
        USER_B_UID="603",
        ORIGIN="https://host.tailnet.example",
        PREFIX="B9001_-c" * 5 + "B9A",
        SUB_A="11111111-1111-4111-8111-111111111111",
        SUB_B="22222222-2222-4222-8222-222222222222",
        SAMPLE_PREFIX="A" * 43,
        APPLY="1",
        SAFE_PYTHON=SAFE_PYTHON,
    )
    text = (DEPLOY / "install.sh").read_text()
    assert f"\nSAMPLE_PREFIX={values['SAMPLE_PREFIX']}\n" in text
    sources = {
        "live.json": "config/live.example.json",
        "realm.json": "keycloak/silex-kids-realm.json",
        "keycloak.conf": "keycloak/keycloak.conf",
        "sudoers": "helper/sudoers.kids-harness",
    }
    for name, source in sources.items():
        script = f"chown() {{ :; }}; say() {{ :; }}\nrender '{DEPLOY / source}' '{tmp_path / name}' 0644 {OWNER_SPEC}"
        result = lifted("render", script, **values)
        assert result.returncode == 0, result.stderr
        rendered = (tmp_path / name).read_text()
        for sample in ("example.invalid", "A" * 43, "00000000-0000", "9002", "9003", "9004"):
            assert sample not in rendered, (name, sample)
    config = live.load_config(tmp_path / "live.json")
    assert dict(config.uids) == {"owner": 501, "bot": 502, "broker": 601, A: 602, B: 603}
    assert config.endpoints.origin == values["ORIGIN"]
    assert config.endpoints.prefix == values["PREFIX"]
    assert dict(config.broker.subjects) == {values["SUB_A"]: A, values["SUB_B"]: B}
    realm_text = (tmp_path / "realm.json").read_text()
    assert config.endpoints.resource in realm_text
    assert [u["id"] for u in json.loads(realm_text)["users"]] == [values["SUB_A"], values["SUB_B"]]
    rules = (tmp_path / "sudoers").read_text()
    assert re.findall(r"^#(\d+) ALL", rules, re.M) == ["501", "501", "502", "601"]


def install_live(tmp_path: Path, apply: str, replace: str) -> subprocess.CompletedProcess[str]:
    script = """
        say() { printf '%s\\n' "$*"; }
        run() { [ "$APPLY" = 0 ] || "$@"; }
        render() { [ "$APPLY" = 0 ] || printf example >"$2"; }
        chown() { :; }
        chmod() { say "chmod $*"; }
        install_live_config
    """
    return lifted(
        "live_origins migrate_live_origin install_live_config",
        script,
        ROOT=str(tmp_path),
        SOURCE="x",
        BROKER="x",
        REPLACE=replace,
        APPLY=apply,
        ORIGIN=NEW_ORIGIN,
        SAFE_PYTHON=SAFE_PYTHON,
    )


@pytest.mark.parametrize("apply", ["0", "1"])
@pytest.mark.parametrize("replace", ["0", "1"])
@pytest.mark.parametrize("installed", [False, True])
def test_rerun_keeps_the_reviewed_config(
    tmp_path: Path, apply: str, replace: str, installed: bool
) -> None:
    reviewed = '{"origin": "' + NEW_ORIGIN + '", "window_minutes": 20}'
    config = tmp_path / "config/live.json"
    config.parent.mkdir()
    if installed:
        config.write_text(reviewed)
    result = install_live(tmp_path, apply, replace)
    assert result.returncode == 0, result.stderr
    kept = installed and replace == "0"
    if apply == "1":
        assert config.read_text() == (reviewed if kept else "example")
    else:
        assert config.exists() is installed
        assert not installed or config.read_text() == reviewed
    previous = tmp_path / "config/live.json.previous"
    assert previous.exists() is (apply == "1" and installed and replace == "1")
    assert not previous.exists() or previous.read_text() == reviewed
    # Either way the operator learns what happens to the file.
    assert ("keeping the reviewed" in result.stdout) is kept
    assert ("REPLACING the reviewed" in result.stdout) is (installed and replace == "1")
    if apply == "0" and not kept:
        assert installed or "Later runs keep it" in result.stdout


@pytest.mark.parametrize("replace", ["0", "1"])
def test_replace_config_backs_up_the_config_before_any_rewrite(
    tmp_path: Path, replace: str
) -> None:
    reviewed = '{"origin": "' + OLD_ORIGIN + '", "window_minutes": 20}'
    config = tmp_path / "config/live.json"
    config.parent.mkdir()
    config.write_text(reviewed)
    result = install_live(tmp_path, "1", replace)
    assert result.returncode == 0, result.stderr
    previous = tmp_path / "config/live.json.previous"
    if replace == "1":
        assert previous.read_text() == reviewed and config.read_text() == "example"
    else:
        assert not previous.exists()
        assert config.read_text() == reviewed.replace(OLD_ORIGIN, NEW_ORIGIN)
    assert ("moved the origin" in result.stdout) is (replace == "0")
    # Whichever way the file was written, the broker's read access comes last.
    assert result.stdout.endswith(
        f"chmod 0600 {config}\nchmod -N {config}\nchmod +a user:x allow read {config}\n"
    )


# Preflight, with every system command and path replaced


@pytest.fixture
def preflight(tmp_path: Path) -> Any:
    fake = tmp_path / "bin"
    fake.mkdir()
    json_status = '{"BackendState":"Running","CertDomains":["x"],"Self":{"CapMap":{"funnel":null}}}'
    stubs = {
        "uname": "echo Darwin",
        "sw_vers": "echo 26.0",
        "lsof": "exit 1",
        "plutil": "exit 0",
        "tailscale": f"""if [ "$2" = --json ]; then echo '{json_status}'; else {UNMAPPED}; fi""",
        "id": 'if [ "$#" = 1 ]; then echo 501; else echo "id: $2: no such user" >&2; exit 1; fi',
        "dscl": "echo root",
        # The test account stands in for root as the owner of the control directory.
        "python3": f"""case "$*" in *muse_broker.live*) shift 5
            exec "{sys.executable}" -B -E -s -c 'import sys
from dontpanic_orchestrate.muse_broker.live import main
sys.exit(main(sys.argv[1:], control_uid={UID}))' "$@" ;; esac
            exec "{sys.executable}" "$@\"""",
    }

    def stub(name: str, action: str) -> None:
        (fake / name).write_text(f"#!/bin/sh\n{action}\n")
        (fake / name).chmod(0o755)

    for name, action in stubs.items():
        stub(name, action)
    text = (DEPLOY / "preflight.sh").read_text()
    for name, value in [
        ("SOURCE", str(DEPLOY)),
        ("ROOT", str(tmp_path / "opt")),
        ("CONTROL", str(tmp_path / "absent")),
        ("HELPER", str(tmp_path / "helper")),
        ("TAILSCALE", str(fake / "tailscale")),
    ]:
        text, count = re.subn(rf"(?m)^{name}=.*$", f"{name}='{value}'", text)
        assert count == 1, name
    script = tmp_path / "preflight"
    script.write_text(text)

    def run(*options: str) -> subprocess.CompletedProcess[str]:
        env = {"PATH": f"{fake}:/usr/bin:/bin:/usr/sbin:/sbin"}
        return subprocess.run(
            ["/bin/bash", str(script), *options], env=env, capture_output=True, text=True
        )

    run.stub = stub  # type: ignore[attr-defined]
    return run


MISSING_USER = 'echo "id: $2: no such user" >&2; exit 1'


@pytest.mark.parametrize(
    "lookup, listing",
    [
        ("exit 127", "echo root"),
        ("echo unavailable >&2; exit 1", "echo root"),
        ("exit 0", "echo root"),
        (MISSING_USER, "echo root; exit 127"),
        (MISSING_USER, "exit 0"),
        (MISSING_USER, "echo root; echo silexbroker"),
    ],
)
def test_account_lookup_errors_never_mean_absent(preflight: Any, lookup: str, listing: str) -> None:
    preflight.stub("id", f'if [ "$#" = 1 ]; then echo 501; else {lookup}; fi')
    preflight.stub("dscl", listing)
    result = preflight("--skip-tailscale", "--config", "absent")
    assert result.returncode == 1 and "could not look up account silexbroker" in result.stdout
    assert "account silexbroker is absent" not in result.stdout

    stubs = f"""
        id() {{ {lookup}; }}
        dscl() {{ {listing}; }}
        die() {{ echo "$*" >&2; exit 1; }}
        say() {{ echo "$*"; }}
        run() {{ echo "RUN $*"; }}
    """
    uninstall = (DEPLOY / "uninstall.sh").read_text()
    remove = uninstall[uninstall.index('if [ "$REMOVE" = 1 ]') : uninstall.index('say "Kept:')]
    for source, functions, body in [
        ("install.sh", "ensure_account next_uid", "ensure_account silexbroker"),
        ("uninstall.sh", "", remove),
    ]:
        result = lifted(
            functions, stubs + body, source, APPLY="1", REMOVE="1", BROKER="silexbroker"
        )
        assert result.returncode == 1 and "could not look up account" in result.stderr
        assert "RUN" not in result.stdout and "absent" not in result.stdout


@pytest.mark.parametrize(
    "lookup, uids, allowed, create",
    [
        ("echo 602", "exit 127", True, False),
        (MISSING_USER, "echo 'root 0'", True, True),
        (MISSING_USER, "echo 'root 0'; exit 127", False, False),
        (MISSING_USER, "echo 'root 0'; echo 'service-test 602'", False, False),
    ],
)
def test_installer_creates_only_missing_accounts(
    lookup: str, uids: str, allowed: bool, create: bool
) -> None:
    script = f"""
        id() {{ {lookup}; }}
        dscl() {{ if [ "$#" = 3 ]; then echo root; else {uids}; fi; }}
        dsmemberutil() {{ echo 'user is not a member of the group'; }}
        die() {{ exit 1; }}
        say() {{ :; }}
        run() {{ echo "RUN $*"; }}
        ensure_account service-test
    """
    result = lifted("ensure_account next_uid", script, APPLY="1")
    assert (result.returncode == 0) is allowed, result.stderr
    assert ("RUN dscl . -create" in result.stdout) is create


@pytest.mark.parametrize("status", [":", "echo unknown"])
def test_preflight_requires_recognized_funnel_status(preflight: Any, status: str) -> None:
    preflight.stub("tailscale", f"""if [ "$2" = --json ]; then echo '{{}}'; else {status}; fi""")
    result = preflight("--config", "absent")
    assert result.returncode == 3 and "Funnel status could not be interpreted" in result.stdout
    assert "no Funnel mapping" not in result.stdout


def test_preflight_is_incomplete_when_a_required_check_is_skipped(
    preflight: Any, tmp_path: Path
) -> None:
    (tmp_path / "rig").mkdir()
    rig = live_tests.Rig(tmp_path / "rig")
    rig.config()
    config = ("--config", str(rig.config_file))
    # This account is the pinned broker, so every check runs.
    result = preflight(*config)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Preflight passed" in result.stdout and "SKIP" not in result.stdout
    assert "GATE  public window: NOT READY" in result.stdout

    def incomplete(*options: str) -> str:
        result = preflight(*options)
        assert result.returncode == 3, result.stdout + result.stderr
        assert "INCOMPLETE" in result.stdout and "Preflight passed" not in result.stdout
        return "".join(line for line in result.stdout.splitlines(True) if line[:4] == "SKIP")

    assert "Tailscale" in incomplete(*config, "--skip-tailscale")
    preflight.stub("tailscale", "exit 1")
    assert incomplete(*config).count("SKIP") == 2
    preflight.stub("tailscale", "[ \"$2\" != --json ] || echo '{}'")
    rig.config_file.chmod(0)
    assert "private" in incomplete(*config)
    rig.config_file.chmod(0o644)
    # Any other account cannot look into the broker's files.
    rig.data["uids"]["broker"] = UID + 1
    rig.config()
    assert "broker secret" in incomplete(*config)
    # A real problem outranks a skipped check.
    rig.data["version"] = 2
    rig.config_file.write_text(json.dumps(rig.data))
    assert preflight(*config, "--skip-tailscale").returncode == 1


@pytest.mark.parametrize("installed", [False, True])
@pytest.mark.parametrize("damage", ["STATE", "directory"])
def test_preflight_never_passes_without_usable_control_state(
    preflight: Any, tmp_path: Path, installed: bool, damage: str
) -> None:
    (tmp_path / "rig").mkdir()
    rig = live_tests.Rig(tmp_path / "rig")
    rig.config()
    control = Path(rig.data["control_dir"])
    if damage == "STATE":
        (control / "STATE").write_text("other\n")
    else:
        control.rename(tmp_path / "moved")
    if installed:
        (tmp_path / "opt").mkdir()
    result = preflight("--config", str(rig.config_file))
    assert "Preflight passed" not in result.stdout
    lines = result.stdout.splitlines()
    if installed:
        assert result.returncode == 1 and "Preflight found problems." in lines
        assert any(line.startswith("FAIL  edge is NOT READY") for line in lines)
        assert "FAIL  control directory is missing from an installed system" in lines
    else:
        assert result.returncode == 3 and not any(line.startswith("FAIL") for line in lines)


def test_guide_finishes_the_client_before_the_drill_and_the_staged_tests() -> None:
    text = (DEPLOY.parents[1] / "docs/KIDS_HARNESS_LIVE_ROLLOUT.md").read_text()
    order = [
        "finish the client before step 7",
        "-s enabled=true",
        "--fields clientId,enabled,redirectUris",
        "The output shows the client enabled",
        "## 7. Kill-switch drill",
        "funnel-kill-drill.sh --apply",
        "## 8. Staged tests",
        "**First prove the watchdog.**",
        "**Then open a staging window.**",
        "then `sudo $KH STAGED-PASS`",
        "## 9. First test window",
    ]
    places = [text.index(step) for step in order]
    assert places == sorted(places) and all(text.count(step) == 1 for step in order)
    # Any later change voids the evidence of both steps. Step 8 and step 9 say so.
    again = "epeat all of steps 7 and 8, and record `STAGED-PASS` again"
    staging, window = (" ".join(part.split()) for part in (text[: places[-1]], text[places[-1] :]))
    assert again in staging and again.replace("all of ", "") in window
    assert "No client, callback or registration has changed since the drill in step 7" in window
    assert "enabled=true" not in window


def test_guide_restarts_a_persistent_window_after_lockdown_in_the_background() -> None:
    text = (DEPLOY.parents[1] / "docs/KIDS_HARNESS_LIVE_ROLLOUT.md").read_text()
    assert "in a timed window, restart the services as described in step 9, item 6.\n" in text
    assert 'For a persistent window, follow "After `LOCKDOWN`" below.' in text
    [row] = [line for line in text.splitlines() if line.startswith("| `LOCKDOWN` | Stays armed")]
    assert 'The commands under "After `LOCKDOWN`"' in row and "step 9" not in row
    section = text.split("\n### After `LOCKDOWN`\n")[1].split("\n## ")[0]
    steps = [
        "launchctl bootstrap system",
        "sudo $KH CLEAR\n",
        "$TS funnel --bg --https=443 http://127.0.0.1:8443\n",
        "$TS funnel status\n",
        "`sudo $KH REOPEN`",
    ]
    places = [section.index(step) for step in steps]
    assert places == sorted(places)
    assert "funnel --https=443 http" not in section


LOOPBACK = "p1\\nf3\\nn127.0.0.1:PORT\\n"


@pytest.mark.parametrize(
    "answer, code, found",
    [
        # The only way in which lsof says that nobody listens.
        ("", 1, "nothing"),
        (LOOPBACK, 0, "loopback"),
        (LOOPBACK + LOOPBACK.replace("p1", "p2"), 0, "loopback"),
        (LOOPBACK.replace("127.0.0.1", "*"), 0, "problem"),
        (LOOPBACK.replace("127.0.0.1", "[::1]"), 0, "problem"),
        (LOOPBACK + "p2\\nf3\\nn192.0.2.1:PORT\\n", 0, "problem"),
        ("", 0, "problem"),
        ("p1\\nf3\\n", 0, "problem"),
        (LOOPBACK + "lsof: WARNING: incomplete\\n", 0, "problem"),
        ("lsof: no pwd entry\\n", 1, "problem"),
        (LOOPBACK, 1, "problem"),
        (LOOPBACK, 2, "problem"),
        (LOOPBACK, 124, "problem"),
        ("", 2, "problem"),
    ],
)
def test_listener_checks(
    preflight: Any, tmp_path: Path, answer: str, code: int, found: str
) -> None:
    with socket.create_server(("127.0.0.1", 0)) as server:
        port = server.getsockname()[1]
        stream = 2 if "lsof" in answer else 1
        lsof = f"printf '{answer.replace('PORT', str(port))}' >&{stream}"
        script = f"lsof() {{ {lsof}; return {code}; }}\nloopback_only {port}"
        assert (lifted("loopback_only", script).returncode == 0) is (found != "problem")
        # For a given account, nobody is a failure as well.
        result = lifted("loopback_only", script + " silexbroker")
        assert (result.returncode == 0) is (found == "loopback")

        path = tmp_path / "preflight"
        path.write_text(path.read_text().replace(" 8443:edge ", f" {port}:edge "))
        preflight.stub("lsof", f'case "$*" in *:{port}*) {lsof}; exit {code} ;; esac; exit 1')

        def report(level: str, text: str) -> None:
            output = preflight("--skip-tailscale", "--config", "absent").stdout
            (line,) = [line for line in output.splitlines() if f"port {port} (edge)" in line]
            assert line.startswith(level) and line.endswith(text)

        # Without root lsof hides other accounts. Only after a clean "nobody" a connection decides.
        expected = {
            "nothing": ("NOTE", "is in use by another account"),
            "loopback": ("NOTE", "has a loopback listener"),
            "problem": ("FAIL", f"or could not be checked, lsof exit {code}"),
        }
        report(*expected[found])
    report(*({**expected, "nothing": ("PASS", "is free")}[found]))


@pytest.mark.parametrize("code", [0, 1, 2])
def test_signing_keys_are_pinned_only_after_a_successful_listener_check(
    tmp_path: Path, code: int
) -> None:
    (tmp_path / "config").mkdir()
    listener = LOOPBACK.replace("PORT", "8080")
    script = f"""
        say() {{ :; }}
        die() {{ printf '%s\\n' "$*" >&2; exit 1; }}
        chown() {{ :; }}
        curl() {{ cat >/dev/null; printf keys >"$ROOT/config/jwks.json.new"; }}
        lsof() {{ case "$*" in *'-a -u silexbroker') printf '{listener}'; return {code} ;; esac; }}
        pin_jwks
    """
    values = dict(ROOT=str(tmp_path), BROKER="silexbroker", PREFIX="x", LOGS="x")
    result = lifted("pin_jwks loopback_only", script, **values)
    assert (result.returncode == 0) is (code == 0), result.stderr
    assert (tmp_path / "config/jwks.json").exists() is (code == 0)
    assert code == 0 or "could not confirm that silexbroker serves port 8080" in result.stderr


@pytest.mark.parametrize("healthy, wheels", [(True, False), (False, False), (False, True)])
def test_venv_removal_uses_one_validated_decision(
    tmp_path: Path, healthy: bool, wheels: bool
) -> None:
    python = tmp_path / "venv/bin/python"
    python.parent.mkdir(parents=True)
    python.write_text(
        '#!/bin/sh\necho probe >>"$ROOT/probes"\n'
        '[ "$(wc -l <"$ROOT/probes")" -eq 1 ] || exit 1\n'
        f"exit {int(not healthy)}\n"
    )
    python.chmod(0o755)
    script = """
        say() { :; }
        step() { :; }
        die() { echo "$*" >&2; exit 1; }
        run() { echo "RUN $*"; }
        root_owned() { [ "$1" = "$ROOT/venv/bin/python" ] || [ "$1" = "$PYTHON" ]; }
        REBUILD_VENV=0 APPLY=1 JAVA='' REPO="$ROOT" SOURCE="$ROOT"
        check_python
        install_code
    """
    result = lifted(
        "check_python install_code",
        script,
        ROOT=str(tmp_path),
        PYTHON="/usr/bin/true",
        WHEELS=str(tmp_path) if wheels else "",
    )
    assert (tmp_path / "probes").read_text() == "probe\n"
    assert (result.returncode == 0) is (healthy or wheels), result.stderr
    assert (f"RUN rm -rf {tmp_path}/venv" in result.stdout) is (not healthy and wheels)


def test_installed_python_never_runs_unless_root_owned(tmp_path: Path) -> None:
    python = tmp_path / "venv/bin/python"
    python.parent.mkdir(parents=True)
    python.write_text('#!/bin/sh\ntouch "$ROOT/executed"\n')
    python.chmod(0o755)
    script = """
        die() { echo "$*" >&2; exit 1; }
        root_owned() { [ "$1" = "$PYTHON" ]; }
        check_python
        select_safe_python
        echo "$REBUILD_VENV $SAFE_PYTHON"
    """
    values = dict(ROOT=str(tmp_path), PYTHON="/usr/bin/true", WHEELS=str(tmp_path))
    result = lifted("check_python select_safe_python", script, **values)
    assert result.returncode == 0, result.stderr
    assert result.stdout == "1 /usr/bin/true\n" and not (tmp_path / "executed").exists()


def test_interpreter_must_be_root_owned(tmp_path: Path) -> None:
    planted = tmp_path / "python3"
    planted.write_text("")
    if UID != 0:
        assert lifted("root_owned", f"root_owned '{planted}'").returncode == 1
        link = tmp_path / "link"
        link.symlink_to(planted)
        assert lifted("root_owned", f"root_owned '{link}'").returncode == 1
    assert lifted("root_owned", f"root_owned '{tmp_path / 'absent'}'").returncode == 1
    assert lifted("root_owned", "root_owned /bin/sh").returncode == 0


# Symlinks planted by the broker account before a repeated install

RENDER_VALUES = dict(
    OWNER_UID="501",
    BOT_UID="502",
    BROKER_UID="601",
    USER_A_UID="602",
    USER_B_UID="603",
    ORIGIN="https://host.tailnet.example",
    PREFIX="B" * 43,
    SUB_A="11111111-1111-4111-8111-111111111111",
    SUB_B="22222222-2222-4222-8222-222222222222",
    SAMPLE_PREFIX="A" * 43,
    APPLY="1",
    SAFE_PYTHON=SAFE_PYTHON,
)


def render_realm(destination: Path) -> subprocess.CompletedProcess[str]:
    source = DEPLOY / "keycloak/silex-kids-realm.json"
    script = f"say() {{ :; }}\nrender '{source}' '{destination}' 0600 {OWNER_SPEC}"
    return lifted("render", script, **RENDER_VALUES)


def mode_of(path: Path) -> int:
    return stat.S_IMODE(os.lstat(path).st_mode)


@pytest.mark.parametrize("planted", ["new", "destination"])
def test_render_never_writes_through_a_planted_symlink(tmp_path: Path, planted: str) -> None:
    import_dir = tmp_path / "keycloak/data/import"
    import_dir.mkdir(parents=True)
    victim = tmp_path / "victim"
    victim.write_text("untouched\n")
    victim.chmod(0o644)
    realm = import_dir / "silex-kids-realm.json"
    link = import_dir / ("silex-kids-realm.json.new" if planted == "new" else realm.name)
    link.symlink_to(victim)

    result = render_realm(realm)

    assert victim.read_text() == "untouched\n"
    assert mode_of(victim) == 0o644
    assert result.returncode == 0, result.stderr
    assert not realm.is_symlink() and realm.is_file()
    assert '"users"' in realm.read_text()
    assert mode_of(realm) == 0o600
    assert sorted(p.name for p in import_dir.iterdir()) == sorted({realm.name, link.name})
    if planted == "new":
        assert link.is_symlink()


def test_render_refuses_a_symlinked_import_directory(tmp_path: Path) -> None:
    real = tmp_path / "elsewhere"
    real.mkdir()
    data = tmp_path / "keycloak/data"
    data.mkdir(parents=True)
    (data / "import").symlink_to(real)

    result = render_realm(data / "import/silex-kids-realm.json")

    assert result.returncode != 0
    assert "refusing to render" in result.stderr
    assert list(real.iterdir()) == []


def test_render_replaces_a_regular_file_and_leaves_no_temporary(tmp_path: Path) -> None:
    realm = tmp_path / "silex-kids-realm.json"
    realm.write_text("old\n")
    hard = tmp_path / "hard-linked-copy"
    os.link(realm, hard)

    result = render_realm(realm)

    assert result.returncode == 0, result.stderr
    assert '"users"' in realm.read_text()
    # A hard link to the old file keeps the old content: the name was replaced, not rewritten.
    assert hard.read_text() == "old\n"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["hard-linked-copy", realm.name]


def ensure_private(private: Path) -> subprocess.CompletedProcess[str]:
    broker = pwd.getpwuid(UID).pw_name
    script = "say() { :; }\nensure_private"
    return lifted(
        "ensure_private",
        script,
        APPLY="1",
        PRIVATE=str(private),
        BROKER=broker,
        SAFE_PYTHON=SAFE_PYTHON,
    )


def cannot_set_group_staff() -> bool:
    # ensure_private sets the directory's group to staff. Only root, or a member of
    # staff, may do that, so a non-root runner outside staff cannot run the success path.
    if os.geteuid() == 0:
        return False
    try:
        staff = grp.getgrnam("staff").gr_gid
    except KeyError:
        return True
    return staff not in {*os.getgroups(), os.getegid()}


@pytest.mark.skipif(
    cannot_set_group_staff(),
    reason="ensure_private sets group staff; non-root runner is not a member of staff",
)
def test_private_directory_is_created_and_kept_private(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    private = home / "private"

    result = ensure_private(private)
    assert result.returncode == 0, result.stderr
    assert private.is_dir() and not private.is_symlink()
    assert mode_of(private) == 0o700
    assert private.stat().st_uid == UID

    private.chmod(0o755)
    result = ensure_private(private)
    assert result.returncode == 0, result.stderr
    assert mode_of(private) == 0o700


def test_private_directory_symlink_is_refused_and_its_target_untouched(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    victim = tmp_path / "victim"
    victim.mkdir()
    victim.chmod(0o755)
    (home / "private").symlink_to(victim)

    result = ensure_private(home / "private")

    assert result.returncode != 0
    assert "refusing" in result.stderr
    assert (home / "private").is_symlink()
    assert mode_of(victim) == 0o755


def test_private_directory_below_a_symlinked_home_is_refused(tmp_path: Path) -> None:
    real_home = tmp_path / "real-home"
    (real_home / "private").mkdir(parents=True)
    (real_home / "private").chmod(0o755)
    home = tmp_path / "home"
    home.symlink_to(real_home)

    result = ensure_private(home / "private")

    assert result.returncode != 0
    assert "refusing" in result.stderr
    assert mode_of(real_home / "private") == 0o755


def test_private_directory_that_is_a_file_is_refused(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    (home / "private").write_text("not a directory\n")

    result = ensure_private(home / "private")

    assert result.returncode != 0
    assert (home / "private").read_text() == "not a directory\n"


# Moving an earlier installation from Funnel on 8443 to Funnel on 443

NEW_ORIGIN = "https://host.tailnet.example"
OLD_ORIGIN = NEW_ORIGIN + ":8443"


def pinned_origin(tmp_path: Path, old: str | None, given: str) -> subprocess.CompletedProcess[str]:
    pins = tmp_path / "pins.conf"
    if old is not None:
        pins.write_text(f"OWNER_UID=501\nORIGIN={old}\n")
    script = """
        say() { printf '%s\\n' "$*"; }
        die() { printf '%s\\n' "$*" >&2; exit 1; }
        ORIGIN=$(pinned ORIGIN "$ORIGIN") || exit 1
        migrate_origin
        matches "$ORIGIN" 'https://[a-z0-9-]+(\\.[a-z0-9-]+)+' ||
            die '--origin must be https://<host>, without a port, for Funnel on port 443'
        printf 'RESULT %s\\n' "$ORIGIN"
    """
    return lifted("saved pinned migrate_origin matches", script, PINS=str(pins), ORIGIN=given)


@pytest.mark.parametrize(
    "old, given",
    [
        (OLD_ORIGIN, NEW_ORIGIN),
        # A rerun that repeats the old origin, or passes none, moves it too.
        (OLD_ORIGIN, OLD_ORIGIN),
        (OLD_ORIGIN, ""),
        (NEW_ORIGIN, NEW_ORIGIN),
        (NEW_ORIGIN, ""),
        (None, NEW_ORIGIN),
    ],
)
def test_pinned_origin_moves_from_8443_to_443(tmp_path: Path, old: str | None, given: str) -> None:
    result = pinned_origin(tmp_path, old, given)
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines()[-1] == f"RESULT {NEW_ORIGIN}"
    assert ("moving the pinned origin" in result.stdout) is (old == OLD_ORIGIN)


@pytest.mark.parametrize(
    "old, given",
    [
        (OLD_ORIGIN, "https://other.tailnet.example"),
        (NEW_ORIGIN, "https://other.tailnet.example"),
        (NEW_ORIGIN, OLD_ORIGIN),
        (None, OLD_ORIGIN),
        (None, NEW_ORIGIN + ":443"),
    ],
)
def test_pinned_origin_refuses_any_other_change(
    tmp_path: Path, old: str | None, given: str
) -> None:
    result = pinned_origin(tmp_path, old, given)
    assert result.returncode != 0 and "RESULT" not in result.stdout


def migrate_live(
    tmp_path: Path, text: str, apply: str = "1", python: str = SAFE_PYTHON
) -> tuple[Any, Path]:
    config = tmp_path / "live.json"
    config.write_text(text)
    config.chmod(0o600)
    # The umask of install.sh. lifted() runs bash -c without arguments, so name the file directly.
    script = f"""
        umask 022
        say() {{ printf '%s\\n' "$*"; }}
        die() {{ printf '%s\\n' "$*" >&2; exit 1; }}
        migrate_live_origin '{config}'
    """
    names = "live_origins migrate_live_origin"
    result = lifted(names, script, APPLY=apply, ORIGIN=NEW_ORIGIN, SAFE_PYTHON=python)
    return result, config


@pytest.mark.parametrize("field", ['"origin": "', '"origin":"', '"origin" :\n    "'])
def test_kept_live_config_moves_only_its_origin_to_443(tmp_path: Path, field: str) -> None:
    reviewed = (
        '{\n  "version": 1,\n  '
        + field
        + OLD_ORIGIN
        + '",\n  "prefix": "reviewed-prefix",\n  "window_minutes": 20\n}\n'
    )
    result, config = migrate_live(tmp_path, reviewed)
    assert result.returncode == 0, result.stderr
    assert config.read_text() == reviewed.replace(OLD_ORIGIN, NEW_ORIGIN)
    assert "moved the origin" in result.stdout
    assert not (tmp_path / "live.json.migrating").exists()
    # Running it again changes nothing.
    again, config = migrate_live(tmp_path, config.read_text())
    assert again.returncode == 0 and again.stdout == ""
    assert config.read_text() == reviewed.replace(OLD_ORIGIN, NEW_ORIGIN)


def test_origin_move_never_exposes_the_private_prefix(tmp_path: Path) -> None:
    reviewed = '{"origin": "' + OLD_ORIGIN + '", "prefix": "private-prefix"}'
    copy = tmp_path / "live.json.migrating"
    # A rewrite that fails halfway leaves a copy, which only its owner can read.
    failing = tmp_path / "python"
    failing.write_text(
        f"""#!/bin/sh
if [ -e '{copy}' ]; then cat '{tmp_path}/live.json'; exit 1; fi
exec '{SAFE_PYTHON}' "$@"
"""
    )
    failing.chmod(0o755)
    result, config = migrate_live(tmp_path, reviewed, python=str(failing))
    assert result.returncode != 0 and "could not move the origin" in result.stderr
    assert config.read_text() == reviewed
    assert "private-prefix" in copy.read_text() and mode_of(copy) == 0o600
    # A readable leftover does not pass its mode on to the next copy.
    copy.chmod(0o644)
    result, config = migrate_live(tmp_path, reviewed)
    assert result.returncode == 0, result.stderr
    assert config.read_text() == reviewed.replace(OLD_ORIGIN, NEW_ORIGIN)
    assert mode_of(config) == 0o600 and not copy.exists()


@pytest.mark.parametrize(
    "text, reason",
    [
        # Valid JSON for the old origin, in a form that the rewrite does not know.
        ('{"origin": "' + OLD_ORIGIN.replace("/", "\\/") + '"}', "still names " + OLD_ORIGIN),
        ("reviewed", "cannot read the origin"),
    ],
)
def test_live_config_that_cannot_be_moved_is_refused(
    tmp_path: Path, text: str, reason: str
) -> None:
    result, config = migrate_live(tmp_path, text)
    assert result.returncode != 0 and reason in result.stderr
    assert config.read_text() == text


def test_dry_run_leaves_the_old_live_origin_alone(tmp_path: Path) -> None:
    reviewed = '{\n  "origin": "' + OLD_ORIGIN + '"\n}\n'
    result, config = migrate_live(tmp_path, reviewed, apply="0")
    assert result.returncode == 0 and config.read_text() == reviewed


def test_live_config_naming_both_origins_is_refused(tmp_path: Path) -> None:
    both = '{\n  "origin": "' + OLD_ORIGIN + '",\n  "origin": "' + NEW_ORIGIN + '"\n}\n'
    result, config = migrate_live(tmp_path, both)
    assert result.returncode != 0 and "both the old and the new origin" in result.stderr
    assert config.read_text() == both


def test_live_config_of_another_host_is_not_rewritten(tmp_path: Path) -> None:
    other = '{\n  "origin": "https://other.tailnet.example:8443"\n}\n'
    result, config = migrate_live(tmp_path, other)
    assert result.returncode == 0 and config.read_text() == other


PREFLIGHT_FUNNEL = [
    ("echo 'No serve config'", "PASS  no Funnel or serve mapping"),
    ("echo 'https://h.example (Funnel on)'", "FAIL  a Funnel or serve mapping exists"),
    ("echo 'https://h.example:8443 (Funnel on)'", "FAIL  a Funnel or serve mapping exists"),
    ("echo 'https://h.example (tailnet only)'", "FAIL  a Funnel or serve mapping exists"),
]


@pytest.mark.parametrize("status, expected", PREFLIGHT_FUNNEL)
def test_preflight_sees_a_mapping_on_443_or_8443(
    preflight: Any, status: str, expected: str
) -> None:
    preflight.stub("tailscale", f"""if [ "$2" = --json ]; then echo '{{}}'; else {status}; fi""")
    output = preflight("--config", "absent").stdout
    assert expected in output
