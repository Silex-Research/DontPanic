# A local model lane for Meta Muse

DontPanic #200 · 2027-01-01 · Architecture decision and implementation plan  
Owner card `t990s4940` approved adding the lane and retaining the 85% subscription cutoff. This document authorizes no installation, download, exposure, deployment or merge.

**Outcome.** user-a and user-b can ask questions, plan work and get small, tested patch proposals on the Studio even when subscription work is unavailable. Claude builds larger changes. Codex independently reviews changes before approval. A local-only request remains local through retries, child tasks and review.

**Decision.** Run one disposable, offline ARM64 Linux VM per model turn, with a private Ollama process inside. Keep the existing host service out of the data path. A trusted proxy accepts typed operations and returns text or proposed edits. This gives us a fixed memory allocation, an independently stoppable process tree and a clear point at which to discard KV state. Budget for CPU inference and cold starts. Release depends on measurements in §10. If they fail, keep the feature off and revisit the runtime. Never fall back silently to the shared host daemon.

## Evidence and boundaries

Inspected the supplied issue receipt and checkout at `18af7ba` (also the local main and feature tips). Paths below are relative to that checkout. **B** means `scripts/dontpanic_orchestrate/muse_broker/`, **D** means `deploy/kids-harness/`.

- Local history contains WO-2 through WO-10 and the live rollout through #173. In B, `live.py` filters MCP to authenticated ping, supplies empty tool policy and operations, and uses an ephemeral signing ring. `live_http.py` forwards with a 10-second timeout. The installer defines distinct worker accounts. Code presence proves neither installed worker isolation nor a live Claude/Codex execution path. `ordinary_tools.py`, `threads_dashboard.py` and `release_controls.py` depend on fake registries. `fake_backend.py` models cloud selection, local minutes and synthetic PRs. None is a production execution backend.
- `executors/ollama_cli.py` passes prompts in argv and restricts roles to read-oriented audit work. Leave that restriction intact. AFW-011's audit-only OpenAI-compatible core is visible on a separate local branch at `9eca0a8`, absent from this checkout. AFW-012 at `2195363` supplies standalone presets and family data in `examples/lane-runner/local-presets/`. Reuse the strict parsing and unknown-family denial ideas. This lane needs native lifecycle controls and no API credentials.
- Read-only host checks showed M5 Ultra, 36 CPUs, 256 GiB unified memory and 246 GiB available. Five-minute load was 26.03 at one instant. The Homebrew symlink points at 0.40.21. The LaunchAgent declares loopback port 11434, keep-alive 24h and context 65536. `ollama list` answered on loopback and `ollama show` confirmed the installed model in §8. These checks do **not** prove exclusive bind, active supervisor identity, actual runtime settings, current Funnel state or effective sandbox policy. No service control, generation, model transfer or live exposure check was performed.
- The base file `~/silex/repos/silex-ops/tools/lane-runner/lanes.json` has local disabled, cap 1 and review/lint/docs capabilities. That scheduler has separate policy and overrides. Leave its family state unchanged. Two important mismatches are the audit order (§7) and global stop handling (§6).

## 1. Request path, capabilities and patch application

1. Keep the existing edge, OAuth resource, rate limits, redaction, exposure window and stop checks. In `Broker._route`, retain verified principal and epoch through a scoped MCP adapter. Replace the probe-only dispatch **only behind a release flag**. Intersect enabled tools, client scope and principal policy on listing and calling. Initially expose ping, `ask`, `list_projects`, `start_task`, `task_status`, `task_result`, `cancel_task` and `my_usage` for provisioned private projects. No raw model, URL, shell, file, management or publishing tool. Keep unconfigured installations ping-only.
2. Validate `contracts.py` arguments before resolving the principal's project/thread and idempotency key. Store prompts through WO-7, use generic titles and scope any context to that project and approved files. For projectless `ask`, provision one distinct private scratch project per principal with a pinned registry entry and **only** `model_infer` permission. No repo reads or writes there. The record sentinel for unscoped prompts is not a valid routing shortcut.
3. Return queued task IDs promptly. Preserve the existing `ask` success schema. Use a live, versioned pending response for slow asks with a job ID and polling instructions, advertised in the MCP output schema. Enqueue once, wait at most 2 s outside all locks, then poll `task_status` and retrieve the original answer shape via a typed answer variant of `task_result`. Keep the old task page variant for builds and add a text variant for plans/reviews. Bind every page and cursor to the actor and job. Retries return the same job or completed answer. Never invent a PR, approval or completed status to fit the old shape.
4. The broker freezes an authorized sequence in `authz_service.py` with operation, role, route slot, config digest, cloud ceiling, allowed context, project, job, thread, epoch and expiry. Extend `submit` and `_active` to support an ask-only grant independently of `start_task`. Map design/research to plan, review to audit and build to build. Add an explicit versioned broker-to-worker infer start for asks. Preserve v1 strict parsing. Issue a separate audience-bound dispatch capability for broker-to-worker commands, including stage/apply, ahead of `start_worker` by the pinned worker UID. Keep worker capabilities limited to the authorized bot sequence. Reject extra turns or changed payloads.
5. Route via `lane_registry.py` and both directions of `lane_protocol.ProtocolDispatcher`. Verify kernel peer IDs on both ends, principal, repository, role, cloud permission, usage, stop generation and auth on every call including replay. Use `issue_step`, `check` and single-use `redeem` for the exact operation, turn and canonical payload digest. Resolve routing from the trusted grant, never the prompt. On a cache miss take an atomic reservation and execution claim before spending. Redeem immediately before dispatch. Abort and release unused capacity on failure. Persist the claim across crashes. An ambiguous spent turn needs reconciliation, never an automatic second inference.
6. The bot-side proxy maps `model_infer(prompt)` to an answer, `model_plan(context)` to a plan, `model_patch(base_digest, context)` to a candidate and `model_audit(context)` to advisory findings. Validate a closed result schema per operation in addition to the existing response envelope, correlation IDs and 128 KiB frame limit. Reject truncation, invalid encoding, duplicate fields and unexpected tool calls. The model has **no agent loop**. It cannot call tools, execute code, fetch context or direct the next operation.

