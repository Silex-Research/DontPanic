# Disposable local runtime

This is inactive source for slice D. The checked-in catalog cannot start it. There is
no host inference client, service registration, installation command or public route.

## Boundaries

* B owns the protected Unix endpoints and mutual kernel peer checks. Run one trusted
  proxy per binding, separate from both worker UIDs. Only after scoped authorization
  and single-use redemption, call `LocalProxy.execute` with the validated worker frame
  and an independently obtained scheduler lease. Never deserialize a lease from worker
  input. The proxy checks the payload digest, turn, request, job, project, route slot,
  policy and principal again. It strips the capability and replaces correlation data
  with a fresh nonce for the VM.
* Run `Supervisor` in the independent control service. Its required `Controls` interface
  has no default implementation. C must atomically claim the exact lease across both
  users and all slots, check remaining reservations, and settle once. E and F must
  provide bounded, fresh health, profile-probe, exposure, epoch, window, stop,
  preemption and liveness verdicts even after broker loss. The independent inventory
  must include VZ helpers. Unknown emptiness requires quarantine. At delivery, serialize
  the final result commit with the same live revocation fence. A proposal still needs
  G's repository validation. No response from this runtime approves an edit.
* Supervisory pipes use four-byte big-endian lengths and strict UTF-8 JSON. The launcher
  forwards one guest readiness digest, one request and one response. Only the launcher
  emits the final unframed `X`, after VZ confirms the stopped state. Closing the separate
  pulse pipe or losing the parent triggers shutdown. A clean process exit, EOF and an
  independent empty inventory are also required. No exit marker can authorize a retry.
* The guest has a read-only SquashFS root and exactly one read-only weights volume.
  PID 1 mounts volatile state, applies cgroup v2 limits and a default-drop nftables
  policy, and observes actual API and runner socket inodes, UID and executable identity.
  Only the unprivileged bridge binds the guest vsock service at 5200. After binding,
  both services can create only IPv4 sockets. Only the bridge can initiate the fixed
  loopback chat request. The server's runner connections are limited to the private
  ephemeral range. There is no HTTP readiness call.

## Inputs for separately approved preparation

Use the reviewed build checkout and an isolated offline ARM64 Linux builder. Provide
an independently hashed `index.json` mapping every relative file under `sources/` to
`[mode, "sha256:…"]` (integer permission bits), a pinned policy and an empty destination
name on the same filesystem. Input directories are owner-controlled. Files must be
regular, singly linked and readable after conversion to root ownership. Ship no
credentials, logs, shells or extra services. The index must include all dependencies.

* `sources/base/` must supply the executables checked by `build_images.py`, their
  libraries, the Python standard library, libseccomp and the offline tokenizers
  package in `runtime/`. Use a matching pinned ARM64 kernel with built-in SquashFS,
  virtio block, vsock, devtmpfs automount, cgroup memory/swap and pids controllers,
  seccomp, proc TCP tables and nftables with connection tracking.
* Each `sources/{fast,code}/` has one native `store/` with the selected manifest and
  exactly its blobs, `tokenizer.json` and a reviewed `render.json`. The latter contains
  `template_digest`, `tokenizer_digest` and `fragments`, the three literal strings
  before, between and after the fixed system and user messages including special
  tokens and generation prefix. Qualify this projection against the exact native
  template and thinking mode. If it cannot render the two-message envelope exactly,
  keep the release closed. Use the same count for scheduling. Reject any disagreement
  before HTTP or with the returned native input count. Expected store bytes are the
  config and layer sizes summed once.
* The builder only prepares quarantine artifacts. Offline preparation requires local
  input pins and may precede approval of the resulting image hashes. Execution requires
  both reviewed flags and every pin. Independently bind the exact policy bytes, kernel,
  both slot images, base, signed launcher, profiles and probe to one release. Pin
  the signed binary after owner signing with hardened runtime and the supplied
  entitlements. Verify the effective signature, entitlements and access controls in
  staging. Restrict execution to the dedicated non-login launcher identity.
* The supervisor expects root-owned read-only artifacts below the fixed runtime root,
  plus `profiles/{user-a,user-b}/{worker,test}.sb`. Supply canonical immutable `ENTRY`
  and a private per-job `JOB` root to Seatbelt. Only the worker gets the pinned
  `PROXY` and `BROKER` socket paths. Start with closed descriptors, umask 077 and
  private home and temp inside the job. Run the compiled probe against synthetic
  canaries and sockets under each installed UID before any lease. Refuse failed or
  stale probes. The local tests use temporary roots under a single account.

The test suite exercises stub processes, fake HTTP, synthetic manifests and native
macOS profile enforcement. It does not certify signed execution, Linux boot, real
bindings, model compatibility, resource use, latency or shutdown of live VZ helpers.
Those remain owner-approved staging gates.

## Stop and recovery integration

The launchd plists here are disabled installation templates. Keep them outside
the ping-only installation. H supplies the restricted broker calls and process
adapters. I provisions the pinned accounts, binaries and protected directories.
The launcher unit owns the supervisor and drops privileges for the signed child.
Keep the independent guard running through lockdown.

* Bind the grant service to `StopFence` and `Containment` before accepting jobs.
  Pass the same containment callback and grant sweep to the live follower.
  Use the grant service's short `effect` transaction for final delivery, review
  selection and apply. Never wait for inference inside that transaction.
* For each attempt use `TurnControls` with a fresh `LeaseWatchdog`, separate
  broker and worker pulses and bounded calls. The test handle must cover the
  whole confined process group. Stop uses the existing single zero-keep-alive
  request, pipe closure and forced exit. Never send a second model request.
* Run `Inventory.sample` independently of the broker and launcher unit, with
  a trusted owner lookup and an observer covering guests, leases, descendants
  and forwarding. Only attest to an empty runtime after checking all of them.
  Reconcile abandoned attempts against that evidence before attesting to clean
  accounting. A missing sample, stale checkpoint or changed pins blocks local
  reopening. Exercise real cleanup and the ten-second limit in approved staging.
