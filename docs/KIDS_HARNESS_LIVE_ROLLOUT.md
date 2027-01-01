# Kids harness: live rollout checklist

For the owner, working in the admin login on the Mac Studio. Issue #155.

**Merging this package authorizes nothing.** Each part below needs your own go:

- **Installing** on the Mac (steps 1 to 6).
- **The kill-switch drill and the watchdog check**, which open Funnel for a few seconds
  (steps 7 and 8).
- **The first test window** of at most 30 minutes, WO-4 (steps 9 and 10). It is blocked until
  the staged tests in step 8 have passed.
- **Persistent Funnel exposure, WO-11. This needs a separate owner go** after WO-10 has
  passed. Steps 1 to 10 never turn it on. "Persistent exposure, WO-11" below does.

## What the bots prepared

| Piece | Where |
|---|---|
| Broker on `127.0.0.1:8791`, edge on `127.0.0.1:8443` | `muse_broker/live.py` |
| Keycloak realm and settings, no credentials | `deploy/kids-harness/keycloak/` |
| Installer, rollback, preflight, drill | `deploy/kids-harness/*.sh` |
| LaunchDaemons for Keycloak, edge and broker, running as `silexbroker` | `deploy/kids-harness/launchd/` |
| Root watchdog that ends a window by itself, or guards a persistent one | `muse_broker/funnel_watchdog.py` |
| Root kill-switch helper and its sudoers rule | `deploy/kids-harness/helper/` |

The live broker offers one tool, an authenticated `ping`. Building, projects and chat
history stay offline until isolated workers exist.

Nothing has been installed. Neither Keycloak with this realm nor the watchdog has ever run on a
real system. Read the [UNVERIFIED] items in `deploy/kids-harness/keycloak/README.md` before you
start.

## Decide first

1. **How enrollment links reach the users.** Keycloak creates these links only by sending an
   e-mail, and this realm has no mail server on purpose. The package does not solve this.
   Suggested: a mail catcher bound to `127.0.0.1`, run by you only during enrollment.
2. **Muse's callback address.** Nobody here knows it yet, so `muse-connector` ships disabled and
   without one. Take the exact address from Muse itself and approve it. If Muse can only register
   itself, decide whether to open the ten-minute registration window (`keycloak/README.md`).
   Decide this and finish the client before step 7: the drill and the staged tests count only for
   the final client.
3. **Which Keycloak release.** Choose one, and take its SHA-256 from the official release page.

## 1. Tailscale admin console

- [ ] DNS page: enable **HTTPS Certificates**. This publishes the machine's name in public
      certificate logs, so check that you are fine with the name first.
- [ ] Access controls: allow Funnel for this one machine only.

      "nodeAttrs": [{ "target": ["<this machine's tag or address>"], "attr": ["funnel"] }]

## 2. Collect the inputs

- [ ] Your own checkout of the audited commit, in a folder of the admin login. Do not run
      the installer from a bot's folder, because a bot could change it after your review.
- [ ] `id -u` in the owner login and in the bot login.
- [ ] The Keycloak archive (`.tar.gz`) and its SHA-256.
- [ ] A Java runtime that this Keycloak release supports, installed system-wide.
- [ ] Python 3.11 or later from the python.org installer. Homebrew's Python is refused,
      because the login that owns Homebrew could change it.
- [ ] The Python wheels. The installer never downloads, so fetch them now with that same
      Python. Every hash is checked:

```sh
<path to python3> -m pip download --only-binary :all: --require-hashes \
  -r deploy/kids-harness/requirements.txt -d ~/kids-wheels
```

## 3. Check, then dry-run

```sh
bash deploy/kids-harness/preflight.sh

set -- --owner-uid <owner uid> --bot-uid <bot uid> \
  --origin https://<host>.<tailnet>.ts.net \
  --keycloak-archive <path to archive> --keycloak-sha256 <sha256> \
  --java-home <path> --python <path to python3> --wheels ~/kids-wheels
bash deploy/kids-harness/install.sh "$@"
```

- [ ] `Tailscale funnel status` reports exactly `No serve config`. Empty or unfamiliar output
      cannot confirm local closure. The watchdog ends an armed window on unknown status.
- [ ] Preflight reports no `FAIL`. Before the installation it ends with `INCOMPLETE`, because
      the control state and the broker's private files do not exist yet.
