# Homelab deep audit and incident prevention plan

Date: 2026-12-07
Scope: three-node K3s cluster, GitOps/ArgoCD, application health, logs,
updates, backup state, monitoring, and the signup/AFFiNE/Nextcloud failures.

Status: read-only investigation complete. No production workload, host package,
node, secret, or GitOps configuration was changed. This document is the
pre-remediation record requested before any fixes.

## Executive summary

The cluster does not have several unrelated application failures. The primary
outage is a common-mode host/runtime failure:

- master and worker-a run Ubuntu kernel 7.0.0-44 and containerd 2.2.3-k3s1.
- On these hosts, container processes receive the stacked AppArmor label
  `cri-containerd.apparmor.d//&unconfined`.
- The containerd-generated profile only allows signals/ptrace to the
  unstacked peer `cri-containerd.apparmor.d`. The kernel therefore denies
  signals between processes inside the same container.
- PostgreSQL cannot reliably signal its own processes, and Go entrypoints can
  spin in user space instead of starting their child process.
- The database failures then take down n8n, AFFiNE, Nextcloud, MAS, Matrix,
  Immich, and MySweetPea account creation.

This is the upstream containerd bug
[containerd/containerd#14485](https://github.com/containerd/containerd/issues/14485),
also tracked by [k3s-io/k3s#15079](https://github.com/k3s-io/k3s/issues/15079).
The upstream fix is in containerd 2.3.8 and 2.4.3. K3s 1.36.7 still ships
containerd 2.3.7, so upgrading K3s alone is not a sufficient fix.

Three additional defects made the incident worse:

1. update-sentinel misclassified infrastructure outages as bad application
   releases and attempted unsupported downgrades, especially Authentik.
2. update-sentinel writes ignore tags into the wrong application block, so
   ImageUpdater can reapply versions that sentinel just rolled back.
3. The restic script exits on a failed `kubectl exec` before it creates or
   uploads a complete snapshot. Logical PostgreSQL dumps are also stale.

A separate urgent security issue exists: live ArgoCD application
`diag-318047` prints the `holmes-vps-ssh` private key into container logs.
The diagnostic application must be removed and the key treated as compromised.

The current architecture cannot honestly promise 100% uptime. It has one
control-plane node and several single-instance databases. Stable and
experimental release channels will prevent bad changes from reaching users,
but high availability is additionally required to survive host maintenance
and hardware failures.

## Evidence and current state

### Nodes

| Node | Kernel | K3s | Relevant evidence |
|---|---|---|---|
| k3s-master | 7.0.0-44 | v1.36.1+k3s1 | 7,607 AppArmor denials this boot |
| k3s-worker-a | 7.0.0-44 | v1.36.1+k3s1 | 370,307 AppArmor denials this boot |
| k3s-worker-b | 7.0.0-29 | v1.36.1+k3s1 | Zero denials; still a latent failure |

All three nodes report Ready, with no MemoryPressure, DiskPressure, or
PIDPressure. Node readiness does not detect denied process signals.

Worker-b must not be rebooted into kernel 44/48 before the corrected AppArmor
profile is installed. Its old kernel is a diagnostic control, not a safe
long-term pin.

### Affected workloads at audit time

| Workload | Observed state | Direct cause |
|---|---|---|
| `private/postgresql-0` | About 1,283 restarts | AppArmor signal denials during recovery/checkpoint |
| `dmz/matrix-synapse-postgresql-0` | About 2,210 restarts | Same common-mode failure |
| `private/immich-postgresql-0` | `gosu` spinning; no PostgreSQL server | Go entrypoint cannot complete process/signal operations |
| `private/n8n-*` | About 76 restarts | Shared PostgreSQL unavailable |
| `private/nextcloud-*` | 2/3 containers; about 1,237 restarts | Startup hook cannot reach PostgreSQL |
| `dmz/affine-main-*` | Init crash loop / Pending | Prisma migration gets P1001 |
| `dmz/mas-*` | About 1,568 restarts | Database pool cannot connect |
| `dmz/authentik-worker-*` old RS | About 1,050 restarts | Unsupported 2026.11.0 to 2026.8.7 rollback |
| `holmes/diag-318047-*` | About 380 runs | Diagnostic loop exposing SSH private key |

Longhorn volumes were healthy, all 110 inspected Longhorn backup objects were
Completed, and no certificate failure was found. Many other large restart
counts date from the November node reboots and are not active crash loops.

## Root cause: stacked AppArmor peer labels

Affected processes carry:

```text
cri-containerd.apparmor.d//&unconfined (enforce)
```

The generated containerd 2.2.3 policy contains the equivalent of:

```text
signal (send,receive) peer=cri-containerd.apparmor.d
```

It does not match the stacked peer. The kernel audit log shows repeated
denials such as:

```text
apparmor="DENIED" operation="signal" class="signal"
profile="cri-containerd.apparmor.d"
requested_mask="send" denied_mask="send" signal=urg
peer="cri-containerd.apparmor.d//&unconfined"
```

`SIGUSR1` and `SIGINT` are denied as well. PostgreSQL logs include:

```text
could not signal for checkpoint: Permission denied
```

For private PostgreSQL, WAL redo completed in approximately one second, then
readiness took about another 300 seconds. This was not a slow WAL replay. The
checkpoint/wakeup path was blocked and the liveness probe repeatedly restarted
the server.

The same mechanism explains the Immich failure: its Go-based `gosu`
entrypoint spins without launching PostgreSQL. Go uses `SIGURG` for runtime
preemption. Upstream also documents PostgreSQL 18 `io_method=worker` hangs
when its workers cannot deliver `SIGURG`.

### Upstream fix status

- Upstream issue: containerd/containerd#14485.
- Main fix: containerd/containerd#14487.
- Backports: #14589, #14590, and #14591.
- Fixed releases: containerd 2.3.8 and 2.4.3.
- A broader wildcard for other stacked host profiles is still tracked by
  #12887; the released fix covers the observed `//&unconfined` case.
- K3s maintainers said they will update when the next K3s release cycle
  includes the fixed containerd release. As of this audit, K3s 1.36.7 ships
  containerd 2.3.7 and is therefore not enough by itself.

The host workaround is to preload the corrected containerd AppArmor profile,
including the `//&unconfined` signal and ptrace peer rules, under
`/etc/apparmor.d/`, then load it with `apparmor_parser -r`. Upstream reports
that this does not require a K3s restart and survives reboot because
containerd skips loading its own profile when the corrected one is already
loaded. It must still be validated on a sacrificial host before rollout.

## User-visible failure chains

### MySweetPea account creation: "Failed to fetch"

```text
redeem page
  -> subscribe.mysweetpea.cc /webhook/redeem-code
  -> n8n
  -> shared private PostgreSQL
  -> AppArmor denies PostgreSQL signals
  -> n8n unavailable and ingress returns 503
  -> browser fetch fails
```

This is not just a frontend problem. The redeem flow also depends on
Authentik and the rest of the invite/provisioning chain, so signup is not
considered repaired until a complete test account is created and removed.

### AFFiNE

The `migrate` init container cannot connect to
`postgresql.private.svc.cluster.local:5432` and exits with Prisma `P1001`.
The main container never starts.

### Nextcloud

`before-starting/helm.sh` checks the database and exits 1. The main container
keeps restarting while the other two containers remain up, explaining the
misleading `2/3` pod state.

### Matrix and MAS

Matrix PostgreSQL has the same signal/checkpoint failure. MAS cannot obtain a
database connection and its pool times out. Synapse can still return shallow
HTTP success while login, sync, or persistence is broken.

### Immich

Immich PostgreSQL is not serving, but an Immich HTTP health endpoint can still
return 200. This is a monitoring blind spot: a successful landing page does
not prove timeline queries, authentication, thumbnails, or jobs are healthy.

## Secondary defects and observations

### 1. update-sentinel caused downgrade and re-update churn

Git history shows:

| Date | Action |
|---|---|
| Dec 2 | n8n 2.50.6 rolled back to 2.50.5 |
| Dec 4 | n8n 2.50.7 rolled back to 2.50.6 |
| Dec 7 | n8n 2.50.8 rolled back to 2.50.7 |
| Dec 3 | Authentik 2026.11.0 rolled back to 2026.8.7 six minutes after update |

The n8n failures coincide with the shared database outage. Rolling back n8n
cannot repair PostgreSQL, yet sentinel classified the outage as an
application release failure.

There is also a concrete `ignoreTags` insertion bug in
`apps/monitoring/update-sentinel/sentinel.py`:

- `add_ignore_tags_repo()` finds `commonUpdateSettings` for the requested
  alias.
- It examines the next YAML key. Because that key is usually the child
  `updateStrategy`, its indentation is greater than `commonUpdateSettings`.
- The function incorrectly treats the current alias block as extending to
  EOF.
- The later `ignoreTags` search can therefore find the `mcp-server` block.

As a result, n8n and Authentik tags were committed under `mcp-server` at
`apps/infra/argocd-image-updater/values.yaml:449-461`. After sentinel rolled
n8n back on Dec 7, ImageUpdater updated it to 2.50.8 again at 08:25:31.

The minimal code fix is to end the current alias/settings block at the first
subsequent key whose indentation is less than or equal to
`commonUpdateSettings`, not at the first key with a different indentation
condition. A regression test must use a multi-alias values file and prove
that the requested alias is changed and `mcp-server` remains byte-identical.

Sentinel also needs a dependency-aware health gate. If a shared dependency
such as PostgreSQL is unhealthy, it should alert and skip rollback rather
than classify every dependent application as a bad release.

### 2. Authentik is in a mixed-version downgrade

Current desired Git tag is 2026.8.7, while two healthy 2026.11.0 workers and
one crash-looping 2026.8.7 worker are live. The old worker logs include the
unsupported major-version downgrade error. The database has already been
used by 2026.11.0.

The correct direction is forward convergence to 2026.11.0, not another forced
rollback. A downgrade would require restoring a pre-2026.11.0 database
backup and should not be the default recovery action. Before changing it,
take a logical backup of Authentik PostgreSQL and verify the full
previous-container logs.

### 3. Backups have a six-day logical/full-backup gap

- Last successful full restic snapshot: `aa075333`, 2026-12-01 02:34:32,
  approximately 3.106 GiB.
- PostgreSQL logical dumps have failed since the database outage.
- `/root/backup-scripts/restic-backup.sh` runs with `set -euo pipefail`.
  Its Nextcloud `kubectl exec` fails while the container is not running and
  terminates the script before the final snapshot, offsite copy, and Kuma
  success push.
- The Nextcloud staging archive is zero bytes. The script warns about empty
  archives but does not stop or alert reliably before a later command exits.
- `/root/backup-scripts/pg-backup.sh:94-100` still tries to dump the retired
  `firecrawl` database from the retired namespace, which would add another
  failure even after PostgreSQL is repaired.
- Config backups continue, and Longhorn volume backups are completing. A
  healthy Longhorn backup list is not a substitute for a restorable logical
  database dump or a verified restore test.

The backup scripts need guarded `if command; then ... else ... fi` handling
for every remote exec, a failure trap that pages immediately, and removal of
the retired Firecrawl dump. Critical captures must be allowed to fail without
creating a false success; the final success heartbeat must require every
required capture and the offsite snapshot to succeed.

### 4. Security exposure: `diag-318047`

The live, non-GitOps ArgoCD application `diag-318047` was created on
2026-12-05 by `admin`. Its workload mounts `holmes-vps-ssh` and prints the
private key into container logs every ten minutes.

The key is compromised. Deleting the application is only containment; the
VPS `authorized_keys`, SealedSecret, and Holmes connectivity must be rotated
and verified. If the user did not create this diagnostic application, the
ArgoCD admin access path also needs investigation.

### 5. GitOps and health reporting

- `root-homelab` has been stuck in an operation since Dec 2, waiting for
  AFFiNE and two other resources. Its operation references an older revision
  than current `origin/main`. This can delay app-of-apps changes.
- `holmes` and `holmes-dispatcher` show ArgoCD Degraded while their workloads
  and Kuma endpoints are healthy. This needs a health-tree refresh and
  explanation, not a blind restart.
- Shared PostgreSQL uses the mutable image tag `latest`. Different nodes can
  run different versions after a reschedule. Stable must pin versions or
  digests; an unexpected PostgreSQL major change must never happen implicitly.
- Two per-user terminal pods remain on open-terminal 0.17.7 while the admin
  terminal is on 0.19.0. A Dec 1 provisioner job also hit a kubelet exec 502;
  later jobs completed, so this was transient, but existing terminal version
  drift remains.

### 6. Monitoring blind spots

Kuma currently reports some services healthy when their data path is broken.
A green homepage or shallow ping is not enough. Required checks are:

- `pg_isready` plus a real SQL query for each database.
- n8n readiness, not only `/healthz`.
- Authenticated/deep Immich API and timeline checks.
- MAS database-backed health and Matrix login/sync checks.
- AFFiNE API and database-backed workspace checks.
- Nextcloud `status.php` plus an authenticated file operation.
- Authentik worker availability and mixed-version detection.
- Zero unexpected restarts over the observation window.
- Kernel AppArmor signal-denial count and a simple in-container signal test.
- ArgoCD app health and sync age, plus detection of non-GitOps applications.
- Separate PostgreSQL-dump, restic, and offsite-backup success heartbeats.
- A scheduled synthetic signup journey with automatic test-user cleanup.

## Update assessment

Updates should be staged, not applied in one batch.

| Component | Current | Latest verified | Recommendation |
|---|---|---|---|
| Ubuntu kernel | 7.0.0-44 / 7.0.0-29 | 7.0.0-48.48 | Patch after AppArmor canary; one node at a time |
| AppArmor | 5.0.0~beta1 | 5.0.2 package candidate | Test with kernel; do not assume it fixes containerd policy |
| K3s | 1.36.1 | 1.36.7 | Update after host workaround; does not fix this bug by itself |
| containerd | 2.2.3-k3s1 | Fixed upstream in 2.3.8 | Prefer a K3s release bundling >=2.3.8 when available |
| Authentik | Desired 2026.8.7; live mixed | 2026.11.0 | Forward-converge after DB backup; never force downgrade |
| n8n | 2.50.8 | 2.50.8 | Already current; stop rollback/re-update loop |
| Nextcloud | 35.0.2 | 35.0.3 | Update after DB recovery and backup; keep manually managed |
| Immich | 3.4.2 | 3.4.2 stable | Current; skip 4.0.0-rc.0 in stable |
| Open WebUI | 0.13.5 | 0.13.5 | Current |
| open-terminal | 0.19.0 admin; 0.17.7 members | 0.19.0 | Reconcile all member terminals |
| Matrix Synapse | 1.166.0 | 1.166.0 stable | Current; skip 1.167.0rc1 in stable |

The future K3s containerd bump and host profile fix must be tested against
the actual kernel audit log. Installing a newer AppArmor package or kernel
without observing the denial count is not proof of repair.

## Recommended remediation sequence

No step below has been executed.

### Phase 0 - approval and safety

1. Approve containment of the exposed SSH key and the update automation.
2. Choose a maintenance window for host work.
3. Do not reboot worker-b or begin K3s/kernel upgrades yet.
4. Confirm whether `diag-318047` was an intentional test. If not, treat it as
   a security incident.

### Phase 1 - containment

1. Delete live app and pods for `diag-318047`; verify no non-Git diagnostic
   apps remain.
2. Rotate the exposed VPS SSH key, update `authorized_keys`, reseal
   `holmes-vps-ssh`, and verify Holmes/VPS connectivity with the old key
   removed.
3. Pause update-sentinel and ImageUpdater for n8n, Authentik, and other
   stateful applications until their health and ignore-tag logic is fixed.
4. Keep a written record of the current live and Git tags before changing
   anything.
5. Preserve current Longhorn/config backups and take a logical Authentik
   database backup before its forward migration.

### Phase 2 - prove the AppArmor fix outside production

1. Create a disposable K3s VM on Proxmox with the same Ubuntu/kernel/K3s
   generation as production.
2. Reproduce the failure with a simple parent/child signal test and a
   PostgreSQL readiness/query test.
3. Load the corrected, upstream-derived AppArmor profile.
4. Require all of the following before touching production:
   - parent-to-child signals succeed;
   - PostgreSQL accepts real queries and survives a deliberate crash
     recovery;
   - a Go entrypoint starts its child repeatedly without spinning;
   - no relevant `signal` or `ptrace` AppArmor denials appear;
   - container restarts do not reproduce the issue.
5. Test the K3s/OS update set on this VM as well. This host-level lane is
   essential; a separate namespace in the broken production cluster cannot
   test a kernel, containerd, or AppArmor fix.

### Phase 3 - repair production in dependency order

1. Install the validated profile on worker-a, master, and worker-b before any
   node reboot.
2. Add database `startupProbe` settings so a legitimate long recovery is not
   killed by liveness. Keep liveness enabled after startup so a genuinely
   stuck process can recover. This is resilience after the root-cause fix,
   not a substitute for it.
3. Verify private, Matrix, and Immich PostgreSQL with SQL queries, stable
   restart counts, and clean logs.
4. Repair Authentik by moving forward to 2026.11.0; verify worker migrations,
   server/worker version consistency, login, and task processing.
5. Recover n8n, AFFiNE, Nextcloud, MAS, Matrix, and Immich. Validate each
   data path, not only its HTTP process.
6. Run the full signup journey and clean up the test identity.
7. Re-run PostgreSQL dumps and restic, then verify the snapshot and perform a
   small restore test before declaring recovery complete.

### Phase 4 - repair update-sentinel before re-enabling it

1. Fix the alias-block boundary bug and add the multi-alias regression test.
2. Add a shared-dependency health gate; dependency failure means alert and
   skip rollback.
3. Add database-migration awareness. By default, do not auto-rollback
   stateful applications after a migration has started. Prefer roll-forward;
   use an old image only when the previous schema is known compatible or a
   pre-upgrade database restore is part of the runbook.
4. Limit stable automation to approved patch updates. Major upgrades require
   an explicit promotion PR and verified backup.
5. Test against three scenarios:
   - n8n with PostgreSQL down: no application rollback;
   - Authentik 2026.11.0 with slow readiness: no downgrade;
   - a deliberately broken stateless test image: rollback works.
6. Re-enable first in experimental, then stable after a soak period.

### Phase 5 - staged updates

1. Promote the tested OS/AppArmor/K3s set to one production node at a time.
   If a K3s release with containerd >=2.3.8 is available, prefer it and verify
   that the custom profile can eventually be retired.
2. Update Nextcloud to 35.0.3 after a verified backup.
3. Reconcile member terminal images to 0.19.0.
4. Pin shared PostgreSQL to a specific version and plan any major upgrade as
   a separate database migration.
5. Keep Immich and Matrix on stable releases; do not promote release
   candidates through the stable channel.
6. Run health, synthetic journey, backup, and soak gates between batches.

## Stable and experimental operating model

The recommended model is two release channels with separate host testing,
not two copies of every terabyte of user data.

```text
Git main
  |
  +-- experimental channel
  |     - separate K3s VM or small experimental cluster
  |     - new kernel/K3s/AppArmor/containerd tested here
  |     - isolated test databases restored from sanitized backups
  |     - new application versions and synthetic journeys
  |     - automatic update experiments, never stable production data
  |
  |     promotion PR: pins + test evidence + soak result
  v
stable channel
  - production Git revision and version/digest lockfile
  - no unapproved major or database migrations
  - rolling, gated host maintenance
  - full backups and verified restore before promotion
```

### Rules

1. Stable and experimental never share a writable database or PVC.
2. Experimental uses small representative data sets or sanitized restores.
   It does not need a full copy of the 1.5 TiB Nextcloud volume to test a
   database migration; capacity and storage checks are separate stable
   gates.
3. Each channel has a manifest of exact image versions or digests. Do not use
   mutable `latest` tags.
4. Experimental receives updates first and is allowed to fail without user
   impact.
5. Promotion is a PR from the tested experimental lockfile to stable. A
   failed gate stops promotion; it does not trigger a production downgrade.
6. Major database upgrades require a roll-forward or restore-backup plan.
7. Host updates use the experimental VM first, then one stable node at a
   time.
8. A previous stable manifest is retained for fast stateless rollback.

### Promotion gates

- All required pods Ready at desired replica count; no Pending or crash loop.
- No mixed versions within a deployment.
- Zero relevant AppArmor denials and successful in-container signal test.
- Zero unexplained restart increase during the soak.
- Real SQL, cache, and application data-path checks pass.
- Signup, SSO, Nextcloud, AFFiNE, Matrix/MAS, Immich, and n8n journeys pass.
- PostgreSQL dumps, restic snapshot, offsite copy, and a sample restore pass.
- ArgoCD Synced/Healthy and no stuck operation.
- At least 72 hours soak for normal patches and 7 days for major database
  migrations.
- Release notes and migration notes reviewed.

## What "100% uptime" requires

Stable/experimental reduces change-induced outages. It does not remove the
current single points of failure:

- one Kubernetes control-plane node;
- single-instance PostgreSQL, Redis, and other stateful workloads;
- several RWO volumes that cannot be actively mounted on two nodes;
- the master VM's Proxmox host, plus shared site power and networking;
- maintenance that requires the only database instance to stop.

For materially higher availability, the next architecture stage should add:

1. Three control-plane nodes, or an explicit acceptance of control-plane
   downtime.
2. Three-node PostgreSQL HA using CloudNativePG or Patroni, spread across
   hosts, with tested automatic failover.
3. Two or more replicas for stateless applications, with anti-affinity and
   PodDisruptionBudgets.
4. Replicated ingress and replicated or application-level storage.
5. Maintenance-safe database failover and connection draining.
6. A second physical host for the control plane if physical-host failures
   must be survived; a second VM on the same Proxmox machine is not host HA.
   Confirm physical worker placement and spread replicas across failure
   domains.
7. External synthetic monitoring, a public status page, and a defined SLO.
   Even 99.9% permits about 43 minutes of downtime per month; literal 100% is
   not a credible guarantee for this environment.

The practical target is: no user-visible failure from routine updates, fast
failover for host loss where HA exists, and explicit maintenance notices for
components that remain single-instance.

## Immediate decisions requested

1. Approve Phase 1 containment, including deleting `diag-318047` and
   rotating its exposed key.
2. Approve a disposable K3s VM for the AppArmor A/B test.
3. Approve the forward repair for Authentik to 2026.11.0 rather than another
   rollback.
4. Choose the recommended hybrid stable/experimental model, or require a
   full second cluster with the extra cost and operational burden.
5. Choose the maintenance window for host profile rollout and subsequent
   one-node-at-a-time updates.

Until those decisions are made, the safe course is no node reboots, no kernel
or K3s upgrades, and no further automatic stateful-application updates.

---

## Post-remediation addendum

Date: 2026-12-08 (UTC). This section records what was executed after the
read-only report above. The pre-remediation evidence is intentionally left
unchanged.

### Outcome

The common-mode AppArmor failure was reproduced on an isolated K3s canary, a
minimal stacked-peer policy was proven there and on production, all three
nodes were patched, database dependencies were recovered in order, the
Authentik Longhorn volume was recovered without deleting it, a fresh restic
snapshot and sample restore passed, release channels were created, and the
platform updates were applied one node at a time. At the latest checkpoint
all ArgoCD applications were Synced/Healthy, all 34 Longhorn volumes were
healthy, and no non-Running/non-Completed pods remained.

### Containment, credential rotation, and automation guards

- Deleted the unsanctioned `diag-318047` application and its key-logging pod.
- Suspended `update-sentinel` and scaled ImageUpdater to zero before
  repairing their write paths.
- Rotated the exposed VPS SSH key, removed the old authorized key, and
  verified both direct PC access and the Holmes `vps-shell` path.
- Fixed the sentinel alias-boundary bug. Ignore-tag writes are now bounded by
  both the application alias and the `commonUpdateSettings` block.
- Added shared-PostgreSQL outage and schema-migration guards. Sentinel no
  longer treats a platform-wide database outage as a bad release and does not
  automatically downgrade schema-migrating applications.
- Corrected ImageUpdater ignore-tag placement for n8n, Authentik,
  cloudflared, and mcp-server. Healthy current versions are not blacklisted.
- Five stdlib sentinel regression tests pass. Temporary copies of the real
  values files confirmed that n8n and Authentik tags are inserted only into
  their own aliases.
- ImageUpdater and the sentinel remain paused pending a real experimental
  workload lane. When re-enabled, their only write target is `experimental`.

Key commits on `main`: `b9ea87e` (containment), `55ddd10` (rotated sealed
secret), `6316c55` (Authentik forward version), `5326cc1` (n8n media egress),
`73d64cd` (AppArmor/canary scripts), and `4b798ed` (sentinel hardening).

### AppArmor and canary evidence

The persistent policy is `scripts/apparmor/cri-containerd.apparmor.d`, loaded
from `/etc/apparmor.d/` on every node. It preserves the rendered containerd
policy and adds only the stacked-peer compatibility needed here:

```text
signal (send,receive) peer=cri-containerd.apparmor.d//&unconfined,
ptrace (trace,tracedby,read,readby) peer=cri-containerd.apparmor.d//&unconfined,
```

It does not grant a broad `peer=unconfined` rule.

Canary VM 404 (Proxmox, 2 vCPU, 3 GiB RAM, 20 GiB disk) reproduced the
signal failure on kernel 7.0.0-44, K3s v1.36.1, and containerd 2.2.3. With
the profile loaded, SIGURG/SIGTERM and process-wait checks passed, including
across K3s restart and host reboot. A throwaway PostgreSQL 18 workload
returned `canary_probe=42`, survived an explicit-PID crash, and returned 42
after restart.

The candidate platform set was then tested on the canary: Ubuntu kernel
7.0.0-48, AppArmor 5.0.2, K3s v1.36.7+k3s1, and containerd 2.3.7-k3s1.
K3s 1.36.7 still ships containerd 2.3.7, so the host profile remains
required; upgrading K3s alone is not the fix.

Production checks after the update found no
`cri-containerd.apparmor.d` signal denials on master or worker-a. Worker-b
emitted Chromium-specific `ptrace read` denials for the Scrapling browser
(`peer="chromium//&cri-containerd.apparmor.d"`). A real Scrapling fetch of
`https://example.com` returned the expected page content, so this is a
non-fatal browser sandbox/ptrace audit class, not the PostgreSQL signal
failure. It is monitored rather than answered with a broad ptrace grant.

### Database, storage, and signup recovery

- Recreated the Matrix, shared/private, and Immich PostgreSQL pods after the
  host profile was loaded; all three recovered and passed SQL checks.
- Recovered n8n and AFFiNE. n8n `2.50.8` returned `{"status":"ok"}`; AFFiNE
  migrations completed and its HTTP health check returned 200.
- Verified Matrix versions, Immich `pong`, Nextcloud
  `needsDbUpgrade=false`, and real SQL `select 1` on Authentik, shared
  PostgreSQL, and Immich PostgreSQL.
- Forward-recovered Authentik server and worker to `2026.11.0`; the
  sentinel-created downgrade is not used again.
- Proved the full invite-redemption journey at origin/workflow level with a
  Resend-delivered test address, including Authentik user creation, used
  invite code, Moonfin persona provisioning, and PIN extraction.
- Found and fixed the media-provisioning network path with the narrow
  `allow-n8n-aiostreams-https` policy to `100.82.13.16/32:443`. The third
  synthetic journey produced `media_ok=true`. All synthetic users, codes,
  personas, executions, and scratch exports were removed.
- Hardened the redemption failure path. `Extract PIN` now treats a PIN or an
  intentional tier skip as handled; a real media error sets `media_ok=false`
  and routes through an explicit failure branch. That branch deletes the
  just-created Authentik user, sends a Gotify alert, returns HTTP 502, and
  does not consume the invite code or send the welcome email. The initial
  Delete URL had an extra `=` before `{{ ... }}` and returned 404; the
  evaluated URI was captured and corrected. A synthetic media-invalid user
  then returned 502, left zero Authentik users, and left the code unused;
  a synthetic valid journey returned 200 with `media_ok=true`. The structural
  regression test is `workflows/n8n/test-redemption-workflow.py`; the final
  active workflow version is `96f87134-213a-463d-a04e-e7ce49b46764`.

The dangerous storage incident was the Authentik volume
`pvc-7e55a42b-44a4-451a-991e-b5a7018ba8c5`. It faulted with iSCSI/engine
timeouts, SCSI medium errors, and ext4 remounts read-only. Deleting only the
PostgreSQL pod did not fix the underlying loop. Recovery retained the healthy
master replica and temporarily set `numberOfReplicas: 1` to stop the
rebuild/restart cycle. The volume mounted read/write on worker-b, WAL
recovery and checkpoint completed, PostgreSQL became ready, and a
create/insert/select/drop probe passed. A fresh 23 MiB dump was written to
`recovery-backups/authentik-post-recovery-20261207T234459Z.sql.gz`. The volume
was then returned to `numberOfReplicas: 2` and remained healthy; at the latest
checkpoint all 34 volumes were healthy.

The precise low-level trigger of the master replica I/O timeout is not
proven. The recovery evidence is health, successful writes, fresh dumps, and
the absence of new sampled SCSI/ext4 errors, not a complete filesystem or
application-integrity audit.

### Backups

- The accidentally started real restic run completed as snapshot `047ed1f4`
  (2026-12-07 23:54:02, 3.124 GiB). It was not counted until its success was
  read back from the log and repository.
- Removed the retired Firecrawl target from `scripts/backup/pg-backup.sh`.
  The fixed script dumped ten databases and exited 0 at
  `20261208-000016`.
- Ran another full restic backup after the fix; snapshot `510b5647`
  completed. Restored the fresh
  `pg-dumps/authentik-20261208-000016.sql.gz` from that snapshot into
  `/var/backups/restore-test-20261208`; gzip validation passed and the dump
  contained 230 `CREATE TABLE public.authentik` statements.
- Earlier sample restores from `047ed1f4` also passed for Authentik and
  `llm-proxy-db.sql.gz`.

A full-system disaster-recovery exercise and a live-application restore
have not been performed. A two-file/sample restore is not a complete DR
proof. The scheduled 02:30 restic run was read back successfully. The first
scheduled 06:30 watchdog run was then observed at `20261208-063003`:
`WATCHDOG ok (vps=2 pg=30 lh=33 target_free_kib=31566156)`.

### Release channels and GitOps ownership

The homelab now uses:

- `experimental` — integration and canary lane; ImageUpdater/sentinel write
  target when their lane is enabled.
- `stable` — production lane; only promotion merges change it.
- `main` — historical landing/archive branch.

The live root application tracks `stable`. Stable and experimental app
source revisions differ intentionally; stable references `stable` and
experimental references `experimental`. Promotion is a reviewed PR after
canary checks and a 72-hour normal-workload soak.

Root tracking-label failures were also fixed. Plain directory apps that
contain their own `application.yaml` now exclude it from their own source.
Kustomize-native app directories must not be given a `directory:` block:
doing so makes ArgoCD treat `kustomization.yaml` as a manifest. This rule is
documented in `docs/release-channels.md`.

The website repository also has `experimental` and `stable` branches and a
release-channel document. Its production Worker remains `workers/site`.
Cloudflare Workers Builds is now configured to build production from
`stable`: the `Deploy default branch` trigger runs `npx wrangler deploy` from
`/workers/site/`, while `Deploy non-production branches` covers all branches
except `stable` and runs `npx wrangler versions upload`. Version URLs are
enabled and the Worker's public `workers.dev` production route remains
disabled.

The Cloudflare agent setup was also completed. Cloudflare skills were
installed with the Hermes-specific skills target, the `cloudflare` MCP server
was added at `https://mcp.cloudflare.com/mcp`, and browser OAuth succeeded
(`7` tools advertised). The server is enabled and `whoami` plus read-only
Workers/Builds API calls were exercised. The optional `cf` CLI was not needed
because wrangler and the MCP server provide the required access.

A production build triggered from `stable` completed successfully in about
49 seconds. A subsequent push-triggered build (`406d9ea`) also completed
successfully. The first stable deploy exposed a preview-lane regression: the
production config did not contain `preview_urls`, so the deploy turned
`previews_enabled` off and the experimental aliases returned 404. The fix is
`preview_urls: true` in both `stable` and `experimental`. Version URLs were
re-enabled, experimental version `5682c570-e8ea-4c02-9704-0c76ad0436ac` was
uploaded with alias `experimental`, and both the alias and version URL
returned HTTP 200 with 72,810 bytes while `enabled` remained `false`.

### Production update set

All three nodes now run Ubuntu kernel 7.0.0-48, AppArmor 5.0.2, K3s
v1.36.7+k3s1, and containerd 2.3.7-k3s1. Worker-b and worker-a were
updated first. The master was updated last, after a fresh backup and
restore test.

NetBird was not upgraded to the new major release. Worker-b was returned to
0.77.1 and held. Master remains on its prior 0.72.2 and is held; worker-a
remains on 0.77.1 and is held.

Master did not complete a normal reboot. Its NFSv4 backup mount to
`100.82.13.16` kept the shutdown path alive with repeated lease-check
failures after networking stopped; a Proxmox hard reset was required. K3s,
the AppArmor profile, NetBird, all pods, and all 34 volumes recovered. This
shutdown/NFS ordering issue is an open prevention item: the mount options
and shutdown dependency must be fixed before the next maintenance reboot.

A shutdown guard is now installed and enabled on all three nodes:
`longhorn-nfs-shutdown-guard.service`. It detects the Longhorn manager's
NFSv4 backup mount in the manager mount namespace and lazily detaches it
before containerd/networking stop. The guard was verified against the real
backup mount, detached it successfully, and a subsequent on-demand Longhorn
backup completed and remounted the target. The unit uses the manager's mount
namespace and does not alter Longhorn's persistent backup configuration.

### Monitoring corrections

Kuma's public Nextcloud probe began returning Cloudflare 403/429 after
recovery, while the origin and a real browser path were healthy. The monitor
now checks the internal Nextcloud service with the public Host header, so it
measures service health rather than Cloudflare bot mitigation. The desktop
restic heartbeat had the same failure mode: the backup completed, but its
public `status.mysweetpea.cc` push returned 403. The desktop script now pushes
through the internal Traefik route with the same Host header. Both heartbeat
paths were exercised successfully; the desktop script is local to the PC and
is not part of the GitOps tree.

### Final verification snapshot

- All nodes Ready; all three report kernel 7.0.0-48, K3s v1.36.7+k3s1,
  containerd 2.3.7-k3s1, and an enabled AppArmor profile.
- All ArgoCD applications Synced/Healthy; `root-homelab` Synced.
- All 34 Longhorn volumes healthy; no non-Running/non-Completed workload pod.
- Authentik, shared, and Immich PostgreSQL returned `select 1`.
- n8n health OK; AFFiNE HTTP 200; Matrix versions 200; Immich `pong`;
  Nextcloud `needsDbUpgrade=false`.
- Real Scrapling fetch returned expected page content.
- SealedSecrets `holmes-llm` and `holmes-dispatcher` were adopted as managed
  existing secrets; their data hashes were unchanged and both report
  `Synced=True`. This cleared the two remaining Degraded application health
  statuses.
- Scheduled `pg-backup.sh` run `20261208-020001` dumped 10 databases; scheduled
  restic run `20261208-023001` completed as snapshot `e00003ad`. A targeted
  restore of the fresh Authentik dump passed gzip validation and contained 230
  Authentik tables. A manual post-run watchdog returned
  `WATCHDOG ok (vps=2 pg=30 lh=33 target_free_kib=32241020)`.
- Website experimental version upload `5682c570` returned HTTP 200 at
  `https://experimental-site.mysweetpea.workers.dev`; the Worker's public
  `workers.dev` production route remains disabled. Cloudflare Builds
  production deploys from `stable` and both manual and push-triggered builds
  completed successfully.
- Redemption failure semantics were exercised in both directions: a
  media-invalid synthetic user returned HTTP 502 with no leftover Authentik
  user or consumed code, and a valid synthetic user returned HTTP 200 with
  `media_ok=true`. All synthetic users, codes, personas, and executions were
  removed.
- The scheduled `20261208-063003` watchdog returned
  `WATCHDOG ok (vps=2 pg=30 lh=33 target_free_kib=31566156)`.
- A final sweep found all 53 ArgoCD applications Synced/Healthy, all 47 active
  Kuma monitors up, 34 attached Longhorn volumes healthy, and no
  non-Running/non-Completed pods. The unattached `syncthing-config-restore`
  volume remains an ownership question, not a healthy production volume.
- Cloudflare MCP remained enabled and connected with seven tools. One PC
  curl returned HTTP 200 for both `https://mysweetpea.cc/` and
  `https://experimental-site.mysweetpea.workers.dev`; a later production
  curl returned HTTP 403 Managed Challenge while the experimental alias
  remained 200. This is challenge-limited client verification, not evidence
  of an origin outage.

### Edge and VPS exposure corrections (December 8 late)

A follow-up review confirmed that the home router has no destination-NAT
port-forwarding rules and rejects unsolicited WAN input. Cloudflare Tunnel
serves most application hostnames, but `media.mysweetpea.cc` and
`aiostreams.mysweetpea.cc` are intentionally DNS-only to the VPS, so Cloudflare
Access/WAF/bot controls do not protect those two paths. No additional Access
applications were added: n8n remains the only public admin UI, while the other
admin interfaces use private MetalLB addresses.

Live Cloudflare state had drifted back to Bot Fight Mode enabled. The supported
`PUT /zones/{zone}/bot_management` operation was used to set only
`fight_mode=false`; a subsequent read confirmed it remained false and the
other bot/AI settings were unchanged. Free-plan Bot Fight Mode is not skippable
by WAF rules, so the Telegram/webhook skip and existing rate limits remain the
compatibility/security posture. A scripted OIDC discovery request returned
HTTP 200 without `cf-mitigated` after the change.

LiteLLM host port 4000 was publicly reachable because Docker published it on
all interfaces. The enabled `litellm-netbird-only.service` now drops TCP/4000
arriving on the VPS public interface (`enp0s6`) in `DOCKER-USER`; its unit is
tracked at `scripts/vps-security/litellm-netbird-only.service`. The container
was not recreated. Public `129.213.11.104:4000` is blocked, NetBird
`100.82.13.16:4000` remains reachable, loopback health returns 200, and the
direct media/AIOStreams routes still return their expected 302/200 responses.

### Open items after this addendum

1. Complete a 72-hour normal-workload soak before any production promotion to
   `main`.
2. Validate the NFS shutdown guard on the next planned reboot; do not treat
   the manual unmount/remount test, scheduled backups, or the observed
   `systemctl stop` `ExecStop` path as a substitute for a clean reboot.
3. Perform a broader restore/DR drill and a fuller database/filesystem
   consistency review. Root-cause the earlier master replica I/O timeout if
   it recurs.
4. Enable ImageUpdater/sentinel only for a genuine experimental write lane;
   `main` remains review-only.
5. Exercise the complete public browser redemption flow through Cloudflare.
   PC checks intermittently receive Managed Challenge (production returned
   200 then 403; the experimental alias remained 200). The full interactive
   redemption flow has only been proven at origin/workflow level.
6. HA work (control-plane, databases, stateless replicas, and storage) is
   still required for higher availability; release channels alone do not
   provide it.
7. Rotate credentials exposed in diagnostic output. The VPS SSH key was
   rotated; the n8n media admin token and PostgreSQL password also appeared
   in tool output during debugging and need coordinated secret/credential
   rotation. No secret values are recorded here.

### Branch simplification (December 8 late)

The separate `stable` branch was retired in both repositories. References to
it above are historical; the current release model is `main` for production
and `experimental` for preview/canary work.

- Website: Cloudflare Builds targets `main` for production, and its
  non-production trigger excludes `main`. The production config retains
  `preview_urls: true`; the Worker's public `workers.dev` production route
  remains disabled and Version URLs remain enabled. Production build
  `6eb018cb-e195-429e-ae93-a3449722117f` and experimental build
  `86cfddf2-f319-4ebd-8d24-0a85f9d645b8` succeeded. Apex, `www`, and the
  experimental alias all returned HTTP 200 after the cutover.
- Homelab: `bootstrap/root-application.yaml` and all 60 live Git source
  references now use `main`; experimental manifests remain on
  `experimental`. After the cutover, all 53 ArgoCD Applications were
  Synced/Healthy. The `stable` branch was then deleted from both repositories.

The current operational procedure is `docs/release-channels.md` in each
repository.

### Update lane re-enablement (December 8 late)

The update lane was re-enabled in a deliberately narrow first cohort instead
of a canary cluster: ImageUpdater and the sentinel write to `main` and the CR
tracks only rollback-safe apps with no schema-migrating database (homepage,
flaresolverr, docling, open-terminal, element-web). Gotify was removed from
the cohort before enforcement because its 2 GiB volume holds a SQLite
database, not a cache. The planned one-week `DRY_RUN=1` burn-in was
skipped at the owner's direction on 2026-12-08, so the sentinel enforces
immediately. The `experimental` branch was deleted the same day; open item 4
above is superseded by this cohort model.
