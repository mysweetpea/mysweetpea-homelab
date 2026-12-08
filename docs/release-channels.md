# Release channels

## Branch model

- `main` is the only branch and the only deployable source of truth. The
  `stable` branch was retired on 2026-12-08 and `experimental` was deleted the
  same day; the homelab has no second branch.
- A branch stages work only if something renders it. ArgoCD renders `main`;
  nothing rendered `experimental`, so it was a holding pen, not a canary.
  (The website keeps its own `experimental` branch because Cloudflare Workers
  Builds deploys every non-production branch as a live preview.)
- Host-level testing uses the disposable K3s canary VM (Proxmox VM 404), not a
  branch. Application-level changes use render checks and the running cluster.

## Change flow

1. Make the change on `main` locally and validate:
   - render/validate every changed chart or kustomization;
   - run `python3 apps/monitoring/update-sentinel/test_sentinel.py`;
   - run the relevant checks in `scripts/canary/` when host state is touched.
2. For host, storage, database, secret, or backup-chain changes, prove it on
   the canary VM first. A canary pass is not a production guarantee.
3. Commit and push to `main`; ArgoCD converges automatically.
4. Run the health sweep: workloads Ready at desired replica count, no restart
   growth, zero relevant `cri-containerd.apparmor.d` denials, ArgoCD
   Synced/Healthy, and service journeys green.
5. If a change regresses, revert its commit on `main` and verify convergence.
   Schema-migrating applications are forward-fixed, never automatically
   downgraded.

Emergency fixes use the same path with an abbreviated, explicitly recorded
risk review. If production must be stopped from taking changes, pause ArgoCD
auto-sync/ImageUpdater/sentinel rather than committing untested work.

## Automation boundary

- ImageUpdater and the sentinel write to `main` (cohort 1, 2026-12-08).
- Cohort 1 is limited to rollback-safe apps with no schema-migrating
  database: homepage, flaresolverr, docling (model cache), open-terminal
  (workspace), element-web. Stateful apps (gotify, nextcloud, authentik,
  immich, matrix, PostgreSQL, ...) stay hand-pinned until each is promoted;
  restore their `applicationRefs` from git history when that happens.
- The sentinel enforces (`DRY_RUN=0`): it health-checks every bump and rolls
  back a failed update. Shared-database outages and schema-migrating apps are
  classified as infra and never auto-downgraded.
- After editing `applicationRefs`, trigger an explicit sync and verify the live
  CR. ArgoCD's diff does not see list-map removals, so a trimmed cohort can
  report `Synced` while the old refs remain live.
- Everything else on `main` arrives through reviewed human commits.

## Application ownership and source references

The root application is the sole owner of `apps/**/application.yaml`.

Every manifest uses `targetRevision: main`. Do not reintroduce branch-specific
revisions now that a single branch exists.

A plain directory-source app whose source path contains its own
`application.yaml` must set `directory.exclude: application.yaml`, or the
child overwrites the root tracking label.

Do not add a `directory:` block to a directory containing
`kustomization.yaml`: ArgoCD treats it as a plain directory and tries to
apply the `Kustomization` CR. Kustomize-native app directories
(`holmes-dispatcher`, `scrapling-loader`, `terminal-provisioner`) already
ignore `application.yaml`, because Kustomize only builds the resources
listed in `kustomization.yaml`; leave those sources as auto-detected
Kustomize.

## Canary mechanics

Canary VM 404 has no production secrets and no production PVCs. It must never
mount live Longhorn volumes or copy production databases into a shared
namespace. Use throwaway PostgreSQL/K3s workloads for destructive tests.

For chart-only changes, render with the same chart version as the target
Application and validate against a disposable namespace:

```bash
helm template <release> <chart> --version <version> \
  -f apps/<ns>/<app>/values.yaml > /tmp/rendered.yaml
kubectl apply --dry-run=server -f /tmp/rendered.yaml
```

A canary pass is not a production guarantee. The health gates still require
workload readiness, deep service checks, complete signup/redemption, healthy
storage, and a verified restore.