- [ ] You have read every `would run` line.

## 4. Install, still stopped

In the same terminal:

```sh
sudo bash deploy/kids-harness/install.sh --apply "$@"
```

- [ ] Every verification line says `PASS`.

This creates three standard accounts without a usable password, installs everything
root-owned and leaves execution **closed**. Nothing is running, also after a reboot. You can
repeat it at any time. Every repeat closes execution again and ends an armed window.

A repeat keeps your `/opt/kids-harness/config/live.json`. Only `--replace-config` starts it over
from the example. The old file then stays beside it as `live.json.previous`.

## 5. Keycloak administrator and first start

The administrator exists only on this Mac. The edge has no route to administration.

```sh
cd /
sudo -u silexbroker env JAVA_HOME=/opt/kids-harness/java \
  /opt/kids-harness/keycloak/bin/kc.sh bootstrap-admin user

cd - && sudo bash deploy/kids-harness/install.sh --apply --start-services
```

- [ ] The installer pinned the signing keys and says the broker still needs its secret.

## 6. Broker secret, then start the broker

```sh
P=$(sudo sed -n 's/^PREFIX=//p' /opt/kids-harness/config/pins.conf)
kc() { (cd / && sudo -u silexbroker env JAVA_HOME=/opt/kids-harness/java \
  /opt/kids-harness/keycloak/bin/kcadm.sh "$@" --config /Users/silexbroker/private/kcadm.config); }

kc config credentials --server "http://127.0.0.1:8080/$P" --realm master --user <administrator>
ID=$(kc get clients -r silex-kids -q clientId=kids-broker --fields id --format csv --noquotes)
kc get "clients/$ID/client-secret" -r silex-kids --fields value --format csv --noquotes |
  sudo -u silexbroker sh -c 'umask 077; cat > /Users/silexbroker/private/introspection'

sudo bash deploy/kids-harness/install.sh --apply --start-services
sudo bash deploy/kids-harness/preflight.sh
```

- [ ] Preflight ends with `Preflight passed`. Run with sudo, it checks the secret, the signing keys
      and the database as the broker account. `INCOMPLETE` means that a required check did not run.
      A `SKIP` for Tailscale here means that root cannot read its status. The watchdog needs that,
      so step 8 would fail. `NOT READY` means that the control state is missing or damaged. That
      fails preflight, so repeat step 4.
- [ ] `curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8443/` prints `503`.

Delete `/Users/silexbroker/private/kcadm.config` when you finish administration.

## Moving an earlier installation from port 8443 to port 443

Muse's MCP client refuses any server port other than 443. Funnel therefore publishes the
harness on 443, and the public origin is `https://<host>.<tailnet>.ts.net` without a port.
The services on this Mac do not change: Keycloak stays on `127.0.0.1:8080`, the edge on
`127.0.0.1:8443` and the broker on `127.0.0.1:8791`. Funnel on 443 forwards to the edge on
`127.0.0.1:8443`.

If you installed before this change, the pinned origin, `live.json`, `keycloak.conf` and the
imported realm still name `:8443`. Keycloak imports the realm only once, so reinstalling does
not change the audience inside the running realm. Update it yourself, in the admin login:

1. Close everything and confirm Funnel is off:

   ```sh
   sudo /Library/PrivilegedHelperTools/com.silex.kidsharness.control KILL
   /Applications/Tailscale.app/Contents/MacOS/Tailscale funnel status
   ```

   It must print exactly `No serve config`. If an old mapping on 8443 is still there, run
   `Tailscale funnel --https=8443 off`, then `funnel reset` if it stays.

2. From your checkout of the merged change, move the origin. Do **not** pass
   `--replace-config`: the installer moves only the origin in the kept `live.json`, and
   `--replace-config` would throw away its reviewed settings.

   ```sh
   sudo bash deploy/kids-harness/install.sh --apply --start-services \
     --origin https://<host>.<tailnet>.ts.net
   ```

   It prints `moving the pinned origin` and `moved the origin in ... live.json`, rewrites
   `keycloak.conf` and the realm import file, and installs the new helper, watchdog and code.
   Leave out `--start-services` if the services were stopped.