### A proposed edit becomes a tested change

- A trusted repo adapter resolves the pinned repository and commit. Use `repo_read`, `repo_transfer.TransferManifest` and `RepoTransferReceiver` for bounded, verified chunks. Check principal, project, job, repo, commit and final SHA-256 before `stage_manifest`. Materialize only approved regular files in a fresh private tree. Build a canonical sorted manifest of paths, modes and preimage digests, including the commit in its aggregate digest. Supply only the necessary excerpts and opaque file handles to inference.
- Require structured replacements for existing files only, one or two allowlisted UTF-8 files, at most 16 KiB combined replacement bytes and 100 added plus removed lines, subject to the smaller actual output-token limit. Resolve handles server-side, reject duplicates and unchanged/no-op outputs. Construct `FileChange` objects with trusted paths, original modes and original SHA-256 values. Require `PatchValidator(base, symlinks=..., protected=...).validate(PatchSet(...))`. Block secrets, protected prefixes, case/Unicode collisions, symlinks, hard links, special files, executable changes, dependency manifests and automation. Do not feed model text to a shell or patch utility. If diff input is added later, require `validate_unified_diff` plus exact hunk application and final PatchSet validation.
- Save an immutable candidate under an opaque `patch_id` bound to actor, job, repo, base, content digest, policy and generation. Broker sends `apply_patch(patch_id, base_digest)` to the same worker. Reopen relative to pinned directory descriptors without following links, rehash every preimage and revalidate. Write into a new private staging tree, verify its entire delta and atomically select it only if the base still matches. A stale head, cancellation or failed check leaves the old tree intact. Run approved offline tests and deterministic security pre-scan in a separate confined process with no sockets, credentials or network. Bound CPU, disk, output and time. Discard failing trees.
- Return a private preview or hold it for independent review. Approval binds to the tested tree and current base (§7). Only an independently authorized repository operation could later use `repo_branch_update` or `repo_create_pr` with the identical evidence. Neither operation, nor ship or merge, is implied by inference or staging.

## 2. Isolation of user-a and user-b

| Boundary | Enforced policy |
|---|---|
| Worker | Two non-login macOS accounts with distinct nonzero UIDs, distinct from broker, proxy and owner. Pin each UID, organization, installation, repo set, policy digest and commit in its one `LaneBinding`. Local is a provider within that binding. Never add a third shared worker. |
| IPC | Separate broker-to-worker and worker-to-proxy Unix sockets for each principal in protected directories. Owner-controlled parents, restrictive per-endpoint ACLs, no world access. Verify peer credentials on accept and connect using the kernel. Reject swapped sockets, writable parents and unknown UIDs. Restrict worker authorization RPC to its own job and permitted operations. |
| Files | Per-UID private root (0700), per-job workspace, tmp and home, umask 077, quotas, clean environment and closed inherited descriptors. No sibling data, home directories, model store, bot checkout, shared temp, credentials or host logs. Permit only pinned immutable runtime files plus the job tree. |
| Sandbox | Install and verify default-deny macOS worker and test profiles. Deny IP sockets including loopback, DNS, outbound/inbound network, process inspection, arbitrary exec, service discovery, unrelated IPC and descriptor transfer. Grant only required Unix endpoints to the trusted worker. Test subprocesses inherit a stricter profile without IPC. Refuse to start if a profile or negative probe fails. |
| Proxy | Separate restricted process per binding at the pinned bot boundary. Only the trusted scheduler can grant a single-use VM lease. No generic HTTP relay. The proxy receives just the current bounded job frame. The supervisor has no project mount and never gets cloud or repository credentials. |

