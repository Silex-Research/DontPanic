# WO-1 Muse attach probe

WO-1 has **no auth** as a temporary, owner-approved-only exception. The random
prefix obscures the route and provides no authentication. Anyone with the URL
can call both tools. **Merging the PR does not authorize Funnel.** Funnel needs
the owner's explicit go for one 30-minute window. Approval expires with that
window. Never forward an orchestration service.

The standalone probe serves stateless Streamable HTTP with JSON responses,
no session ID and no event stream. It supports 2025-11-25 (default), 2025-06-18
and 2025-03-26. It rejects all batches with HTTP 400 and JSON-RPC -32600.
This deliberately deviates from 2025-03-26 so a batch cannot bypass the
global limit of 30 requests per minute. Limits are four concurrent requests,
4096 body bytes, five seconds of socket inactivity and ten seconds total.
Only `ping` and `echo` are available. Echo accepts 1–128 characters.

## Owner and bot

1. Before WO-1a, require green full pytest, Ruff and sanitization checks.
   In a throwaway environment use an official MCP SDK client locally to
   initialize, send initialized, list tools and call both tools. Selftest alone
   cannot prove interoperability. Obtain Sentinel audit, then record owner
   approval for the T2 PR, no-auth exception, public `<host>` on HTTPS 8443,
   any policy or certificate changes, private URL sharing with user-a and Muse,
   and the start and end of the single window.

2. From the repo root in a private shell with tracing disabled, choose a fresh
   challenge word distinct from the fixture text. Use an absent KILL file in
   an existing private directory. Keep this shell open for cleanup.

   ```sh
   export PYTHONPATH=scripts
   probe() { .venv/bin/python -m dontpanic_orchestrate.muse_broker "$@"; }
   export MUSE_PROBE_PREFIX="$(probe gen-prefix)"
   export MUSE_PROBE_KILL_FILE='/<private-directory>/KILL'
   printf 'Challenge word: '
   IFS= read -rs MUSE_PROBE_CHALLENGE
   printf '\n'
   export MUSE_PROBE_CHALLENGE
   unset MUSE_PROBE_ALLOWED_ORIGINS
   probe selftest
   ```

   Continue only if the challenge is nonempty and selftest passes. Start
   Python directly so the shell records the listener's PID.

   ```sh
   .venv/bin/python -m dontpanic_orchestrate.muse_broker serve --port 8791 &
   probe_job=$!
   ```

   The probe binds only to `127.0.0.1`. The default duration is 30 minutes
   (`--minutes` accepts 1–30). `--prefix-env` takes a variable name only.
   Absent Origin is allowed. Present origins must exactly match a member of
   the comma-separated allowlist, empty by default.

   Before restarting, check `lsof -nP -iTCP:8791 -sTCP:LISTEN` for any remaining
   listener and allow about 60 seconds for the port to clear. Each restart
   starts a new timer. Pass a reduced `--minutes` that fits within the original
   approved window, counting only whole minutes left after the wait. If less
   than a minute remains, do not restart.

3. Run `lsof -nP -iTCP:8791 -sTCP:LISTEN` and verify the PID matches
   `$probe_job` and `ps -p "$probe_job" -o command=` shows the probe. Stop if uncertain. Run these
   fixtures in the same shell. The URL goes to curl through stdin.

   ```sh
   local_probe() {
     printf 'url = "http://127.0.0.1:8791/%s/mcp"\n' "$MUSE_PROBE_PREFIX" |
       curl --noproxy '*' -si --config - -H 'Content-Type: application/json' \
         -H 'Accept: application/json, text/event-stream' --data-binary "$1"
   }
   local_probe '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-11-25","capabilities":{},"clientInfo":{"name":"tester","version":"1"}}}'
   local_probe '{"jsonrpc":"2.0","method":"notifications/initialized"}'
   local_probe '{"jsonrpc":"2.0","id":2,"method":"tools/list"}'
   local_probe '{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"ping","arguments":{}}}'
   local_probe '{"jsonrpc":"2.0","id":4,"method":"tools/call","params":{"name":"echo","arguments":{"text":"tester"}}}'
   curl --noproxy '*' -si http://127.0.0.1:8791/other
   ```

   Expect negotiation, empty 202, exactly two tools, a UTC pong, verbatim
   `tester` and empty 404, respectively. Confirm matching local log entries.

4. **Only on the owner's explicit go**, set a timer for the approved end and
   run in the foreground in a separate terminal.

   ```sh
   tailscale funnel --https=8443 http://127.0.0.1:8791
   ```

   Never use `--bg` or `--set-path`. The latter exposes the prefix in process
   arguments. Do not extend the window if setup consumed part of it.

5. Send `https://<host>:8443/<prefix>/mcp` privately to user-a. Send the fresh
   word privately only after attachment. Record the outcome without the URL,
   prefix, word or request bodies.

6. **Always close Funnel**, including on failure or expiry. Probe auto-shutdown
   does **not** close Funnel. In an emergency immediately run
   `touch "$MUSE_PROBE_KILL_FILE"` in the probe shell, then follow this step.
   Press Ctrl-C in the Funnel terminal and run

   ```sh
   tailscale funnel --https=8443 off
   tailscale funnel status
   ```

   Verify the mapping is gone and the URL is unreachable from outside the
   tailnet. In the original shell, if the probe job is still running, stop it.

   ```sh
   kill "$probe_job"
   wait "$probe_job"
   ```

   After `kill`, an exit status of 143 from `wait` is expected.

   Even after automatic expiry, run `lsof -nP -iTCP:8791 -sTCP:LISTEN` and
   confirm it prints nothing. Investigate any remaining listener before
   declaring shutdown complete. Discard the private URL and
   run `unset MUSE_PROBE_PREFIX MUSE_PROBE_CHALLENGE`. Never reuse the prefix.

## User-a on the phone

1. In Muse chat send “Create a Custom Connector for a new remote MCP server,
   then connect to it: Transport: remote streamable HTTP, URL:
   `https://<host>:8443/<prefix>/mcp`, Auth: none”. Alternatively use
   Settings > Connectors > Add custom connector if shown.
2. Ask “List this connector's tools.” Expect only `ping` and `echo`.
3. After attachment ask “Call echo with `<word>` and show the exact result.”
4. Report privately which route you used, tools seen, exact reply or error,
   time and app version. Hide the URL in screenshots.

**PASS** requires both the exact word returned by Muse and a corresponding
`tool=echo status=200 challenge=match` log entry. Otherwise record the failure
and pause follow-on work.