3. Restart Keycloak so it reads the new public host name:

   ```sh
   sudo launchctl kickstart -k system/com.silex.kidsharness.keycloak
   ```

4. Change the audience in the imported realm. It is the mapper `resource audience` of the
   client scope `kids.tools`, not a setting of `muse-connector`. Use `kc` from step 6.

   ```sh
   P=$(sudo sed -n 's/^PREFIX=//p' /opt/kids-harness/config/pins.conf)
   S=$(kc get client-scopes -r silex-kids --fields id,name --format csv --noquotes |
     sed -n 's/,kids.tools$//p')
   kc get "client-scopes/$S/protocol-mappers/models" -r silex-kids
   ```

   Find the `id` of `resource audience`, then, with that id as `M`:

   ```sh
   kc get "client-scopes/$S/protocol-mappers/models/$M" -r silex-kids > audience-mapper.json
   ```

   In that file replace `:8443` in `included.custom.audience`, so it reads
   `https://<host>.<tailnet>.ts.net/$P/mcp`. Change nothing else, then:

   ```sh
   kc update "client-scopes/$S/protocol-mappers/models/$M" -r silex-kids -f audience-mapper.json
   kc get "client-scopes/$S/protocol-mappers/models/$M" -r silex-kids
   rm audience-mapper.json
   ```

5. Check:

   ```sh
   sudo grep '^ORIGIN=' /opt/kids-harness/config/pins.conf
   sudo grep '"origin"' /opt/kids-harness/config/live.json
   sudo grep '^hostname=' /opt/kids-harness/keycloak/conf/keycloak.conf
   sudo bash deploy/kids-harness/preflight.sh
   ```

   None of the three may contain `:8443`, and preflight must pass. The edge refuses to load a
   `live.json` whose origin still has a port.

The recorded staged pass no longer matches the changed files, so the public window stays NOT
READY. Finish `muse-connector`, then run steps 7 and 8 and record `STAGED-PASS` again.

## Everyday controls

```sh
KH=/Library/PrivilegedHelperTools/com.silex.kidsharness.control
sudo $KH STATUS
```

| Command | Who | Effect |
|---|---|---|
| `DISABLE-user-a`, `DISABLE-user-b` | owner, bot, broker | That user is refused. Existing sessions never work again |
| `KILL` | owner, bot, broker | Everything answers 503, also after a reboot. No existing session works again |
| `LOCKDOWN` | owner, bot, broker | `KILL`, plus Funnel off and services stopped. Reports what this Mac can see within 10 s |
| `CLEAR` | owner, with password | Removes `KILL` and `LOCKDOWN`. Still closed |
| `CLEAR-user-a`, `CLEAR-user-b` | owner, with password | Lets that user sign in again |
| `ARM-STAGING`, `ARM-PUBLIC` | owner, with password | Starts a 30-minute window, still closed. The deadline cannot move |
| `ARM-PERSISTENT` | owner, with password | Starts a window without a deadline, still closed. See "Persistent exposure, WO-11" |
| `REOPEN` | owner, with password | Lifts the stop. Persistent mode waits for a new mapping check and heartbeat |
| `DISARM` | owner, with password | Ends the window, timed or persistent: `KILL` and Funnel off |
| `STAGED-PASS` | owner, with password | Records that step 8 passed for this installation |

**A stop lasts longer than its marker.** The broker cancels all sessions and jobs of the affected
users once per stop, and remembers that across restarts. It catches up on a stop that came while it
was down. After you lift a stop, a new sign-in with both factors is needed. `CLEAR-user-a`,
`CLEAR-user-b` and `REOPEN` see to that themselves: they cancel the sessions again first, and lift
nothing if they cannot record it. If the broker cannot record a stop, it refuses every request.

**`LOCKDOWN` cannot prove that the outside is shut.** It reports `local closure` for the services,
the listeners and the Funnel mapping on this Mac, and always `external closure: UNVERIFIED`. If one
service does not stop, or a check fails or hangs, it says `NOT CONFIRMED` and names the part. The
shutdown does not wait for the stop to be recorded. That runs alongside and has its own line, which
says `NOT CONFIRMED` if it takes longer than about 9 seconds. Only a stalled drive can make the
command itself wait longer. Check from a phone on cellular data, outside the tailnet. If turning off
port 443 is not enough, `LOCKDOWN` and the watchdog run `funnel reset`, which also removes any other
Funnel or Serve mapping on this Mac.

