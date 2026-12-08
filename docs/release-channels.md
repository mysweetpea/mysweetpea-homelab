# Release channels

## Branches

- `experimental` — integration and canary lane. All changes land here first.
  The disposable K3s canary (Proxmox VM 404) and validation scripts target this
  branch.
- `main` — production lane. The `root-homelab` Application and every production
  Application/values reference use `main`. Merge into it only after the gates
  below pass.

The previous `stable` branch was retired on 2026-12-08. `main` is now the
single production source of truth; there is no third release branch.

## Change flow

1. Commit the change on `experimental` and push it.
2. Verify on the canary:
   - render/validate every changed chart or kustomization;
   - run `python3 apps/monitoring/update-sentinel/test_sentinel.py`;
   - run the relevant service checks in `scripts/canary/`;
   - confirm zero relevant `cri-containerd.apparmor.d` denials and no restart
     growth.
3. Soak on `experimental` for **72 hours** under normal scheduled workloads.
   A backup/restore check is required for changes touching storage, databases,
   secrets, or the backup chain.
4. Open a promotion PR from `experimental` to `main`. The PR must include the
   exact commits, canary evidence, soak start/end, and rollback/forward-fix
   plan. Promote application/config changes but keep production manifests on
   `targetRevision: main`; never copy experimental branch references into
   `main`. Schema-migrating applications are forward-fixed, never automatically
   downgraded.
5. Merge the PR, wait for ArgoCD to converge, and run the production health
   sweep before declaring promotion complete.

Emergency fixes use the same path with an abbreviated, explicitly recorded
risk review. If production must be stopped from taking changes, pause ArgoCD
auto-sync/ImageUpdater/sentinel rather than committing untested work to `main`.

## Automation boundary

- ImageUpdater and the sentinel write to `main` (cohort 1, 2026-12-08).
- Cohort 1 is limited to stateless apps: homepage, gotify, flaresolverr,
  docling, open-terminal, element-web. Stateful apps (nextcloud, authentik,
  immich, matrix, PostgreSQL, ...) stay hand-pinned until each is promoted.
- The sentinel runs with `DRY_RUN=1` during the burn-in week: it health-checks
  every bump and alerts, but writes nothing. Flip to `DRY_RUN=0` after a clean
  week.
- Everything else on `main` still arrives through reviewed promotion merges.

## Application ownership and branch references

The root application is the sole owner of `apps/**/application.yaml`.

Production manifests on `main` use `targetRevision: main`; the corresponding
experimental manifests use `targetRevision: experimental`. Keep those
branch-specific references intact when promoting so the two lanes remain
isolated.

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

Before deleting or renaming a release branch, search every `targetRevision`
and verify live ArgoCD Applications no longer reference it.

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

A canary pass is not a production guarantee. The promotion gates still require
workload readiness, deep service checks, complete signup/redemption, healthy
storage, and a verified restore.
