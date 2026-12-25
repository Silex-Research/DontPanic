"""Packaged rollout checks. Scripts run in dry-run mode or against temporary stubs only."""

import json
import os
import plistlib
import re
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from dontpanic_orchestrate.muse_broker import live
from dontpanic_orchestrate.muse_broker.control_directory import ControlDirectory, Window
from dontpanic_orchestrate.muse_broker.funnel_watchdog import FunnelWatchdog
from dontpanic_orchestrate.tests import test_muse_broker_live as live_tests
from dontpanic_orchestrate.tests.test_muse_broker_oauth import A, B

DEPLOY = Path(__file__).resolve().parents[3] / "deploy/kids-harness"
HELPER = DEPLOY / "helper/com.silex.kidsharness.control"
SCRIPTS = [HELPER, *sorted(DEPLOY.glob("*.sh"))]
LABEL = "com.silex.kidsharness."
UID = os.geteuid()
OWNER, BOT, BROKER, WORKER = 9001, 9002, 9003, 9004
STOPS = ("DISABLE-user-a", "DISABLE-user-b", "KILL", "LOCKDOWN")
RESTORES = ("CLEAR", "CLEAR-user-a", "CLEAR-user-b", "REOPEN")
WINDOWS = ("ARM-STAGING", "ARM-PUBLIC", "DISARM", "STAGED-PASS")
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
        assert "would check first" in result.stdout and "control directory now: " in result.stdout
        assert DISARM in result.stdout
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
            if "funnel --https=8443" in code and not code.startswith(("#", "say", "printf")):
                assert " off" in code or path.name == "funnel-kill-drill.sh", (path.name, code)


def test_drill_disarms_before_it_opens() -> None:
    text = (DEPLOY / "funnel-kill-drill.sh").read_text()
    opening = text.index('"$TAILSCALE" funnel --https=8443 "$TARGET"')
    assert text.index('exit 0\nfi\n\n[ "$(uname') < text.index("trap finish EXIT") < opening
    assert text.index("must answer 503") < opening and "LIMIT=10\n" in text
    # Staged test 4 runs while the edge still answers 503 to everybody.
    assert opening < text.index("only_entry || die") < text.index("start=$SECONDS")


def test_drill_never_claims_external_closure() -> None:
    script = DEPLOY / "funnel-kill-drill.sh"
    plan = subprocess.run(["/bin/bash", str(script)], capture_output=True, text=True).stdout
    assert "External closure stays UNVERIFIED" in plan and "NOT READY" in plan
    text = script.read_text()
    assert EXTERNAL in text and "'LOCAL PASS: " in text
    assert re.search(r"(?<!LOCAL )PASS:|publicly unreachable|closure verified", text) is None


@pytest.mark.parametrize(
    "status, single",
    [
        ("https://h.example:8443 (Funnel on)\n|-- / proxy http://127.0.0.1:8443\n", True),
        ("https://h.example:8443 (tailnet only)\n", False),
        ("https://h.example:8443 (Funnel on)\nhttps://h.example (Funnel on)\n", False),
        ("https://h.example:443 (Funnel on)\n", False),
        ("", False),
    ],
)
def test_drill_requires_exactly_one_entry(tmp_path: Path, status: str, single: bool) -> None:
    (tmp_path / "status").write_text(status)
    stub = tmp_path / "stub"
    stub.write_text(f"#!/bin/sh\ncat '{tmp_path}/status'\n")
    stub.chmod(0o755)
    script = f"TAILSCALE='{stub}' HOST=h.example\nonly_entry"
    result = lifted("limited only_entry", script, source="funnel-kill-drill.sh")
    assert (result.returncode == 0) is single


@pytest.fixture
def drill(tmp_path: Path) -> Any:
    """The closing half of the drill with stubbed commands and four seconds to finish."""

    def run(call: str, off: str = ":", status: str = ":", curl: str = "printf 000") -> Any:
        for name, action in [
            ("tailscale", f'if [ "$2" = status ]; then {status}; else {off}; fi'),
            ("curl", curl),
        ]:
            (tmp_path / name).write_text(f"#!/bin/sh\n{action}\n")
            (tmp_path / name).chmod(0o755)
        script = f"""set +e
            PATH='{tmp_path}':$PATH TAILSCALE='{tmp_path}/tailscale'
            HOST=h.example address=192.0.2.1 session='' deadline=$((SECONDS + 4))
            {call}"""
        names = "limited mapped funnel_off left closed finish"
        start = time.monotonic()
        result = lifted(names, script, source="funnel-kill-drill.sh")
        return result, time.monotonic() - start

    return run