After `LOCKDOWN` in a timed window, restart the services as described in step 9, item 6.
For a persistent window, follow "After `LOCKDOWN`" below.

Shell cannot check who is on the other end of a socket. The helper therefore runs through
sudo, limited to these fixed commands and to the three recorded UIDs. Worker accounts and
everyone else are refused. If `pins.conf` is missing, damaged or cannot be read in time, only
`KILL`, `LOCKDOWN` and owner `DISARM` still work, with the UIDs in the installed sudoers rule.
Missing or damaged control files mean closed.

## Finish Muse's client first

Do this before step 7, so that the drill and the staged tests cover exactly what you open later. The
callback address is your decision, see "Decide first". Use `kc` from step 6, and sign in again if
you deleted its file.

```sh
ID=$(kc get clients -r silex-kids -q clientId=muse-connector --fields id --format csv --noquotes)
kc update "clients/$ID" -r silex-kids -s 'redirectUris=["<exact callback>"]' -s enabled=true
kc get "clients/$ID" -r silex-kids --fields clientId,enabled,redirectUris
```

- [ ] The output shows the client enabled, with exactly the approved callback. Without a callback,
      stop here. Do not start step 7, and do not run or record the staged tests.

## 7. Kill-switch drill

**Opens Funnel for a few seconds. Needs your explicit go.** The edge answers 503 to everyone
during the drill, so no sign-in page or tool is reachable.

```sh
sudo $KH KILL
bash deploy/kids-harness/funnel-kill-drill.sh
bash deploy/kids-harness/funnel-kill-drill.sh --apply --host <host>.<tailnet>.ts.net
```

- [ ] The drill prints `LOCAL PASS` with a time of 10 seconds or less. This Mac cannot judge
      more than that, so the drill also prints `external closure: UNVERIFIED`.
- [ ] A phone on cellular data, outside the tailnet, cannot reach the address.

Do not continue without both. Passing the drill does not make the test window ready.

## 8. Staged tests, still without Funnel

**The WO-4 window must stay shut until the watchdog and staged tests 4, 5, 16 and 18 have
passed on this Mac.** `sudo $KH STATUS` shows this gate as `public window: NOT READY`. The
helper refuses `ARM-PUBLIC` and `ARM-PERSISTENT` until you record the result.

The watchdog is its own root service. It ends a timed window by writing `KILL` and turning Funnel
off, and repeats that until it is confirmed. It acts when the 30 minutes are over, when it was
restarted or silent for more than 10 seconds, and when Tailscale gives no clear answer. The edge
and the broker refuse everything without its fresh heartbeat.

**First prove the watchdog.** Funnel is briefly on, but the edge answers 503 to everybody.

```sh
sudo $KH KILL && sudo $KH ARM-STAGING
/Applications/Tailscale.app/Contents/MacOS/Tailscale funnel --https=443 http://127.0.0.1:8443
```

- [ ] Within about 10 seconds the mapping is gone from `Tailscale funnel status` and
      `sudo $KH STATUS` shows no armed window. If not, root cannot control Tailscale on this
      Mac. Run the emergency command and stop here.
- [ ] Run `sudo $KH ARM-STAGING` again, then
      `sudo launchctl kickstart -k system/com.silex.kidsharness.watchdog`. The window ends again.

**Then open a staging window.** It admits requests on this Mac only. If Funnel is turned on
meanwhile, the watchdog closes everything within seconds.

```sh
sudo $KH CLEAR && sudo $KH ARM-STAGING && sudo $KH REOPEN
H=<host>.<tailnet>.ts.net
P=$(sudo sed -n 's/^PREFIX=//p' /opt/kids-harness/config/pins.conf)
ask() {
  printf 'url = "http://127.0.0.1:8443/%s/mcp"\nheader = "Host: %s"\n' "$P" "$H" |
    curl -s -o /dev/null -w '%{http_code}\n' -H 'Content-Type: application/json' -d '{}' "$@" --config -
}
```