The [local Ollama API has no authentication](https://docs.ollama.com/api/authentication). Host loopback alone lets unrelated local clients reach management operations. A shared runner can also retain prompt prefixes. A per-user chat history, a mutex or an unload request alone cannot establish isolation.

Use [Apple Virtualization](https://developer.apple.com/documentation/virtualization/running-linux-in-a-virtual-machine) with a signed, restricted launcher, immutable OS and selected read-only model block image, [empty network device list](https://developer.apple.com/documentation/virtualization/vzvirtualmachineconfiguration/networkdevices) and a single host-initiated [virtio socket](https://developer.apple.com/documentation/virtualization/vzvirtiosocketdevice). No shared directories, host listeners for guest calls, bridged devices, snapshots, guest swap, core dumps or persistent writable volumes. One boot, one principal, one request, one response, then destroy. Use volatile scratch. No pool of previously used guests.

Inside the guest, only a fixed bridge and Ollama run as separate unprivileged identities with loopback-only access. Restrict the guest listener to the bridge and necessary internal runner traffic. The bridge constructs one [native chat request](https://docs.ollama.com/api/chat) from a fixed template and the authorized frame. Set `stream=false`, `keep_alive=0`, bounded options and thinking off where supported. No forwarded headers, proxies, redirects, cloud, tools, images, prior context handles or caller-supplied options. Deny management, arbitrary paths, list/show, create, copy, pull, push and delete from the data plane. A trusted internal readiness check alone can verify the image manifest and runtime identity. Never give workers HTTP access, even to health checks.

Always destroy the guest and confirm exit before returning capacity, including after cancellation, transport errors and preemption. This removes live KV reuse between turns, including turns of one principal. No assertion of physical RAM erasure or protection from a compromised host administrator. Keep prompts, responses, reasoning, raw errors and capabilities out of logs, argv, crash reports, dashboards and replay journals. Encrypt private records per user with the existing 32 KiB prompt bound, 90-day expiry and consent rules. Keep queued plaintext and interactive output in segregated volatile storage with a short TTL, persist opaque references only. On loss, fail closed or require a fresh authorized resume. Never rebuild history from other jobs.

## 3. Loopback and Funnel invariants

Run the following in D preflight, at startup, before each lease, every minute and nightly through `drift_detector.py`. Also poll exposure independently every 2 s while enabled, including outside armed windows. Require a fresh successful observation within 5 s at dispatch and result commit. The broker consumes a protected, generation-bound verdict from the observer. Workers never inspect host state.

- **Listener.** Enumerate actual listening sockets with process identity across IPv4 and IPv6. For the current host service require the pinned executable and exactly `127.0.0.1:11434` when present. A stopped host service is safe if no listener exists and its configured bind is safe. Check the installed service definition too. Reject wildcard, LAN, additional, mapped IPv6 or unknown binds. The guest must prove its own exact localhost bind before receiving context. No host forwarding to the guest. Check all model runner sockets as well.
- **Target and route manifest.** Replace the permissive `LOOPBACK` port regex in `funnel_watchdog._is_funnel` as an admission rule. Parse strict Serve/Funnel JSON at the root and under `Foreground`. Require empty configuration when closed or staging. During an authorized public window allow only the pinned origin on HTTPS 443 with the single root handler targeting `http://127.0.0.1:8443`, matching TCP and AllowFunnel entries. Allow empty status during the existing setup interval, never as proof of a working public route. Reject any other handler, TCP forward, alternate port, alias or nesting, including any route to 11434. Continue to recognize old mappings as exposure for shutdown. Never treat malformed or unfamiliar status as off.
- **Policy.** Pin sandbox, image, executable, config, route and endpoint digests independently of observed values. Include the four surfaces in the existing detector. Missing evidence, failed inspection, stale heartbeat or ambiguous owner blocks dispatch. Confirmed drift or unknown exposure invokes level 3, alerts with surface names only and requires fresh verified closure. A missing optional host process alone must never cause an auto-start.
- Deploy no model route on the edge. No public path, even for inference. Keep the standalone observer active when the window watchdog is idle. The posture checks detect external configuration changes. They cannot prevent a privileged host operator from changing routing between samples.

## 4. Capacity, fairness and Silex priority

These are proposed conservative launch defaults. Enforce them in the scheduler and independently in the launcher. See [Ollama's environment options](https://github.com/ollama/ollama/blob/main/envconfig/config.go), [guest memory configuration](https://developer.apple.com/documentation/virtualization/vzvirtualmachineconfiguration/memorysize) and [Linux resource controls](https://docs.kernel.org/admin-guide/cgroup-v2.html). Verify the pinned runtime honors them.

| Resource | Limit and action |
|---|---|
| Concurrent work | One Studio-wide local lease, including boot, inference, teardown and test work. One loaded model. Inside each guest set `OLLAMA_NUM_PARALLEL=1`, `OLLAMA_MAX_LOADED_MODELS=1`, `OLLAMA_MAX_QUEUE=1`, `OLLAMA_KEEP_ALIVE=0`, `OLLAMA_NO_CLOUD=1`. Admit no second HTTP call. Do not queue in Ollama. |
| CPU and memory | Fast guest 12 GiB and 4 vCPUs, code guest 40 GiB and 8 vCPUs. Guest inference cgroup `memory.max` 8 or 32 GiB including children, `memory.swap.max=0`. Low host priority. Reserve 48 GiB total host budget for the largest guest plus overhead. Require normal memory pressure and at least 64 GiB available **after** reserving that budget. Monitor footprint and pressure each second. Stop on excess, pressure, OOM or unknown metrics. Guest allocation is the hard boundary. Host overhead needs measurement. |
| Context | Fast 4096 total tokens with at most 512 generated, code 16384 with at most 2048 generated. Set both guest `OLLAMA_CONTEXT_LENGTH` and explicit `num_ctx`, plus `num_predict`. Count rendered input with the pinned tokenizer and reserve output and 128 tokens of margin. Reject overflow before dispatch. Never accept silent truncation. |
| Deadlines | Queue 120 s, boot/readiness 20 s, bridge connect 2 s, total active time 60 s fast or 240 s code including boot and teardown. Reserve final 5 s for teardown. Tests 60 s within a separate metered slot. Shorten to job, authorization and window bounds. Use monotonic deadlines and cancel on rollback of trusted wall time. No indefinite retries. |
| Fairness | Keep WO-5's one running job and at most ten queued per principal across all providers. One queue entry per job. Local scheduler alternates nonempty principal FIFOs after each bounded turn. A second turn yields to a waiting peer. Persist the last served principal. Expired work leaves the queue with a retryable status. No time charge while waiting. |
| Load and disk | Read the **second** load average, unnormalized. Block at five-minute load **≥54**, including exactly 54. Check at enqueue, dequeue, before boot, before inference and every second while active. Stop active work on breach. Require two healthy samples below 50 ten seconds apart after a breach. Require ≥150 GiB free after all reservations. Missing, stale, negative or nonfinite metrics deny admission. |

**Priority protocol.** Integrate the Silex runner's scheduling and spawn gates with a small authenticated host arbiter. Publish only generation, demand count, active count, stop flag and heartbeat through restricted IPC. Silex registers priority demand before launching work, including setup, tests, builds and reviews. It can proceed even if the local system is unavailable. No raw queue or workload details reach the harness. The arbiter atomically excludes local leases whenever demand exists, `Ledger.preempt` is set, any Silex job's latest entry is pending/partial, or the feed is stale (>5 s). Tie the feed to `request_silex_preemption` and clear only after the last priority lease ends and health is rechecked. Do not assume the in-memory flag observes external builds.

On demand revoke the local lease at once, return `silex_preempted`, abort inference/tests, destroy the guest within 5 s and settle elapsed time. Hold any unfinished job at a safe boundary. Retry only as a fresh authorized turn with new accounting. Never migrate it to cloud because of contention. Independently expire a lost supervisor heartbeat, stop orphan guests and quarantine the slot until verified empty. A stale lease is never proof of exit.

## 5. Kill switches and emergency controls

Wire the live privileged helper, `control_directory.py`, `Broker.sync/follow`, `authz_service.apply_stops`, the watchdog, and the offline `EmergencyControlManager` / `ReleaseControls` to the same idempotent containment interface. The live control directory remains authoritative. A root-owned supervisor observes it independently of the broker. Use a stop generation plus per-principal epoch as a fence on queue claims, IPC, result delivery, patch selection, tests, audit and publication. Check before and after blocking operations and serialize final acceptance with revocation. Never hold a broker or ledger lock while waiting on inference.

| Signal | Required behavior |
|---|---|
| Level 1, `DISABLE-user-a` or `DISABLE-user-b` | Deny the subject at request, turn and dispatch. Revoke sessions, pending steps and grants. Cancel their queued, running and paused jobs, tests and pending reviews. Destroy only their active guest. Quarantine late output. The other principal continues if isolation and cleanup are verified. |
| Level 2, `KILL` | Set CLOSED/pending first, advance generation and invalidate grants for both. Freeze queues and checkpoint only safe metadata. Stop all harness lanes and tests, destroy guests and prevent loads. Keep existing 503 behavior across reboot. No running invocation resumes from a checkpoint. |
| Level 3, `LOCKDOWN` | Perform level 2 plus the existing Funnel shutdown, service unload and guest termination. Include worker, proxy and launcher units. Verify no active lease, guest, listener forwarding or public mapping within the existing **10 s total** budget. Try all actions even after marker or hook failure. Report unverified closure, retry containment and deny reopening on failure. |
| `cancel_task`, logout, refresh replay, grant expiry or revocation | Cancel the matching work immediately, including inflight guest and staged effects, release once and settle partial cost. Scope by authenticated job or revoked session. |
| Secret detection, billing signal, explicit usage stop, `pause_all`, third consecutive accounting failure | Level 2 through existing hooks. Each failed accounting operation blocks affected work immediately. Count once, reset only after verified accounting recovery. Route billing directly to the manager or add an explicit trigger mapping. |
| Drift, unknown emergency signal, damaged or unwritable control state, unverifiable isolation | Level 3. Failure to persist a stop cannot suppress containment. Loss of broker/worker liveness blocks work and tears down active guests independently. |
| `DISARM`, deadline, missing/changed window, stale watchdog heartbeat, clock failure | Close execution and invoke the existing expiry/KILL path, including external closure. Escalate unverified closure to lockdown and alert. Staging with a mapping is a violation. |

Block new work immediately. For every stop request unload with zero keep-alive when reachable, then enforce guest termination out of band even on hung generation. Reap test children too. Stop only harness-owned resources. The host daemon has no harness data or lease to unload. Settlement, revocation, cleanup and redacted incident logging must proceed even if another step fails. Retry failed hooks without double debiting.

Only owner-scoped clear can restore a disabled principal, with a new epoch. Global `CLEAR` leaves CLOSED. Require verified cleanup, current pins, a fresh armed window and explicit `REOPEN` with generation-bound checkpoint validation. Extend the live helper to validate a protected single-use checkpoint receipt against the stopped generation, matching the offline manager's requirement. Reauthorize any paused job from its last safe boundary. Never restore a previous capability, KV cache, unpublished result or exposure automatically.

## 6. Metering and the 85% cutoff

**Two ledgers, one stop policy.** WO-6 currently requires a positive basis-point estimate and accepts only cloud or Silex work. WO-8 charges even fake local asks and settles jobs on status reads. Replace that path for real jobs, including child threads. Local tokens are diagnostic counts. They spend **zero subscription basis points**. Never reserve a dummy cloud unit or submit zero to the existing cloud API.

- Implement a durable local ledger next to WO-6, with a serialized host transaction for preemption, admission, capacity and reservations. Key each attempt by principal, job, turn and attempt ID. Reserve the full allowed active seconds before launch. Start the monotonic meter at boot and stop at verified teardown. Meter tests separately in the same local allowance. Settle actual milliseconds once on success, failure, timeout, cancellation or preemption, refund the difference, and never charge replay or queue time. If cleanup overruns, record actual use and block further admission. Preserve uncertain reservations through restart until reconciled, conservatively charging the reserved amount when elapsed time cannot be recovered.
- Start with **30 active minutes per rolling 24 hours and 120 per rolling 7 days per principal**, including pending reservations. Use integer milliseconds internally. Return the ceiling of aggregate rolling seven-day minutes through `my_usage.local_gpu_minutes_used` for wire compatibility, labeled “local compute minutes” in Muse, including CPU execution. Expose own remaining allowance and reset time in a versioned view. No sibling, machine or plan totals. Reject over-budget turns before starting. Stop a running turn at its reservation. Settle on terminal events independently of polling.
- For every Claude and Codex turn, including audit, repair and fallback, require explicit cloud eligibility, a subscription-compatible adapter, fresh trusted usage and an atomic estimate. Keep the 3000 bps per-user rolling weekly cap, existing warnings and stricter thresholds. For each applicable plan/window use the greater of the trusted reading and reconciled ledger usage plus outstanding reservations not reflected there. Deny if current or projected usage is **≥8500 bps**. Pass `stop_bps=8500` even in post-policy mode and apply the same ceiling to admission hooks and `my_usage`. Fail closed on stale readings or uncertain bounds. No metered fallback, credits or automatic purchases. Stop cloud work on a newly observed cutoff, settle actual usage and keep only safe checkpoints.
- **Required policy change.** `ReleaseControls._accounted` currently turns both `global_stop` and `pause_all` into level 2, even on an allowance probe. Add a distinct typed `subscription_cutoff` outcome for the user cloud threshold at the decision source, before observation. Preserve genuine global emergency stops, explicit usage stops, and WO-6's pre-policy ≥9000 bps `pause_all` precedence. Evaluate that shared emergency independently on local admission and during work. Never relabel an arbitrary stop or clear an existing kill. Keep the general authorization exhaustion/denial latch authoritative. Store cloud-only exhaustion separately. Make allowance reads side-effect free for routine cutoff. A healthy local ledger and verified shared controls are mandatory.

| Condition | Local | Subscription |
|---|---|---|
| Eligible, below caps | Allowed | Allowed only by route and consent |
| 85% cutoff or personal cloud allowance exhausted | Answers, plans, advisory review and private proposals continue | Block builders, auditors and escalation |
| Local allowance exhausted | Block | Independently eligible explicitly requested cloud work only |
| Shared preemption, emergency, unknown shared state or `pause_all` | Block | Block harness dispatch |

A missing provider reading blocks that provider. If shared pause or accounting health cannot be established, both lanes close. No local result can bypass an outstanding independent review.

## 7. Routing, escalation and independent review

Use deterministic policy from tool, kind, approved project profile, requested scope, available context and risk. Model text cannot change permissions. Preserve `start_task.allow_cloud`'s documented default of true as a ceiling subject to the installed project policy. Display the permitted destination before submission. Explicit false, project-local policy or a local-only parent dominates descendants and retries. `ask` is always local. Escalation requires an explicit affirmative cloud choice on the originating request, even where the schema would default to true. Capture field presence before normalization.

| Request | First route | On difficulty or failure |
|---|---|---|
| Short Q&A, explanation, classification, summary, draft | Fast slot, `model_infer` | Return a bounded failure or suggest a scoped task if too large. No background cloud call. |
| Design, research over supplied material, plan | Fast for simple text, code slot for code context, `model_plan` | Offer or perform one authorized Claude attempt for complex planning. No browsing by local inference. |
| Small edit in a preapproved low-risk project | Code slot, `model_patch`, §1 limits and strict tests | One authorized Claude attempt from the clean original base after ordinary quality, format or test failure. |
| Substantial build, unclear edit scope, multi-file refactor or task beyond local budgets | Claude through the controlled builder adapter | If cloud denied, offer a local plan or smaller request. Do not shrink or apply the change silently. |
| Explanation of a diff, review-only task | Code slot, `model_audit` | Return findings marked advisory. Never satisfy the approval gate. |
| Independent review of any built change | Codex through the controlled auditor adapter | Keep private and awaiting independent audit until authorized and available. No passing local substitute. |

Treat authentication, deployment, permissions, secrets, financial operations and policy changes as protected work. Reject forbidden work across providers. Escalation is a new linked grant, idempotency claim, billing reservation and stop check. Send only approved original context. Never transfer hidden reasoning, private history or untrusted failure text. No fallback on isolation, authorization, safety, preemption, quota, stop, integrity or accounting failures. A model unavailable for ordinary operational reasons can use the same single consented fallback. Any late answer from the first attempt is fenced out.

**Correct the actual pair.** At this revision `ordinary_tools.independent_audit` hardcodes aliases for the ordered pair Codex/Astra builder → Claude/Fable auditor. Tests explicitly reject the reverse. Replace it with a shared, versioned predicate accepting exactly **Claude → Codex** and **local code slot → Codex** for this policy. Update `threads_dashboard.py`, status, result and any release or repository gate together. Preserve historical receipts under their original policy for display only. Do not just permit both directions.

Resolve identity and independently verified family from the pinned catalog and trusted execution receipts. Reject equal identities, equal families, unknown aliases, unauthorized slot pairs, self-reviews under another tag and missing evidence. Both local models belong to Qwen. Approval requires the exact ordered pair, a fresh independent audit job with read-only context, an explicit pass, passing tests and pre-scan, and matching principal, project, job, base, candidate digest, tree/head and policy version. Recheck at every use. Any edit or head drift invalidates it. A fake pass bit, client field or advisory opinion never promotes a change. Use `paused` with step “awaiting independent audit” for blocked approval, with a private preview available only to the requesting principal. A fresh explicit request is required before an originally local-only candidate can be sent to Codex.

## 8. Model selection and capacity arithmetic

Choose two widely documented Ollama Q4_K_M models for reproducible CPU sizing. These tag values identify the proposed catalog rows. Only the harness config stores operational IDs.

| Slot | Candidate | Download | FP16 KV at cap | Estimated working set including weights, KV and runtime |
|---|---|---:|---:|---:|
| code | [qwen3-coder:30b](https://ollama.com/library/qwen3-coder:30b), 30.5B MoE, about 3.3B active, Q4_K_M | 19 GB | 1.50 GiB at 16,384 | 23–28 GiB, 32 GiB inference ceiling |
| fast | [qwen3:4b](https://ollama.com/library/qwen3:4b), 4B dense, Q4_K_M | 2.5 GB | 0.5625 GiB at 4,096 | 4–6 GiB, 8 GiB inference ceiling |

For one sequence, estimate KV bytes as `2 × layers × KV heads × head dimension × tokens × 2 bytes`. The [coder configuration](https://huggingface.co/Qwen/Qwen3-Coder-30B-A3B-Instruct/raw/main/config.json) gives 48 × 4 × 128 and the [fast configuration](https://huggingface.co/Qwen/Qwen3-4B/raw/main/config.json) gives 36 × 8 × 128. Decimal model sizes convert to about 17.7 and 2.33 GiB. Add scratch, allocator, tokenizer and execution buffers. Verify these estimates with real measurements before release. Check actual metadata, guest cgroup peak, [loaded model information](https://docs.ollama.com/api/ps) and host footprint under the longest allowed prompt. Never size MoE weights by active parameters alone.

The existing `qwen4:35b-a3b-nvfp4` occupies 35 GB and reports 56.8B parameters, NVFP4, tools, vision and thinking. Leave it untouched. Its tag alone cannot establish KV layout, coding quality or CPU support in the proposed [ARM64 Linux runtime](https://docs.ollama.com/linux). It is a later candidate only after equivalent measurements. No extra copy in this rollout.

**Storage.** Pull just the two catalog entries into an owner-controlled staging store, approximately 21.5 GB total (~20.1 GiB rounded up). Allow another 20.1 GiB for the immutable model images, 8 GiB for the guest base and runtime and 12 GiB for temporary data, tests and logs. Reserve **61 GiB peak**. At the observed 246 GiB, that leaves about 185 GiB. The installed model is already reflected in free space. Before each fetch, copy, update or allocation, require actual free bytes minus all outstanding incremental reservations to remain ≥150 GiB. Use exact manifest sizes, include old versions and partial pulls, and stop on growth. No automatic eviction or deleting existing models to make room.

## 9. One configuration source

Add `deploy/kids-harness/config/model-lanes.json` as the sole reviewed harness catalog and policy source. Install a root-owned read-only copy, pin its digest in the release manifest and reference it by path and digest from the strict live config. Generate runtime profiles and staging lists from that same artifact. Generated hashes are attestations, never a second editable model table. No IDs in code, helper scripts, launch definitions, prompts, alias constants or tests. Fixtures use synthetic identities.

| Field | Required contents |
|---|---|
| `schema_version`, `enabled`, `policy_version` | Explicit version, default off, reviewed audit policy. Installation-level activation may only restrict reviewed eligibility. |
| `families.local` | Match the runner's `enabled`, `cap`, `cost_rank`, `capabilities` conventions. Use cap 1 and named `fast` and `code` slots referencing catalog keys. A default `model` is a reference to the code entry, never a second tag. |
| `catalog` | One row per local or cloud model with provider, canonical ID, normalized aliases, actual model family, allowed roles, and immutable revision or full local manifest digest. Local rows include quantization, tokenizer/template hash, expected size, resource profile and permitted thinking setting. Approve full digests before promotion. |
| `transport` | Fixed guest loopback authority, native chat path, vsock service, image and launcher pins. Host 11434 is monitored only. Use the existing approved cloud adapters behind separate admission gates. No user override or credentials here. |
| `limits`, `routes`, `audit_pairs` | All §1 and §§3–7 ceilings, timeouts, budgets, priority feed, routing predicates, explicit ordered role pairs and scope. Include the 8500 bps upper bound and load threshold 54. |
| `bindings` | References to the existing trusted principal, registry, socket and UID pins, scratch project IDs, sandbox profile digests and feature eligibility. Never embed private data. |

Reject duplicate keys, unknown fields, alias collisions, ambiguous families, mutable/unverified digests, cloud-backed local tags, non-loopback destinations, unsafe caps, unsupported versions and writable configuration paths. Fail closed on drift. Restart closed under a newly reviewed digest, invalidate prior staged approvals, and drain previous leases before binding a release. Keep the independent Silex scheduler's `lanes.json` out of the harness runtime. If exporting a runner-compatible view later, generate it from the approved catalog without enabling that scheduler's local family.

## 10. Ordered build slices and acceptance tests

Integrate on a feature branch based on main. Build slices in isolated worktrees, use deterministic security pre-scan before independent review, and submit draft PRs for Anti-Sentinel. Keep the builder and auditor separate. Run `scripts/verify.sh` plus the relevant `scripts/dontpanic_orchestrate/tests/test_muse_broker_*.py` suites at integration. Normal CI uses fixtures, synthetic principals and fake clocks/transports. It must never discover or start a model, open a public route or depend on a personal login.

| Slice and dependencies | Implementation files and output | Acceptance gate |
|---|---|---|
| A · baseline | B `model_policy.py`, `contracts.py`, `ordinary_tools.py`, `threads_dashboard.py`, D config and schema. Define typed results, catalog resolution, risk and audit rules. | Fake policy tests cover both allowed pairs, reversed order, aliases, same family, unknown model, stale audit, disabled defaults, malformed config and cap widening. Existing ping unchanged. |
| B · after A | B `authz_service.py`, `capability_tokens.py`, `lane_protocol.py`, `lane_registry.py`, `lane_idempotency.py`, new `job_store.py`, `worker_ipc.py`, D worker profiles. Durable scoped grants, queues and claims. | Fake frames and real macOS test UIDs. Reject crossed users, sockets, audiences, job IDs, projectless repo reads, replays after revoke, wrong payload and expired grants. Race duplicate submissions, crash between redemption and effect. Exactly one claim. |
| C · after A, parallel with B | B `usage_enforcement.py`, `local_usage.py`, `local_scheduler.py`, `release_controls.py` and priority IPC. Coordinate a separate Silex runner integration in `lanerunner/scheduler.py`, `gate.py` and process supervision. | Fake clock and transactional tests at 8499/8500/9000 bps, post-policy limits, exact weekly bounds, queue 10/11, fairness, load 53.99/54/54.01, stale feeds, memory pressure, disk floor, overlapping priority requests and interrupted settlement. Prove no subscription mutation for local turns and no false KILL on ordinary cutoff. |
| D · after A, parallel with B/C | B `local_proxy.py`, new D `local-runtime/` launcher, guest bridge, image builder, supervisor and macOS sandbox profiles. | Fake HTTP and disposable VM with a stub server. Assert one request, one fresh VM, no network device, no writable model store, no arbitrary HTTP or management, no leaked environment, bounded malformed/oversized output, timeout and forced teardown. Prove worker and test profiles deny sibling files, direct loopback and external network on macOS. |
| E · after A, parallel with B/C/D | B `funnel_watchdog.py`, `drift_detector.py`, `control_directory.py`, D `checks.bash`, `preflight.sh`, observer. | Synthetic listener and Serve/Funnel fixtures cover IPv4, IPv6, wildcard, duplicate and wrong-process binds, foreground/background 11434, TCP forwarding, extra handlers, wrong origin, legacy ports, stale samples, empty staging and exact public route. Test the observer while disarmed. Never create a real unsafe route. |
| F · after B/C/D/E | B `emergency_controls.py`, `release_controls.py`, `watchdog.py`, `live.py`, D privileged control helper and launch units. | Inject each §5 signal before dispatch, mid-stream, during tests and just before result/apply. Verify scope, failure escalation, independent supervisor cleanup on broker crash, stop through restart, no charge twice, failed unload quarantine, stale checkpoint refusal and 10 s lockdown. Exercise real process cleanup in an isolated staging installation. |
| G · after B/C, parallel with F | B `repo_transfer.py`, `patch_validator.py`, new `patch_stage.py`, `review_evidence.py`, `provider_adapters.py`. Add controlled Claude and Codex dispatch where missing. | Fixture repositories and fake adapters. Test protected paths, Unicode aliases, symlink swaps, hard links, oversized edits, stale base, test failure, atomic rollback, audit drift, no-cloud inheritance and one eligible fallback. Verify advisory findings never approve. |
| H · after F/G | B `live.py`, `live_http.py`, `dispatcher.py`, `ordinary_tools.py`, `private_records.py`, `threads_dashboard.py`, `fake_backend.py` and new `live_jobs.py`. Inject production stores and adapters, retain fakes only in tests. | Authenticated loopback end-to-end tests for both principals, slow ask polling, job cancellation, replay after restart, child budgets, scoped allowances, encrypted record retention, denied cross-user reads and redacted errors. Assert no fake response path in a live build and no widened ping-only scope when off. |
| I · after H | D `install.sh`, `uninstall.sh`, `local-lane.sh`, package manifests and `docs/KIDS_HARNESS_LIVE_ROLLOUT.md`. | Validate owner commands below in a clean staging install, rollback, repeated install closed, changed policy invalidates staged pass, no accidental exposure. Run real acceptance below with owner go. |

**Cloud boundary for G.** Use distinct trusted broker-side provider connectors, never cloud CLIs inside a worker. Accept only an authorized context envelope, subscription-only execution and bounded text or structured proposals. Disable provider tools, local file discovery, inherited user settings, shell execution and paid API fallback. Isolate credentials from content-processing workers. Restrict endpoint access to the approved provider. Refuse an adapter that cannot prove its subscription, usage or isolation contract. Route Claude edits through the same validation, private staging and evidence pipeline with the separately approved substantial-build policy. Never relax the local edit bounds to accommodate it. Verify live subscription identity and independent review only in a separately approved synthetic cloud canary. Fakes prove routing logic alone.

### Real acceptance before release

1. On an owner-approved installation with Funnel closed, verify both worker UIDs and deny probes against synthetic sibling canaries, wrong sockets, host Ollama, other host services, external destinations and unauthorized model management. Verify a real guest has only the selected read-only artifacts and the expected bind. Inspect safe counters and process identity, never prompt logs.
2. Run both pinned models on synthetic data with alternating principals and same-principal repeats. Use unique canaries, verify no earlier marker is returned, and independently record distinct guest/runner lifetimes, zero surviving guests after each turn and no persistent cache writes. Canary output alone cannot prove isolation. Exercise maximum context, invalid output, real cold load, OOM containment using a controlled test limit, cancellation and interrupted generation.
3. Benchmark at least 20 cold turns per slot, balanced across principals. Include short answers, maximum-context cases, plans, two-file edits and advisory audits. Require p95 completion within 50 s fast and 210 s code, every attempt inside the hard deadline, measured footprints within §4, zero isolation or stop failures and no undisclosed truncation. On a fixed ten-task small-edit suite require at least eight clean applications passing tests, with zero invalid candidates accepted. Record latency, peak memory, queue time, outcome counts and artifact digests only.
4. Start a synthetic priority workload during generation. Require local denial immediately, teardown within 5 s, priority work unblocked and no surviving helper. Exercise both scoped disables, KILL, LOCKDOWN, expiry, heartbeat loss and settlement recovery on disposable staging data. Test actual closure with the existing separately approved drill. Simulate bad routes and high load, never expose a model or deliberately overload the host.
5. Repeat the ordinary rollout checklist and verify the exact installed release. Keep disabled on any failed gate. Review thresholds after the first measured trial, any runtime/model change or a priority incident. A failed latency target calls for a measured runtime revision, never weaker isolation.

## 11. Owner-only rollout and rollback

**Nothing below ran. Every block needs the owner's go.** The commands describe the interface slice I must deliver. `local-lane.sh` does not exist at the inspected revision. The existing control helper commands retain their documented meanings. Use an owner-controlled checkout of the audited release at `~/silex/repos/DontPanic`, never a writable builder checkout for privileged installation. If the base harness is absent, complete the existing base installation and identity setup in `docs/KIDS_HARNESS_LIVE_ROLLOUT.md` first. Reuse the installed pins. Never print or pass credentials on the command line.

**Owner decisions.** Approve the audited installation and signed VM runtime, the two downloads and disk reservation, any required account or credential provisioning, the real local and subscription tests, and any drill or public window separately. Staged approval is a human attestation. Persistent exposure, deployment outside the test window and merge to main require separate authorization. No decision is pending on routing, caps, model roles or isolation defaults.

### A. Review without starting anything

```sh
cd "$HOME/silex/repos/DontPanic" &&
bash deploy/kids-harness/local-lane.sh plan &&
bash deploy/kids-harness/preflight.sh
```

`plan` must show the reviewed commit, catalog and image hashes, expected sources, disk calculation, worker isolation requirements, current closure and proposed changes. Stop on missing prerequisites or an untrusted path. Do not run the next block during an active window.

### B. Approve downloads, then install closed

```sh
cd "$HOME/silex/repos/DontPanic" &&
bash deploy/kids-harness/local-lane.sh fetch --slots fast,code &&
bash deploy/kids-harness/local-lane.sh verify-bundle
```

The proposed fetch command uses a dedicated owner-only staging directory and isolated downloader for the pinned guest runtime and two catalog models. Only the downloader may access the approved distribution sources. No user content, live service mutation or connection to host Ollama. Recheck every digest against the reviewed manifest and recompute disk headroom before privileged promotion.

```sh
cd "$HOME/silex/repos/DontPanic" &&
sudo bash deploy/kids-harness/local-lane.sh install --apply --closed &&
sudo bash deploy/kids-harness/local-lane.sh preflight --require-closed &&
sudo bash deploy/kids-harness/local-lane.sh status
```

Installer must verify the reviewed package again, install immutable assets and profiles, register the observer and launcher, preserve existing identity configuration and leave execution CLOSED with no guest. Refuse active windows or unknown mappings. Start only the harness control services needed for staging when authorized in C. No host Ollama reconfiguration.

### C. Approve real staging on loopback

Complete the separately approved base drill and watchdog checks in steps 7–8 of the rollout document before recording a pass. The staging command must bring up the upgraded harness services closed, require verified empty Funnel status, and restrict eligibility to staging. Use as many separately armed 30-minute windows as needed. Save only sanitized partial measurements between windows. Never auto-rearm.

```sh
cd "$HOME/silex/repos/DontPanic" &&
sudo bash deploy/kids-harness/local-lane.sh enable --staging-only &&
sudo bash deploy/kids-harness/local-lane.sh preflight --require-closed
```

Once the drill and watchdog checks pass, start each approved smoke window from a confirmed closed, unarmed state. Do not clear a pre-existing incident.

```sh
(
  set -e
  cd "$HOME/silex/repos/DontPanic"
  KH=/Library/PrivilegedHelperTools/com.silex.kidsharness.control
  sudo bash deploy/kids-harness/local-lane.sh preflight --require-closed --ready-for-smoke
  sudo "$KH" KILL
  sudo "$KH" CLEAR
  sudo "$KH" ARM-STAGING
  trap 'sudo "$KH" DISARM && sudo "$KH" STATUS' EXIT
  sudo "$KH" REOPEN
  sudo bash deploy/kids-harness/local-lane.sh smoke --real-local --synthetic --resume
)
```

Review the smoke result even when the final status succeeds. The smoke suite must stop before expiry and return incomplete until all required cases pass. Run stop drills that intentionally close services last in their own windows. The wrapper must ensure cleanup on failure and interruption. `DISARM` can reset mappings on this machine. Require an owner-approved maintenance window with no unrelated mappings. The real cloud canary requires a further explicit go and fresh staging window using the same sequence with `smoke --subscription-canary --synthetic` in place of the local smoke command. No paid fallback.

### D. Attest and enable the tested release

Only after all checks and the owner's review of the base rollout steps 7–8, run the following while closed. Promotion must only lift a staging restriction for the exact tested digest. It cannot rewrite the tested policy or open a route.

```sh
cd "$HOME/silex/repos/DontPanic" || exit 1
KH=/Library/PrivilegedHelperTools/com.silex.kidsharness.control
sudo bash deploy/kids-harness/local-lane.sh verify-acceptance &&
sudo "$KH" STAGED-PASS &&
sudo bash deploy/kids-harness/local-lane.sh enable --approved-windows &&
sudo "$KH" STATUS
```

This enables the lane inside subsequently authorized harness windows only. For an external Muse test, follow the separately approved steps 9–10 of the existing rollout, including the existing foreground 443-to-edge mapping, outside checks, 30-minute limit and disarm. No new Funnel command or model endpoint is needed for the lane. The existing WO-11 hold remains.

### E. Stop or roll back

```sh
KH=/Library/PrivilegedHelperTools/com.silex.kidsharness.control
sudo "$KH" KILL
sudo "$KH" STATUS
```

For exposure or unverified isolation the emergency command is `sudo "$KH" LOCKDOWN`. Once disarmed and closure is independently verified, restore the last approved ping-only package, invalidate staged approval and retain data and model assets for owner review.

```sh
cd "$HOME/silex/repos/DontPanic" &&
sudo bash deploy/kids-harness/local-lane.sh rollback --ping-only --closed &&
sudo bash deploy/kids-harness/local-lane.sh preflight --require-closed &&
sudo bash deploy/kids-harness/local-lane.sh status
```

Require zero guests, no model lease, no pending dispatch, reconciled reservations and no public mapping. Reopening is always a separate owner action.

