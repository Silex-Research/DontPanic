# `silex-kids` realm

`silex-kids-realm.json` holds the whole sign-in policy for the kids harness and no
credentials. `install.sh` replaces the sample origin, URL prefix and user IDs, then
Keycloak imports the file on its first start. Later starts skip a realm that exists, so
changing this file does not change an imported realm.

**Nothing here has run against Keycloak yet.** The field names were written for the 26.x
series from knowledge, without a server or network access. No exact release has been chosen:
the pin is the archive SHA-256 you pass to `install.sh`. Items marked **[UNVERIFIED]** must
be proven on that exact release before WO-4. Where a guess is wrong, the broker is built to
refuse the token rather than accept a weaker one.

## Settings

| Setting | Value | Why |
|---|---|---|
| `registrationAllowed`, `resetPasswordAllowed`, `identityProviders`, `smtpServer` | off, off, none, none | No self-registration, no e-mail recovery, no external sign-in |
| `users` | `user-a`, `user-b` | Exactly two ordinary users, no roles, empty `credentials` |
| `requiredActions` per user | `UPDATE_PASSWORD`, `CONFIGURE_TOTP` | Both happen through the enrollment link. WebAuthn is available as an additional factor, and is not forced because its page needs script files that the edge does not allow yet |
| `ssoSessionIdleTimeout`, `clientSessionIdleTimeout` | 600 s | Ten-minute idle limit |
| `ssoSessionMaxLifespan`, `clientSessionMaxLifespan` | 1800 s | See below |
| `accessTokenLifespan` | 300 s | The broker refuses anything longer |
| `revokeRefreshToken`, `refreshTokenMaxReuse` | on, 0 | Every refresh token works once |
| `actionTokenGeneratedByAdminLifespan` | 900 s | Enrollment links die after 15 minutes |
| `bruteForceProtected`, `failureFactor` | on, 5 | Waits grow from 1 to 15 minutes. No permanent lockout, so nobody can lock a user out for good |
| `passwordPolicy` | 14 characters, not the username | Applies when the user sets a password |
| `browserSecurityHeaders.referrerPolicy` | `same-origin` | Keycloak's default `no-referrer` makes browsers send `Origin: null` with the login form, and the edge rejects that **[UNVERIFIED]** |

### Fresh sign-in at least every 30 minutes

The session itself ends after 1800 seconds, however active it is. Refresh tokens end with
it. The browser flow also has no cookie step, so every new sign-in asks for the password
and a second factor. The broker enforces the same two limits on its own.

### Browser flow

`kids-browser` requires the password form, then one of OTP or WebAuthn. Neither factor can
be set up from this flow. Knowing only the password therefore cannot add a factor
**[UNVERIFIED]**. All flows the harness does not use (registration, direct grant, reset,
first broker login, docker) are bound to `kids-closed`, which always denies **[UNVERIFIED]**.

### Token content **[UNVERIFIED]**

The broker needs all of these in the access token:

- `aud` equal to the MCP address, `scope` equal to `kids.tools`, plus `sid` and `azp`.
- `acr` equal to `kids-mfa`, mapped from level 1. This realm reaches level 1 only through
  password plus second factor.
- `amr` with `pwd` and `otp` or `hwk`, from the reference values on each flow step.
- Header type `at+jwt`, from the `access.token.header.type.rfc9068` client attribute. If the
  release cannot do this, set `token_type` to `JWT` in `live.json`.
- `iat` and `exp` as integers, at most 300 seconds apart. Keycloak may leave out `nbf`, which RFC
  9068 allows. The broker then counts the token from `iat`, which must not be in the future. An
  `nbf` that is present is still enforced. Introspection must agree with the token: if it reports
  an `nbf` that the token lacks, the broker refuses.
- `auth_time`, from the session note, and unchanged in a refreshed token. After a stop, it is how the
  broker tells a new sign-in from an old session that only refreshed its token. The broker refuses
  every token without it.

## Clients

| Client | State | Notes |
|---|---|---|
| `muse-connector` | public, PKCE S256, **disabled**, no callback | Needs no secret, so it can be registered ahead of time. Muse's exact callback address is not known yet. Add it and enable the client before the staged tests |
| `kids-broker` | confidential, introspection only | The file has no secret. Keycloak should generate one at import **[UNVERIFIED]** |

Muse's callback and how the enrollment links reach the users are the owner's decisions. See "Decide
first" in `docs/KIDS_HARNESS_LIVE_ROLLOUT.md`.

## Dynamic client registration

Closed twice. The edge answers 403 on the registration route. In the realm, the anonymous
policies trust no host and allow zero clients.

Prefer `muse-connector`. If Muse can only register itself, the owner can open one window of
at most ten minutes:

1. Put Muse's exact callback in `dcr_callbacks` in `live.json`.
2. In Keycloak, add `127.0.0.1` as a trusted host, turn off client URI matching and raise the
   client limit by one. All requests arrive from the edge, so Keycloak sees only loopback.
3. Stop the edge daemon. Run the edge by hand as `silexbroker` with `--dcr-window-seconds 600`.
   It admits one registration with exactly the reviewed metadata, then refuses more.
4. Stop it, undo step 2, add the new client ID to `clients` in `live.json`, start the daemon.

The window ends with the process. No file can leave it open. A registration changes the clients, so
repeat steps 7 and 8 of the rollout guide with the new client, and record `STAGED-PASS` again, before
anybody uses it.

`install.sh` keeps an installed `live.json` on every later run, so these edits survive. Only
`--replace-config` starts over from the example. Each edit takes back the helper's `STAGED-PASS`.

## Edge routes for the login pages

`reviewed_routes` in `live.json` lists sign-in, required actions, enrollment links and
consent. Stylesheets and scripts are missing on purpose: their paths contain a value that
depends on the release. Until the exact paths are added, pages appear unstyled and WebAuthn
cannot work. TOTP should not need them **[UNVERIFIED]**.
