# Kids harness: live rollout checklist

For the owner, working in the admin login on the Mac Studio. Issue #155.

**Merging this package authorizes nothing.** Each part below needs your own go:

- **Installing** on the Mac (steps 1 to 6).
- **The kill-switch drill and the watchdog check**, which open Funnel for a few seconds
  (steps 7 and 8).
- **The first test window** of at most 30 minutes, WO-4 (steps 9 and 10). It is blocked until
  the staged tests in step 8 have passed.
- **Persistent Funnel exposure, WO-11. This needs a separate owner go** after WO-10 has
  passed. Nothing here turns it on.

## What the bots prepared

| Piece | Where |
|---|---|
| Broker on `127.0.0.1:8791`, edge on `127.0.0.1:8443` | `muse_broker/live.py` |
| Keycloak realm and settings, no credentials | `deploy/kids-harness/keycloak/` |
| Installer, rollback, preflight, drill, staged sign-in tests | `deploy/kids-harness/*.sh` |
| LaunchDaemons for Keycloak, edge and broker, running as `silexbroker` | `deploy/kids-harness/launchd/` |
| Root watchdog that ends a window by itself | `muse_broker/funnel_watchdog.py` |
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
| `REOPEN` | owner, with password | Admits requests until the armed deadline |
| `DISARM` | owner, with password | Ends the window early: `KILL` and Funnel off |
| `STAGED-PASS` | owner, with password | Records that step 8 passed for this installation |

**A stop lasts longer than its marker.** The broker cancels all sessions and jobs of the affected
users once per stop, and remembers that across restarts. It catches up on a stop that came while it
was down. After you lift a stop, a new sign-in with both factors is needed. `CLEAR-user-a`,
`CLEAR-user-b` and `REOPEN` see to that themselves: they cancel the sessions again first, and lift
nothing if they cannot record it. If the broker cannot record a stop, it refuses every request.

**`LOCKDOWN` cannot prove that the outside is shut.** It reports `local closure` for the services,
the listeners and the Funnel mapping on this Mac, and always `external closure: UNVERIFIED`. The
time includes recording the stop. If one service does not stop, or a check fails or hangs, it says
`NOT CONFIRMED` and names the part. Check from a phone on
cellular data, outside the tailnet. If turning off port 443 is not enough, `LOCKDOWN` and the
watchdog run `funnel reset`, which also removes any other Funnel or Serve mapping on this Mac.

After `LOCKDOWN`, also start the services again (step 9, item 6).

Shell cannot check who is on the other end of a socket. The helper therefore runs through
sudo, limited to these fixed commands and to the three recorded UIDs. Worker accounts and
everyone else are refused. Missing or damaged control files mean closed.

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
- [ ] You have decided about the introspection setting of `kids-broker`, the known blocker in step 8.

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
helper refuses `ARM-PUBLIC` until you record the result.

The watchdog is its own root service. It ends a window by writing `KILL` and turning Funnel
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
| 5, sign-in | `staged-auth-tests.sh`, see below | `ALL PASS` |
| 16, rate limits | `for i in $(seq 40); do ask; done \| sort \| uniq -c`, then the lockout case of `staged-auth-tests.sh` | At most 30 times 401, then 429, and `ALL PASS` |
| 18, zero jobs | `for i in $(seq 5000); do ask; ask -H 'Authorization: Bearer x'; done \| sort \| uniq -c`, then the query below | Only 401 and 429. The query prints 0 |

```sh
(cd / && sudo -u silexbroker sqlite3 /Users/silexbroker/private/authorization.db 'select count(*) from jobs')
```

**`staged-auth-tests.sh` runs the token cases of test 5 and the lockout case of test 16.** Run it
while the staging window is open and Funnel is off. The edge answers 401 in a public window as well,
so the script reads the helper's `WINDOW` marker and refuses anything but an open staging window. It
checks the marker and Funnel again before every request, and once more at the end. If the window ends,
or Funnel is on or its status unreadable, it stops at once, deletes its users and reports
`NOT PASSED`. It needs exactly one callback in `muse-connector`, and a valid administrator sign-in, so
repeat `kc config credentials` from step 6 if yours has ended. It refuses a `kcadm.config` for any
server but `http://127.0.0.1:8080/<prefix>`, and a `PREFIX` in `pins.conf` that is missing or
malformed. Without `--apply` it only prints its plan.

```sh
bash deploy/kids-harness/staged-auth-tests.sh
sudo bash deploy/kids-harness/staged-auth-tests.sh --apply
```

It takes about six minutes, because it waits until a real token has expired. Start it with at least
ten minutes left in the window. It prints one `PASS` or `FAIL` line for each case:

| Case | Pass |
|---|---|
| No token | 401 |
| Right password of a user without a second factor | Keycloak answers 400 with its own refusal, and issues no code |
| Valid token of a third, temporary realm user | 403 |
| That token unsigned, and with `alg=none` | 401 |
| That token changed to another audience, and to another issuer | 401 |
| Real token requested without `kids.tools`, so without the harness audience | 401 |
| The third user's unchanged token, expired | 403 shortly before its expiry, 401 after it |
| Lockout after 5 wrong passwords | Keycloak reports the user as disabled and refuses the right password too |
| Zero jobs | 0 before and after |