| Test | How | Pass |
|---|---|---|
| 4, one Funnel entry | The drill in step 7 | It printed `LOCAL PASS` |
| 5, sign-in | `ask`, then the token cases below | 401 without a token, and every case as listed |
| 16, rate limits | `for i in $(seq 40); do ask; done \| sort \| uniq -c`, then the lockout case below | At most 30 times 401, then 429 |
| 18, zero jobs | `for i in $(seq 5000); do ask; ask -H 'Authorization: Bearer x'; done \| sort \| uniq -c`, then the query below | Only 401 and 429. The query prints 0 |

```sh
(cd / && sudo -u silexbroker sqlite3 /Users/silexbroker/private/authorization.db 'select count(*) from jobs')
```

Token cases for test 5: expired, wrong audience, wrong issuer, unsigned and `alg=none` tokens
get 401. A valid token of a third, temporary realm user gets 403. Nobody can sign in without a
second factor. Lockout case for test 16: after repeated wrong passwords, Keycloak makes that user
wait.

**This package has no script for the token and lockout cases.** They need a test client that signs
in through the running Keycloak, without Funnel. The automated tests cover the token cases only
with made-up keys, which does not count here. If you cannot run these cases, do not record a pass.
The gate then stays NOT READY, as the design demands.

- [ ] `muse-connector` was final before the drill in step 7, and has not changed since.
- [ ] All four tests and both watchdog checks passed.
- [ ] `sudo $KH DISARM`, then `sudo $KH STAGED-PASS`.

`STAGED-PASS` is your signature, so the helper cannot check it. It holds for exactly the installed
code, settings and signing keys. Any change there takes it back.

**The helper cannot see a change inside Keycloak, and keeps saying READY.** After any later change
there, above all to `muse-connector`, its callback or a registration, the recorded pass is void. That
includes Muse registering itself. Repeat all of steps 7 and 8, and record `STAGED-PASS` again before
you arm a public window.

## 9. First test window, at most 30 minutes

**Needs your explicit go**, and `sudo $KH STATUS` must say `public window: READY`.

1. [ ] No client, callback or registration has changed since the drill in step 7, and the last
       command of "Finish Muse's client first" still shows the approved callback. Otherwise repeat
       steps 7 and 8, and record `STAGED-PASS` again.
2. [ ] `sudo $KH CLEAR`, then `sudo $KH ARM-PUBLIC`. **The 30 minutes start now and cannot be
       extended.** The harness is still closed.
3. [ ] In its own terminal, and never with `--bg`:

   ```sh
   /Applications/Tailscale.app/Contents/MacOS/Tailscale funnel --https=443 http://127.0.0.1:8443
   ```

4. [ ] `Tailscale funnel status` shows exactly one entry. Then `sudo $KH REOPEN`.
5. [ ] **At once, from outside the tailnet**, before anybody signs in:
   - Test 3: a port scan of the host name shows only 443. Other paths, Keycloak's `/admin` and
     the `master` realm answer 404.
   - Test 17: the bare address and random paths never reach a page.
   - Test 25: `sudo $KH LOCKDOWN`. The address is dead within 10 seconds, seen from outside.
6. [ ] If one of them fails, run `sudo $KH DISARM` and stop. If all three passed, go on inside
       the same 30 minutes:

   ```sh
   for s in keycloak broker edge; do
     sudo launchctl bootstrap system /Library/LaunchDaemons/com.silex.kidsharness.$s.plist
   done
   sudo $KH CLEAR
   ```

   Repeat step 3, then `sudo $KH REOPEN`.
7. [ ] Deliver the enrollment links (step 10).
8. [ ] Test sign-in, `ping`, refresh and `DISABLE-user-a`. Expect a new sign-in after 10
       idle minutes, after 30 minutes in any case, and after every stop.
9. [ ] Finish with `sudo $KH DISARM` and Ctrl-C, also when something failed.
10. [ ] Check from outside the tailnet that the address is dead.

## 10. Enrollment links

- Create each link only when its user is with you. It works once and expires after 15 minutes.
- Hand it over in person or in a private message. Never post it in a group, an issue or a log.
- The user sets a password and a TOTP app. Check that the right person enrolled.
- For a lost factor, disable the user, remove the old factor and issue a new link.

## Emergency

```sh
sudo /Library/PrivilegedHelperTools/com.silex.kidsharness.control LOCKDOWN
/Applications/Tailscale.app/Contents/MacOS/Tailscale funnel --https=443 off && /Applications/Tailscale.app/Contents/MacOS/Tailscale funnel reset
```