ON = "echo 'https://h.example:8443 (Funnel on)'"


@pytest.mark.parametrize(
    "stubs, proven",
    [
        ({}, True),
        # "off" may fail when the ended session took the mapping along.
        (dict(off="exit 1"), True),
        (dict(off=STALL), False),
        (dict(status=STALL), False),
        (dict(status=ON), False),
        (dict(status="exit 1"), False),
        (dict(curl="printf 503"), False),
        (dict(curl=STALL), False),
    ],
)
def test_drill_closure_is_proven_before_the_deadline_or_fails(
    drill: Any, stubs: dict[str, str], proven: bool
) -> None:
    result, seconds = drill("closed", **stubs)
    assert (result.returncode == 0) is proven, result.stderr
    assert seconds < 7
    if stubs.get("off") == STALL:
        assert "timed out, closure is UNVERIFIED" in result.stderr


@pytest.mark.parametrize(
    "stubs, clean",
    [({}, True), (dict(off=STALL), False), (dict(status=STALL), False), (dict(status=ON), False)],
)
def test_drill_cleanup_never_hangs(drill: Any, stubs: dict[str, str], clean: bool) -> None:
    result, seconds = drill("true; finish", **stubs)
    assert (result.returncode == 0) is clean and seconds < 7
    assert ("FUNNEL MAY STILL BE ON" in result.stderr) is not clean


def test_every_funnel_command_has_a_limit() -> None:
    drill, helper = (DEPLOY / "funnel-kill-drill.sh").read_text(), HELPER.read_text()
    calls = [
        line for text in (drill, helper) for line in text.splitlines() if '"$TAILSCALE" f' in line
    ]
    # Only the foreground session that keeps Funnel open runs without one.
    unlimited = [
        line for line in calls if not re.search(r"(limited|bounded) \S+ \"\$TAILSCALE", line)
    ]
    assert len(calls) == 7 and unlimited == [
        '"$TAILSCALE" funnel --https=8443 "$TARGET" >/dev/null 2>&1 &'
    ]
    body = re.compile(r"^limited\(\) \{.*?^\}$", re.M | re.S)
    assert body.findall(drill) == body.findall(helper) != []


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
        for name in ("launchctl", "lsof", "logger", "tailscale"):
            self.stub(name, "exit 1" if name == "lsof" else "exit 0")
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

    def run(self, *command: str, uid: object = OWNER) -> subprocess.CompletedProcess[str]:
        env = {"PATH": os.environ["PATH"]}
        if uid is not None:
            env["SUDO_UID"] = str(uid)
        return subprocess.run(
            ["/bin/bash", "-p", str(self.script), *command], env=env, capture_output=True, text=True
        )

    def ok(self, command: str, uid: int = OWNER) -> str:
        result = self.run(command, uid=uid)
        assert result.returncode == 0, result.stderr
        return result.stdout

    def arm(self, mode: str = "staging") -> None:
        """The state after a successful ARM command, without a watchdog process."""
        self.write("WINDOW", f"{int(time.time()) + 1800} {mode}\n")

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

        dog = FunnelWatchdog(self.control, owner_uid=UID, mapped=mapped, expire=expire)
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


def test_every_stop_is_a_new_generation_and_a_clear_is_none(box: Box) -> None:
    seen = [box.stops]
    assert seen == [{}]
    for command, scope in [
        ("DISABLE-user-a", A),
        ("DISABLE-user-a", A),
        ("DISABLE-user-b", B),
        ("KILL", "all"),
        ("LOCKDOWN", "all"),
        ("KILL", "all"),
    ]:
        box.ok(command, BOT)
        now = box.stops
        assert now.keys() == seen[-1].keys() | {scope}
        assert {s for s in now if now[s] != seen[-1].get(s)} == {scope}
        seen.append(now)
    for command in ("CLEAR", "CLEAR-user-a", "CLEAR-user-b", "STATUS"):
        box.ok(command)
        assert box.stops == seen[-1]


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
        ["DISABLE-user-c"],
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
        assert box.run("KILL").returncode == 1
        box.pins.write_text(original)
    box.pins.chmod(0o666)
    assert box.run("KILL").returncode == 1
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
    assert "tailscale funnel --https=8443 off" in calls and "reset" not in calls
    for name in ("edge", "broker", "keycloak"):
        assert f"launchctl bootout system/{LABEL}{name}" in calls
    # The watchdog keeps guarding the deadline.
    assert f"bootout system/{LABEL}watchdog" not in calls