The script signs in as `muse-connector` with PKCE, reads the redirect to its callback and never
follows it. The third user's token and the one without the audience are signed by Keycloak. The
unsigned, `alg=none`, other audience and other issuer tokens are changed copies. A changed claim
breaks the signature, so those two cases show that changed tokens are refused, not which check
refused them. Keycloak's fixed host name never signs for another issuer.

The third user's token must have the header type that `broker.token_type` in `live.json` names,
`at+jwt` or `JWT`.

It creates three users named `staged-test-…`. The script itself keeps their passwords, TOTP secrets,
codes and tokens in memory, and writes them to no file and no output. **Keycloak does write to disk.**
It runs with `db=dev-file`, so its local database holds the credentials of these users, including the
TOTP secrets, while the users exist. That they were deleted does not prove that no trace is left in
the database file. `kcadm` keeps your administrator session in `kcadm.config`, see step 6.

An exit trap deletes the users after a normal end, an error, Ctrl-C (`SIGINT`) or `SIGTERM`. It then
asks Keycloak again, and says `TEMPORARY USERS MAY REMAIN` unless none is left. It also says so if
creating a user timed out and that user was never found, because Keycloak may still add it later.
Then look again with the first command below. Nothing can catch `SIGKILL` or a power failure. After
those, the users stay in the realm until the next run, which deletes them before it looks at the
window. That run needs Keycloak running, a valid administrator sign-in and Funnel off. You can also
delete them by hand, with `kc` from step 6:

```sh
kc get users -r silex-kids -q username=staged-test- --fields id,username --format csv --noquotes
```

**Check every listed name before you delete anything.** Keycloak's `-q username=` is a substring match,
so the list can contain other users, such as `my-staged-test-user`. Delete an ID only if its username
matches `^staged-test-[0-9a-f]{16}$` exactly, so `staged-test-` and 16 characters from `0-9a-f`:

```sh
kc delete "users/<id>" -r silex-kids
```

Only one run can go at a time. A second one stops before it asks Keycloak anything, so it cannot
delete users that the first one still needs.

The script changes no client, flow or realm setting. To check the clients, it prints two SHA-256
values before and after, and fails if one differs: one over `muse-connector`, one over the list of all
clients in the realm. Each covers the full JSON that Keycloak's Admin API returns to your
administrator account. Equal values show that these answers were the same before and after the run.
They do not cover a client or setting that the API leaves out, because of an error or because the
account may not see it. They also say nothing about flows, client scopes, users or other realm
settings. `STAGED-PASS` does not cover those either: its digest is over installed files, not over
anything inside Keycloak.

These sign-ins also leave traces in two kinds of logs. Keycloak's event log records metadata such as the time, the
client, the temporary user, the address and the IDs of the session and tokens, and also that the users
were created and deleted. The request logs of the edge and the broker record the time, method, route,
status and duration of a call. Each service writes at most 300 log lines per minute, the last one
`log_capped`, and drops the rest. The 10,000 calls of test 18 exceed that, so do not count calls in
these logs. None of these logs records a password, a code or a token itself.

**Running it does not void `STAGED-PASS`**, because it changes neither the installation nor a client.
It still belongs here, before you record the pass. After `NOT PASSED`, do not record one. If it
reports a changed client, a pass recorded earlier is void as well.

**Known blocker: from 26.6.2 on, Keycloak introspects a token only for clients in its audience.** The
audience here is the MCP address alone, without `kids-broker`. Keycloak then calls every token
inactive, the broker answers 401 to everybody, and the third-user case fails. `keycloak.log` shows
`INTROSPECT_TOKEN_ERROR` with the reason. The fix changes `kids-broker`, so it is your decision and
the script does not make it. Keycloak 26.8.4 has this setting for it, which is deprecated:

```sh
ID=$(kc get clients -r silex-kids -q clientId=kids-broker --fields id --format csv --noquotes)
kc update "clients/$ID" -r silex-kids \
  -s 'attributes."allow.token.introspection.without.audience.check"=true'
```

It does not widen what the broker accepts, because the broker compares the audience itself before it
asks Keycloak. Like every change inside Keycloak, it belongs before step 7.

If you cannot run these cases, do not record a pass. The gate then stays NOT READY, as the design
demands.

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

The script asks the installed code whether the last window is finished, and locks out `ARM-STAGING` and
`ARM-PUBLIC` until it ends. While a window is armed, being armed or not finished, or if the check cannot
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

**Do not do this as part of this rollout. It needs a separate owner go on its own issue**,
after WO-10 has passed on the real system. No setting allows it: the helper arms 30 minutes at
most, and the watchdog ends every window. WO-11 has to change both in a reviewed release.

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