Run both, then check from outside the tailnet, on cellular data. `funnel reset` also removes any
other Funnel or Serve mapping on this Mac.

## Rollback

```sh
bash deploy/kids-harness/uninstall.sh
sudo bash deploy/kids-harness/uninstall.sh --apply
```

The script asks the installed code whether the last window is finished, and locks out every `ARM`
command until it ends. While a window is armed, being armed or not finished, or if the check cannot
run, it changes nothing and fails. Only then, disarm first with
`sudo /Library/PrivilegedHelperTools/com.silex.kidsharness.control DISARM`, wait ten seconds and
repeat. `DISARM` turns Funnel off, and like `LOCKDOWN` it may reset every mapping on this Mac. If that
does not help, the control state is damaged, the watchdog is not running or the installation is
incomplete. Repeat `install.sh --apply --start-services` first.

This removes the services, helper and sudoers rule. If a loaded service cannot be unloaded, or launchd
does not confirm that it is gone, the script stops before it removes any file, and you can repeat it.
It also stops if it cannot inspect Keycloak's enrollment data or verify the move to the broker home.
The home must resolve outside the installation on the same volume so the script can verify the
original directory by device and inode after the move. It keeps the accounts, homes, backups, logs
and the closed control directory. Add `--remove-accounts` to remove the accounts too. Their homes move
to `/Users/Deleted Users`. Decide that before you start: afterwards the installed code is gone, so a
second run cannot check and refuses.
The script never touches Funnel, it only prints the emergency command. After a confirmed disarm,
stopping the watchdog does not touch it either.

## Persistent exposure, WO-11

**Needs its own owner go**, after WO-10 has passed on the real system. A persistent window is a public
window without a deadline. It can survive a restart of the watchdog or the Mac. Every request
still needs a watchdog heartbeat at most 10 seconds old. Sign-in and all stops still apply.

### Before you start

- [ ] This release is installed with `--start-services`. Installing it changes the tested files, so
      steps 7 and 8 passed again afterwards and `STAGED-PASS` is recorded again.
- [ ] `sudo $KH STATUS` shows `public window: READY` and no armed window.
- [ ] The kill-switch drill in step 7 passed, seen from outside too.
- [ ] The Mac never sleeps: `pmset -g | grep '^ sleep'` shows 0. A gap over 10 seconds during
      steady monitoring ends the window on the next check.
- [ ] Tailscale starts without you after a restart and restores the background mapping.

### Turn it on

```sh
KH=/Library/PrivilegedHelperTools/com.silex.kidsharness.control
TS=/Applications/Tailscale.app/Contents/MacOS/Tailscale

sudo $KH CLEAR
sudo $KH ARM-PERSISTENT
$TS funnel --bg --https=443 http://127.0.0.1:8443
$TS funnel status
sudo $KH REOPEN
```

1. [ ] `ARM-PERSISTENT` has the same conditions as `ARM-PUBLIC`. The harness is still closed.
2. [ ] Here Funnel runs in the background, with `--bg` and exactly this target. Tailscale stores the
       mapping. Any other mapping, also one in the foreground, ends the window at once.
3. [ ] `funnel status` shows exactly one entry, `https://<host>.<tailnet>.ts.net` with `(Funnel on)`.
4. [ ] `REOPEN` comes last. Wait for the watchdog to confirm the one background mapping from
       port 443 to `http://127.0.0.1:8443` while open. Its check must start in a later second
       than the latest `REOPEN`. A check in the same second cannot admit anyone.

### Verify

Read `sudo $KH STATUS`. The `public window: READY` line only describes the prerequisites for arming.

| Armed window line | Meaning |
|---|---|
| `armed window: persistent, closed` | A stop is pending or the control state is invalid. Nobody is admitted. |
| `armed window: persistent, NO HEARTBEAT, every request is denied` | The harness is open but lacks a qualifying heartbeat. This can happen just after `REOPEN` or a restart. |
| `armed window: persistent, no deadline` | The watchdog check is fresh. Sign-in and individual stops still apply. |
| `armed window: closing, repeat DISARM` | The window is given up for good, but its closure is not confirmed yet. Nobody is admitted. |

