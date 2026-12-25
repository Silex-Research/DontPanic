# Kids harness: live rollout checklist

For the owner, working in the admin login on the Mac Studio. Issue #155.

**Merging this package authorizes nothing.** Each part below needs your own go:

- **Installing** on the Mac (steps 1 to 6).
- **The kill-switch drill**, which opens Funnel for a few seconds (step 7).
- **The first test window** of at most 30 minutes, WO-4 (steps 8 and 9).
- **Persistent Funnel exposure, WO-11. This needs a separate owner go** after WO-10 has
  passed. Nothing here turns it on.

## What the bots prepared

| Piece | Where |
|---|---|
| Broker on `127.0.0.1:8791`, edge on `127.0.0.1:8443` | `muse_broker/live.py` |
| Keycloak realm and settings, no credentials | `deploy/kids-harness/keycloak/` |
| Installer, rollback, preflight, drill | `deploy/kids-harness/*.sh` |
| LaunchDaemons, all running as `silexbroker` | `deploy/kids-harness/launchd/` |
| Root kill-switch helper and its sudoers rule | `deploy/kids-harness/helper/` |

The live broker offers one tool, an authenticated `ping`. Building, projects and chat
history stay offline until isolated workers exist.

Nothing has been installed, and Keycloak has never run with this realm. Read the
[UNVERIFIED] items in `deploy/kids-harness/keycloak/README.md` before you start.

## Decide first

1. **How enrollment links reach the users.** Keycloak creates these links only by sending an
   e-mail, and this realm has no mail server on purpose. The package does not solve this.
   Suggested: a mail catcher bound to `127.0.0.1`, run by you only during enrollment.
2. **Which Keycloak release.** Choose one, and take its SHA-256 from the official release page.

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
  --origin https://<host>.<tailnet>.ts.net:8443 \
  --keycloak-archive <path to archive> --keycloak-sha256 <sha256> \
  --java-home <path> --python <path to python3> --wheels ~/kids-wheels
bash deploy/kids-harness/install.sh "$@"
```

- [ ] Preflight reports no `FAIL`.
- [ ] You have read every `would run` line.

## 4. Install, still stopped

In the same terminal:

```sh
sudo bash deploy/kids-harness/install.sh --apply "$@"
```

- [ ] Every verification line says `PASS`.

This creates three standard accounts without a usable password, installs everything
root-owned and leaves execution **closed**. Nothing is running, also after a reboot. You can
repeat it at any time. Every repeat closes execution again.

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

- [ ] `curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8443/` prints `503`.

Delete `/Users/silexbroker/private/kcadm.config` when you finish administration.

## Everyday controls

```sh
KH=/Library/PrivilegedHelperTools/com.silex.kidsharness.control
sudo $KH STATUS
```

| Command | Who | Effect |
|---|---|---|
| `DISABLE-user-a`, `DISABLE-user-b` | owner, bot, broker | That user gets 403 |
| `KILL` | owner, bot, broker | Everything answers 503, also after a reboot |
| `LOCKDOWN` | owner, bot, broker | `KILL`, plus Funnel off and services stopped, with proof within 10 s or a clear failure |
| `CLEAR` | owner, with password | Removes `KILL` and `LOCKDOWN`. Still closed |
| `CLEAR-user-a`, `CLEAR-user-b` | owner, with password | Lets that user back in |
| `REOPEN` | owner, with password | Opens for 30 minutes, then closes itself |

`REOPEN` is refused while the harness is open, so a window cannot be extended. For a new one
run `KILL`, `CLEAR`, `REOPEN`. `STATUS` keeps saying `OPEN` after the 30 minutes, so look at
the "last reopened" line too. After `LOCKDOWN`, also start the services again (step 5).

Shell cannot check who is on the other end of a socket. The helper therefore runs through
sudo, limited to these fixed commands and to the three recorded UIDs. Worker accounts and
everyone else are refused. Missing or damaged control files mean closed.

## 7. Kill-switch drill

**Opens Funnel for a few seconds. Needs your explicit go.** The edge answers 503 to everyone
during the drill, so no sign-in page or tool is reachable.

```sh
sudo $KH KILL
bash deploy/kids-harness/funnel-kill-drill.sh
bash deploy/kids-harness/funnel-kill-drill.sh --apply --host <host>.<tailnet>.ts.net
```

- [ ] The drill prints `PASS` with a time of 10 seconds or less.
- [ ] A phone on cellular data, outside the tailnet, cannot reach the address.

Do not continue without both.

## 8. First test window, at most 30 minutes

**Needs your explicit go.** Prove the [UNVERIFIED] token and login items locally first.

1. [ ] Add Muse's exact callback to `muse-connector` and enable that client.
2. [ ] `sudo $KH CLEAR`, then `sudo $KH REOPEN`. The 30 minutes start now.
3. [ ] In its own terminal, and never with `--bg`:

   ```sh
   /Applications/Tailscale.app/Contents/MacOS/Tailscale funnel --https=8443 http://127.0.0.1:8443
   ```

4. [ ] Deliver the enrollment links (step 9).
5. [ ] Test sign-in, `ping`, refresh and `DISABLE-user-a`. Expect a new sign-in after 10
       idle minutes, and after 30 minutes in any case.
6. [ ] Stop with Ctrl-C, then `sudo $KH KILL`, then run the emergency command below.
7. [ ] Check from outside the tailnet that the address is dead.

The edge refuses requests after 30 minutes by itself. **It does not turn Funnel off.** You do.

## 9. Enrollment links

- Create each link only when its user is with you. It works once and expires after 15 minutes.
- Hand it over in person or in a private message. Never post it in a group, an issue or a log.
- The user sets a password and a TOTP app. Check that the right person enrolled.
- For a lost factor, disable the user, remove the old factor and issue a new link.

## Emergency

```sh
sudo /Library/PrivilegedHelperTools/com.silex.kidsharness.control LOCKDOWN
/Applications/Tailscale.app/Contents/MacOS/Tailscale funnel --https=8443 off && /Applications/Tailscale.app/Contents/MacOS/Tailscale funnel reset
```

Run both. `funnel reset` also removes any other Funnel or Serve mapping on this Mac.

## Rollback

```sh
bash deploy/kids-harness/uninstall.sh
sudo bash deploy/kids-harness/uninstall.sh --apply
```

This removes the services, helper and sudoers rule. It keeps the accounts, their homes, the
logs, the closed control directory and a private copy of Keycloak's data. Add
`--remove-accounts` to remove the accounts too. Their homes move to `/Users/Deleted Users`.
Rollback never touches Funnel, it only prints the emergency command.

## Persistent exposure, WO-11

**Do not do this as part of this rollout. It needs a separate owner go on its own issue**,
after WO-10 has passed on the real system. The 30-minute limit is `window_minutes` in the
root-owned `live.json`. Removing that limit is the technical step WO-11 will cover.

## Known limits

- Drift checks and the automatic level 2 and 3 triggers are not connected to the live
  services. Use the helper.
- `DISABLE` and `KILL` block every request but do not end the Keycloak session. After you
  clear them, a session younger than 30 minutes works again. End it in Keycloak if needed.
- Until Funnel is proven to overwrite client addresses, all visitors share one rate limit:
  30 requests and 5 sign-in steps per minute.
- Logs in `/var/log/kids-harness` are redacted and rate-capped, but not rotated.
- `LOCKDOWN` calls the Tailscale command as root, which is **[UNVERIFIED]** for the macOS app.
  If it fails, the helper says so and prints the emergency command.
