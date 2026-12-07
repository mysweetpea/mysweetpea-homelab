#!/usr/bin/env bash
# Contain the 2026-12-07 AppArmor/update-sentinel incident.
# Dry-run by default; --apply deletes diag-318047 and pauses automated updates.
set -euo pipefail

REPO="${REPO:-/home/mysweetpea/homelab/repos/mysweetpea-homelab}"
APPLY=0
[[ "${1:-}" == "--apply" ]] && APPLY=1

cd "$REPO"
for cmd in git kubectl python3; do command -v "$cmd" >/dev/null || { echo "missing: $cmd"; exit 1; }; done

if [[ "$APPLY" == 0 ]]; then
  echo "Would delete: ArgoCD application argocd/diag-318047 and its holmes workloads"
  echo "Would pause: ImageUpdater (replicaCount 0) and update-sentinel (cronjob.suspend true)"
  echo "Current diagnostic resources:"
  kubectl -n argocd get application diag-318047 -o name 2>/dev/null || true
  kubectl -n holmes get pods -l app.kubernetes.io/instance=diag-318047 -o name 2>/dev/null || true
  echo "Current image-updater replicas: $(kubectl -n argocd get deploy argocd-image-updater-controller -o jsonpath='{.spec.replicas}' 2>/dev/null || echo missing)"
  echo "Current sentinel suspend: $(kubectl -n monitoring get cronjob update-sentinel -o jsonpath='{.spec.suspend}' 2>/dev/null || echo missing)"
  echo "Dry run only. Re-run with --apply to execute."
  exit 0
fi

read -r -p "Type CONTAIN to delete diag-318047 and pause update automation: " answer
[[ "$answer" == "CONTAIN" ]] || { echo "aborted"; exit 1; }

# Delete the unsanctioned key-printing app. It has no ArgoCD finalizer, so its
# workload must also be removed explicitly.
kubectl -n argocd delete application diag-318047 --ignore-not-found --wait=true
kubectl -n holmes delete deployment,replicaset,pod \
  -l app.kubernetes.io/instance=diag-318047 --ignore-not-found --wait=true

# Commit the durable pause before patching live state (GitOps self-heal law).
git diff --quiet && git diff --cached --quiet || { echo "tracked git tree is dirty; commit/stash first"; exit 1; }
git pull --ff-only origin main
python3 - <<'PY'
from pathlib import Path

sentinel = Path("apps/monitoring/update-sentinel/values.yaml")
s = sentinel.read_text()
old = '      schedule: "*/2 * * * *"       # updater reconciles every ~2min; 3min keeps up\n      concurrencyPolicy: Forbid\n'
new = '      schedule: "*/2 * * * *"       # updater reconciles every ~2min; 3min keeps up\n      suspend: true                   # incident freeze: no automated rollback until promoted via stable\n      concurrencyPolicy: Forbid\n'
if old not in s:
    if "suspend: true" not in s:
        raise SystemExit("sentinel anchor not found")
else:
    sentinel.write_text(s.replace(old, new, 1))

updater = Path("apps/infra/argocd-image-updater/values.yaml")
s = updater.read_text()
old = "# ImageUpdater CR — v1.2.1 controller is CR-driven.\n"
new = "# Incident freeze: ImageUpdater resumes only from the experimental channel.\nreplicaCount: 0\n\n# ImageUpdater CR — v1.2.1 controller is CR-driven.\n"
if old not in s:
    if "replicaCount: 0" not in s:
        raise SystemExit("image-updater anchor not found")
else:
    updater.write_text(s.replace(old, new, 1))
PY
git diff --check
if ! git diff --quiet; then
  git add apps/monitoring/update-sentinel/values.yaml apps/infra/argocd-image-updater/values.yaml
  git commit -m "chore: pause update automation during incident"
  git push origin main
fi

# Close the self-heal race immediately; these now match the committed state.
kubectl -n monitoring patch cronjob update-sentinel --type=merge -p '{"spec":{"suspend":true}}'
kubectl -n monitoring delete jobs -l batch.kubernetes.io/cronjob-name=update-sentinel --ignore-not-found --wait=true 2>/dev/null || true
kubectl -n monitoring delete jobs -l cronjob-name=update-sentinel --ignore-not-found --wait=true 2>/dev/null || true
kubectl -n argocd scale deployment argocd-image-updater-controller --replicas=0

# Verification: only declare success when the leak and both automation paths are gone.
! kubectl -n argocd get application diag-318047 >/dev/null 2>&1
[[ -z "$(kubectl -n holmes get pods -l app.kubernetes.io/instance=diag-318047 -o name 2>/dev/null)" ]]
[[ "$(kubectl -n monitoring get cronjob update-sentinel -o jsonpath='{.spec.suspend}')" == "true" ]]
[[ "$(kubectl -n argocd get deploy argocd-image-updater-controller -o jsonpath='{.spec.replicas}')" == "0" ]]
echo "CONTAINMENT_OK"