- [ ] Check for `control: OPEN` and `armed window: persistent, no deadline`.
- [ ] From outside the tailnet, on cellular data, `https://<host>.<tailnet>.ts.net/x` answers 404, not
      503, and tests 3 and 17 of step 9 pass. On this Mac, the `ask` function of step 8 prints 401.
- [ ] After 35 minutes, all of this is still true.
- [ ] Run `sudo launchctl kickstart -k system/com.silex.kidsharness.watchdog`. Check for
      `no deadline` again once Tailscale confirms the mapping.
- [ ] Restart the Mac once while you are there, and check `STATUS` and the address again.
- [ ] Run `sudo $KH KILL`. Verify `persistent, closed` and a 503 response. Run `sudo $KH CLEAR`
      and `sudo $KH REOPEN`, then wait for `no deadline` again.

### After a restart

On an orderly stop the watchdog saves the arming second as the heartbeat before it exits.
The window stays armed and nobody is admitted during the gap, even on a one-second restart.
If the watchdog cannot confirm that write, it attempts to end the window. A crash can leave
the previous heartbeat valid until it is more than 10 seconds old or the replacement withdraws it.

The new watchdog checks that the heartbeat names the persistent window and falls between arming
and now. An open harness also needs a `REOPEN` in that interval. Before asking Tailscale, it
writes the arming second again. Admission requires a fresh heartbeat from after the last
`REOPEN`, issued after the new watchdog confirms the background mapping while open.

**Startup can take longer than 10 seconds.** Before its first usable answer the restarted watchdog
can wait while Tailscale starts or while an open harness has no mapping. Nobody is admitted during
that wait. The watchdog never turns Funnel on. While closed, either the expected mapping or an
empty configuration counts as an answer and the heartbeat stays at the arming second.

Every stop survives an orderly restart. After `KILL`, `LOCKDOWN` or `CLEAR` the harness stays closed
until your `REOPEN`, and a disabled user stays disabled until `CLEAR-user-a` or `CLEAR-user-b`.

**After a crash or a power cut, only a confirmed stop counts.** `KILL`, `LOCKDOWN` and `DISABLE-user-a`
or `DISABLE-user-b` print `recorded` only after the helper has read the stop back and macOS has reported
it stored on the drive itself (`F_FULLFSYNC`). The same holds for the record with which `DISARM` or the
watchdog gives a persistent window up. No software can prove that a drive keeps that promise.

If a stop prints `persistence NOT CONFIRMED` instead, a crash could undo it, and the persistent window
could open again by itself. Repeat the command until it prints `recorded`. If it does not, run `DISARM`
and the commands under "Emergency". `LOCKDOWN` turns Funnel and the services off in any case, and
reports that separately.

Everything else is saved without that guarantee. A power cut can undo a command that opens or arms
something, and the latest heartbeats. That leaves the harness closed or ends the window.

### Steady monitoring

After the first usable answer, the watchdog stops refreshing the heartbeat if Tailscale stops
answering or the mapping disappears while open. An earlier qualifying heartbeat can still admit
requests until it is more than 10 seconds old. A brief interruption can recover. A gap of more
than 10 seconds since the last successful check ends the window on the next watchdog check.
If the watchdog dies, the services still deny requests once the heartbeat expires.

At any stage, an unexpected mapping or unrecognized status ends the window on detection. So does
a changed, missing or unreadable window, or a backward clock jump detected by the watchdog.

The watchdog also needs `/opt/kids-harness/config/pins.conf` as the installer leaves it: a regular file of
root with mode 0600. Only root can open it, so the watchdog and the helper use it to lock the heartbeat.
Without it no heartbeat is written, and the window ends. The log then says `heartbeat_failed`.

### How it ends

| Event | Window | Funnel | To open again |
|---|---|---|---|
| `KILL` | Stays armed, closed | Stays on, the edge answers 503 | `CLEAR`, `REOPEN` |
| `LOCKDOWN` | Stays armed, closed | Off | The commands under "After `LOCKDOWN`" |
| `DISARM` | Ended | Off | Everything under "Turn it on" |
| The watchdog ends it | Ended, with `KILL` | Off | Find the reason in its log, then everything under "Turn it on" |
| `DISABLE-user-a`, `DISABLE-user-b` | Stays open for the other user | Stays on | `CLEAR-user-a`, `CLEAR-user-b` |