FOREGROUND = """case "$2" in
status) [ -e "$0.reset" ] || echo 'https://x:8443 (Funnel on)' ;;
reset) : >"$0.reset" ;;
*) exit 1 ;;
esac"""


def test_lockdown_resets_a_mapping_that_off_leaves_behind(box: Box) -> None:
    box.stub("tailscale", FOREGROUND)
    assert "local closure: confirmed" in box.ok("LOCKDOWN")
    calls = [line for line in box.calls.read_text().splitlines() if "tailscale" in line]
    assert [line.split()[2] for line in calls] == ["--https=8443", "status", "reset", "status"]


def test_lockdown_closes_even_if_the_marker_cannot_be_written(box: Box) -> None:
    box.stub("mktemp", "exit 1")
    result = box.run("LOCKDOWN")
    assert result.returncode == 1 and "could not write" in result.stderr
    assert "LOCKDOWN recorded" not in result.stdout
    assert "local closure: confirmed" in result.stdout
    assert "tailscale funnel --https=8443 off" in box.calls.read_text()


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
        ("tailscale", "[ \"$2\" != status ] || echo 'https://x:8443 (Funnel on)'", "funnel"),
        ("tailscale", "exit 1", "funnel"),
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


def test_lockdown_time_includes_the_marker_and_the_sync(box: Box) -> None:
    synced = box.root / "synced"
    box.stub("sync", f": >'{synced}'")
    box.stub("date", f"[ -e '{synced}' ] && echo 1010 || echo 1000")
    result = box.run("LOCKDOWN")
    assert result.returncode == 1
    assert "local closure: NOT CONFIRMED after 10 s: too slow" in result.stderr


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
    assert "tailscale funnel --https=8443 off" in box.calls.read_text()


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


@pytest.mark.parametrize(
    "files, launchd, reason",
    [
        ({}, 0, None),
        ({"CLOSED": "", "KILL": "", "REVOKE-all": ""}, 0, None),
        ({"WINDOW": "1 staging\n"}, 0, "a window is armed"),
        ({"WINDOW": "1 public\n", "HEARTBEAT": "1 1\n"}, 113, "a window is armed"),
        ({"HEARTBEAT": "1 1\n"}, 0, "not finished"),
        ({"STATE": "other\n"}, 0, "missing or damaged"),
        ({"UNKNOWN": ""}, 0, "UNKNOWN"),
        # An unclear answer from launchd is not a stopped watchdog.
        ({"HEARTBEAT": "1 1\n"}, 1, "not finished"),
        # Without a watchdog nothing can react to the removal.
        ({"HEARTBEAT": "1 1\n"}, 113, None),
        ({"STATE": "other\n"}, 113, None),
    ],
)
def test_uninstall_needs_a_confirmed_disarm(
    tmp_path: Path, files: dict[str, str], launchd: int, reason: str | None
) -> None:
    for name, text in ({"STATE": "kids-harness-control v1\n"} | files).items():
        (tmp_path / name).write_text(text)
    script = f"""
        say() {{ printf '%s\\n' "$*"; }}
        die() {{ say "$*" >&2; exit 1; }}
        launchctl() {{ [ "$1" = print ] && return {launchd}; say TOUCHED; }}
        require_disarm
        say CONTINUES
    """
    before = {path.name: path.read_text() for path in tmp_path.iterdir()}
    values = dict(CONTROL=str(tmp_path), HELPER=DISARM.split()[1])
    result = lifted("require_disarm", script, "uninstall.sh", APPLY="1", **values)
    assert {path.name: path.read_text() for path in tmp_path.iterdir()} == before
    assert "TOUCHED" not in result.stdout
    if reason is None:
        assert result.returncode == 0 and "CONTINUES" in result.stdout, result.stderr
    else:
        assert result.returncode == 1 and "CONTINUES" not in result.stdout
        assert "NOT DISARMED, nothing was changed" in result.stderr
        assert reason in result.stderr and DISARM in result.stderr
    # The dry run only reports, and does not even ask launchd.
    result = lifted("require_disarm", script, "uninstall.sh", APPLY="0", **values)
    assert result.returncode == 0 and "would check first" in result.stdout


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

    dog = FunnelWatchdog(box.control, owner_uid=UID, mapped=lambda: False, expire=expire)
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


