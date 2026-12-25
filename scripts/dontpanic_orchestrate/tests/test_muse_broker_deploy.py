"""Packaged rollout checks. Scripts run in dry-run mode or against temporary stubs only."""

import json
import os
import plistlib
import re
import subprocess
from pathlib import Path
from typing import Any

import pytest

from dontpanic_orchestrate.muse_broker import live
from dontpanic_orchestrate.muse_broker.control_directory import ControlDirectory
from dontpanic_orchestrate.tests.test_muse_broker_oauth import A, B

DEPLOY = Path(__file__).resolve().parents[3] / "deploy/kids-harness"
HELPER = DEPLOY / "helper/com.silex.kidsharness.control"
SCRIPTS = [HELPER, *sorted(DEPLOY.glob("*.sh"))]
LABEL = "com.silex.kidsharness."
UID = os.geteuid()
OWNER, BOT, BROKER, WORKER = 9001, 9002, 9003, 9004
STOPS = ("DISABLE-user-a", "DISABLE-user-b", "KILL", "LOCKDOWN")
RESTORES = ("CLEAR", "CLEAR-user-a", "CLEAR-user-b", "REOPEN")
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


@pytest.mark.parametrize("name", ["keycloak", "edge", "broker"])
def test_daemon(name: str) -> None:
    data = plistlib.loads((DEPLOY / f"launchd/{LABEL}{name}.plist").read_bytes())
    assert data["Label"] == LABEL + name and data["UserName"] == "silexbroker"
    assert data["RunAtLoad"] is True and data["KeepAlive"] is True and data["Umask"] == 0o077
    assert data["StandardErrorPath"].startswith("/var/log/kids-harness/")
    assert data.get("EnvironmentVariables", {}).keys() <= {"JAVA_HOME"}
    arguments = " ".join(data["ProgramArguments"])
    if name == "keycloak":
        assert "--http-host=127.0.0.1 --http-port=8080" in arguments
    else:
        assert f"muse_broker.live {name} --host 127.0.0.1 --config" in arguments
    assert len(list((DEPLOY / "launchd").iterdir())) == 3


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
    "/Users/silexbroker",
    "/Users/silexkid-user-a",
    "/Users/silexkid-user-b",
    *(f"/Library/LaunchDaemons/{LABEL}{name}.plist" for name in ("keycloak", "edge", "broker")),
]


@pytest.mark.parametrize(
    "arguments",
    [
        ["install.sh"],
        ["install.sh", "--start-services", "--owner-uid", "501", "--bot-uid", "502"],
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
        self.pins = root / "pins.conf"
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
            ("BASE='/Library/Application Support/KidsHarness'\n", f"BASE='{self.base}'\n"),
            ("PINS=/opt/kids-harness/config/pins.conf\n", f"PINS='{self.pins}'\n"),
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

    @property
    def names(self) -> set[str]:
        return set(os.listdir(self.control))

    @property
    def label(self) -> str:
        return ControlDirectory(self.control, UID).snapshot().label


@pytest.fixture
def box(tmp_path: Path) -> Box:
    return Box(tmp_path)


@pytest.mark.parametrize("uid", [BOT, BROKER, OWNER])
def test_helper_stop_and_restore_cycle(box: Box, uid: int) -> None:
    assert box.label == "CLOSED"
    box.ok("REOPEN")
    assert box.label == "OPEN"
    assert box.ok("STATUS", uid) == "control: OPEN\nlast reopened: 0 min ago\n"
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
    assert box.names == {"STATE", "OPENED"}


def test_reopen_cannot_extend_a_window(box: Box) -> None:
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
@pytest.mark.parametrize("command", RESTORES)
def test_only_the_owner_restores(box: Box, uid: int, command: str) -> None:
    box.ok("KILL")
    result = box.run(command, uid=uid)
    assert result.returncode == 1 and "only the owner" in result.stderr
    assert box.label == "KILL"


@pytest.mark.parametrize(
    "command",
    [[], ["KILL", "KILL"], ["kill"], ["DISABLE-user-c"], ["CLEAR-../STATE"], ["KILL\n"], ["-h"]],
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
    box.ok("REOPEN")


def test_lockdown_marks_first_and_verifies_closure(box: Box) -> None:
    result = box.run("LOCKDOWN", uid=BOT)
    assert result.returncode == 0 and "closure verified" in result.stdout
    assert box.label == "LOCKDOWN"
    calls = box.calls.read_text()
    assert "tailscale funnel --https=8443 off" in calls
    for name in ("edge", "broker", "keycloak"):
        assert f"launchctl bootout system/{LABEL}{name}" in calls


@pytest.mark.parametrize(
    "name, action, reason",
    [
        ("lsof", "exit 0", "port-8443"),
        ("tailscale", "[ \"$2\" != status ] || echo 'https://x:8443 (Funnel on)'", "funnel"),
        ("tailscale", "exit 1", "funnel"),
    ],
)
def test_lockdown_never_claims_an_unproven_closure(
    box: Box, name: str, action: str, reason: str
) -> None:
    box.stub(name, action)
    result = box.run("LOCKDOWN")
    assert result.returncode == 1 and "CLOSURE NOT VERIFIED" in result.stderr
    assert reason in result.stderr and "closure verified" not in result.stdout
    assert box.label == "LOCKDOWN"


def test_sudoers_rules_match_the_helper() -> None:
    text = (DEPLOY / "helper/sudoers.kids-harness").read_text().replace("\\\n", " ")
    path = "/Library/PrivilegedHelperTools/com.silex.kidsharness.control"
    aliases = {
        name: [item.strip().removeprefix(path + " ") for item in value.split(",")]
        for name, value in re.findall(r"^Cmnd_Alias (\w+) = (.*)$", text, re.M)
    }
    assert aliases == {"KIDS_STOP": ["STATUS", *STOPS], "KIDS_REOPEN": list(RESTORES)}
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


def lifted(name: str, script: str, **variables: str) -> subprocess.CompletedProcess[str]:
    text = (DEPLOY / "install.sh").read_text()
    match = re.search(rf"^{name}\(\) \{{.*?^\}}$", text, re.M | re.S)
    assert match is not None
    return subprocess.run(
        ["/bin/bash", "-c", f"set -euo pipefail\n{match[0]}\n{script}"],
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