**To turn persistent mode off, run `sudo $KH DISARM`**, then check from outside the tailnet that the
address is dead. `KILL` is the faster stop, but it leaves the address reachable.

To prevent resumption, the helper retires the window or replaces the heartbeat with one that no
window accepts. The watchdog also tries to save a heartbeat from before arming when it ends a window.
Even if none of these writes can be confirmed, shutdown still attempts `KILL` and Funnel off. If
`DISARM` fails or the watchdog reports `closure_failed`, keep the stop in place and retry `DISARM`
before reopening.

**Before turning persistent mode on again after an unexpected closure**, read
`/var/log/kids-harness-watchdog.log` for the reason. Look at the events before `closed` or
`closure_failed`, such as `waiting_for_funnel`, `unexpected_funnel_status` or `unfinished_window`.
`control: KILL` with no armed window does not identify the cause. Resolve it and confirm closure
before repeating “Turn it on”. Restoring the mapping alone cannot revive an ended window.

Before you change `live.json`, a client in Keycloak or anything else that steps 7 and 8 cover, run
`DISARM`. Repeat these steps afterwards. `install.sh --apply` ends the window by itself. While the
mapping is on, preflight reports it as `FAIL`, because it checks a system without Funnel.

### After `LOCKDOWN`

Find out first why it was needed. Then start the services, and Funnel in the background again.
**Never use the foreground command of step 9 here.** It ends the persistent window at once.

```sh
KH=/Library/PrivilegedHelperTools/com.silex.kidsharness.control
TS=/Applications/Tailscale.app/Contents/MacOS/Tailscale

for s in keycloak broker edge; do
  sudo launchctl bootstrap system /Library/LaunchDaemons/com.silex.kidsharness.$s.plist
done
sudo $KH CLEAR
$TS funnel --bg --https=443 http://127.0.0.1:8443
$TS funnel status
```

- [ ] `funnel status` shows exactly one entry, `https://<host>.<tailnet>.ts.net` with `(Funnel on)`.
- [ ] `sudo $KH REOPEN`, then wait for `no deadline` in `sudo $KH STATUS`.

## Known limits

- Drift checks and the automatic level 2 and 3 triggers are not connected to the live
  services. Use the helper.
- A stop does not end the session inside Keycloak. The broker refuses it from then on, so it is
  useless for the harness. The broker recognizes a new sign-in by the `auth_time` claim, and refuses
  tokens without it. That Keycloak sends it is **[UNVERIFIED]**.
- Until Funnel is proven to overwrite client addresses, all visitors share one rate limit:
  30 requests and 5 sign-in steps per minute.
- Logs in `/var/log/kids-harness` are redacted and rate-capped, but not rotated.
- `LOCKDOWN` and the watchdog call the Tailscale command as root, which is **[UNVERIFIED]** for the
  macOS app. If it fails, `LOCKDOWN` says so and prints the emergency command, and no window can be
  armed. That Funnel status prints one `https://` line per entry is **[UNVERIFIED]** too. The drill
  fails if it does not.
- `LOCKDOWN` and the rollback take exit 113 from `launchctl print` to mean that a service is not
  loaded. That is **[UNVERIFIED]**. If it is wrong, `LOCKDOWN` says `NOT CONFIRMED` for a service that
  was already stopped, and the rollback removes no file.
- The watchdog looks every 2 seconds. Funnel can stay on for a few seconds after the deadline, but
  the edge and the broker refuse requests from the exact deadline on.
- The watchdog guards armed windows only. Without one it ignores a Funnel mapping, and the edge
  answers 503.
- That a background mapping survives a restart of this Mac, and that `funnel --https=443 off` removes it,
  is how the source of Tailscale 1.104 reads, but it is **[UNVERIFIED]** here. If `off` does not remove
  it, `DISARM`, `LOCKDOWN` and the watchdog run `funnel reset`, and report a failure if a mapping is
  still there.
- In which order macOS stops Tailscale and the watchdog is **[UNVERIFIED]**. If the watchdog observes
  a gap of more than 10 seconds during shutdown, it can end the window before the Mac restarts.
- Any account on this Mac can lock the control file `STATE`. While it does, every `ARM` command and the
  rollback refuse to start. Nothing opens that way, and every stop still works.