def test_public_window_is_blocked_until_staged_tests_are_recorded(box: Box) -> None:
    def blocked(reason: str) -> None:
        result = box.run("ARM-PUBLIC")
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
        box.ok("ARM-PUBLIC")
        window = ControlDirectory(box.control, UID).snapshot().window
        assert window == Window(window.deadline, True)  # type: ignore[union-attr]


def test_window_starts_closed(box: Box) -> None:
    box.arm()
    box.ok("REOPEN")
    (box.control / "WINDOW").unlink()
    result = box.run("ARM-STAGING")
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
    box.stub("tailscale", "exit 0")
    assert box.run("EXPIRE", uid=None).returncode == 0
    assert box.stops == first and "WINDOW" not in box.names


def test_expire_closes_funnel_without_a_usable_control_directory(box: Box) -> None:
    box.control.chmod(0o777)
    box.pins.unlink()
    assert box.run("EXPIRE", uid=None).returncode == 1
    assert "tailscale funnel --https=8443 off" in box.calls.read_text()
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
    functions = []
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
        ORIGIN="https://host.tailnet.example:8443",
        PREFIX="B9001_-c" * 5 + "B9A",
        SUB_A="11111111-1111-4111-8111-111111111111",
        SUB_B="22222222-2222-4222-8222-222222222222",
        SAMPLE_PREFIX="A" * 43,
        APPLY="1",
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
        script = f"chown() {{ :; }}; say() {{ :; }}\nrender '{DEPLOY / source}' '{tmp_path / name}' 0644 x"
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


@pytest.mark.parametrize("apply", ["0", "1"])
@pytest.mark.parametrize("replace", ["0", "1"])
@pytest.mark.parametrize("installed", [False, True])
def test_rerun_keeps_the_reviewed_config(
    tmp_path: Path, apply: str, replace: str, installed: bool
) -> None:
    config = tmp_path / "config/live.json"
    config.parent.mkdir()
    if installed:
        config.write_text("reviewed")
    script = """
        say() { printf '%s\\n' "$*"; }
        run() { [ "$APPLY" = 0 ] || "$@"; }
        render() { [ "$APPLY" = 0 ] || printf example >"$2"; }
        chown() { :; }
        chmod() { :; }
        install_live_config
    """
    values = dict(ROOT=str(tmp_path), SOURCE="x", BROKER="x", REPLACE=replace, APPLY=apply)
    result = lifted("install_live_config", script, **values)
    assert result.returncode == 0, result.stderr
    kept = installed and replace == "0"
    if apply == "1":
        assert config.read_text() == ("reviewed" if kept else "example")
    else:
        assert config.exists() is installed
        assert not installed or config.read_text() == "reviewed"
    previous = tmp_path / "config/live.json.previous"
    assert previous.exists() is (apply == "1" and installed and replace == "1")
    assert not previous.exists() or previous.read_text() == "reviewed"
    # Either way the operator learns what happens to the file.
    assert ("keeping the reviewed" in result.stdout) is kept
    assert ("REPLACING the reviewed" in result.stdout) is (installed and replace == "1")
    if apply == "0" and not kept:
        assert installed or "Later runs keep it" in result.stdout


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
        "tailscale": f"[ \"$2\" != --json ] || echo '{json_status}'",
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


def test_guide_finishes_the_client_before_the_staged_tests() -> None:
    text = (DEPLOY.parents[1] / "docs/KIDS_HARNESS_LIVE_ROLLOUT.md").read_text()
    staging = text.index("## 8. Staged tests")
    enable = text.index("-s enabled=true")
    first = text.index("sudo $KH ARM-STAGING", staging)
    record = text.index("then `sudo $KH STAGED-PASS`")
    window = text.index("## 9. First test window")
    assert staging < enable < first < record < text.index("Repeat all of step 8") < window
    assert "enable that client" not in text[window:] and "enabled=true" not in text[window:]


@pytest.mark.parametrize(
    "listeners, passes",
    [
        ("", True),
        ("p1\\nn127.0.0.1:8443", True),
        ("p1\\nn127.0.0.1:8443\\np2\\nn127.0.0.1:8443", True),
        ("p1\\nn*:8443", False),
        ("p1\\nn127.0.0.1:8443\\np2\\nn192.0.2.1:8443", False),
        ("p1\\nn[::1]:8443", False),
    ],
)
def test_listener_check(listeners: str, passes: bool) -> None:
    # lsof exits with 1 when it finds nothing.
    status = 0 if listeners else 1
    script = f"lsof() {{ printf '{listeners}\\n'; return {status}; }}\nloopback_only 8443"
    assert (lifted("loopback_only", script).returncode == 0) is passes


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
