# Release channels

## Branches

- `experimental` — integration lane. All changes land here first. The disposable
  K3s canary (Proxmox VM 404) and the validation scripts target this branch.
- `stable` — production lane. The `root-homelab` Application and every
  Application/values reference use `stable`. Merge into it only after the gates
  below pass.
- `main` — historical default. Keep it as an archive/landing branch; production
  no longer tracks it.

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
4. Open a promotion PR from `experimental` to `stable`. The PR must include the
   exact commits, canary evidence, soak start/end, and rollback/forward-fix
   plan. Schema-migrating applications are forward-fixed, never automatically
   downgraded.
5. Merge the PR, wait for ArgoCD to converge, and run the production health
   sweep before declaring promotion complete.

Emergency fixes use the same path with an abbreviated, explicitly recorded
risk review. If production must be stopped from taking changes, pause ArgoCD
auto-sync/ImageUpdater/sentinel rather than committing untested work to
`stable`.

## Automation boundary

- ImageUpdater writes to `experimental`, never `stable`.
- The sentinel commits rollback pins to `experimental`, never `stable`.
- `stable` changes arrive through reviewed promotion merges only.
- ImageUpdater and the sentinel remain paused until their own canary tests pass.
  Re-enable the writer/updater only in the experimental lane; production
  `stable` stays paused in `values.yaml` until the promotion workflow itself is
  proven.

## Application ownership

The root application is the sole owner of `apps/**/application.yaml`.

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

A canary pass is not a production guarantee. The promotion gates still require
workload readiness, deep service checks, complete signup/redemption, stable
storage, and a verified restore.