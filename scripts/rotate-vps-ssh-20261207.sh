#!/usr/bin/env bash
# Rotate the exposed holmes-vps-ssh key without printing private key material.
# Run AFTER scripts/incident-contain-20261207.sh --apply.
set -euo pipefail

REPO="${REPO:-/home/mysweetpea/homelab/repos/mysweetpea-homelab}"
KUBESEAL="${KUBESEAL:-/home/mysweetpea/.hermes/cache/scratch/kubeseal}"
KEY_DIR="${KEY_DIR:-$HOME/.ssh/holmes-vps-20261207}"
KEY="$KEY_DIR/id_ed25519"
PUB="$KEY.pub"
VPS="ubuntu@100.82.13.16"
OLD_KEY_B64="AAAAC3NzaC1lZDI1NTE5AAAAIEkaQw9oQX+rEMu+6izUUON4RXPcZ6b0IBSyuzaKV2e+"
TARGET="$REPO/apps/monitoring/holmes/manifests/sealed-secret-vps-ssh.yaml"
APPLY=0
[[ "${1:-}" == "--apply" ]] && APPLY=1

for cmd in git kubectl ssh ssh-keygen awk base64; do command -v "$cmd" >/dev/null || { echo "missing: $cmd"; exit 1; }; done
[[ -x "$KUBESEAL" ]] || { echo "missing kubeseal: $KUBESEAL"; exit 1; }

if [[ "$APPLY" == 0 ]]; then
  echo "Would create a new ed25519 key in $KEY_DIR"
  echo "Would authorize it on $VPS, verify it, then remove the exposed key"
  echo "Would reseal holmes/holmes-vps-ssh and restart vps-shell"
  [[ -e "$KEY" ]] && echo "A key already exists and would be reused: $KEY"
  echo "Dry run only. Re-run with --apply to execute."
  exit 0
fi

read -r -p "Type ROTATE to replace the exposed VPS key: " answer
[[ "$answer" == "ROTATE" ]] || { echo "aborted"; exit 1; }

umask 077
mkdir -p "$KEY_DIR"
if [[ ! -f "$KEY" ]]; then
  ssh-keygen -q -t ed25519 -N "" -C "holmes-autopilot@homelab" -f "$KEY"
fi
chmod 700 "$KEY_DIR"
chmod 600 "$KEY"
chmod 644 "$PUB"
NEW_PUB="$(cat "$PUB")"
NEW_B64="$(awk '{print $2}' "$PUB")"
SSH_OPTS=(-i "$KEY" -o IdentitiesOnly=yes -o BatchMode=yes -o ConnectTimeout=10 -o StrictHostKeyChecking=accept-new)

new_key_works() {
  ssh "${SSH_OPTS[@]}" "$VPS" 'echo NEW_KEY_OK' 2>/dev/null | grep -qx NEW_KEY_OK
}

# Authorize first. Never remove the old key until the new one is proven usable.
if ! new_key_works; then
  kubectl -n holmes exec deploy/vps-shell -- env NEW_PUB="$NEW_PUB" sh -c \
    'ssh -i /ssh/id -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o BatchMode=yes '"$VPS"' "umask 077; grep -qxF \"$NEW_PUB\" ~/.ssh/authorized_keys || printf \"%s\\n\" \"$NEW_PUB\" >> ~/.ssh/authorized_keys"'
fi
new_key_works || { echo "new key cannot log in; old key left in place"; exit 1; }
echo "New key login verified"

# Remove every copy of the compromised public key, then prove it is gone.
ssh "${SSH_OPTS[@]}" "$VPS" \
  "tmp=\$(mktemp); grep -vF '$OLD_KEY_B64' ~/.ssh/authorized_keys > \"\$tmp\"; chmod 600 \"\$tmp\"; mv \"\$tmp\" ~/.ssh/authorized_keys"
! ssh "${SSH_OPTS[@]}" "$VPS" "grep -qF '$OLD_KEY_B64' ~/.ssh/authorized_keys"
new_key_works || { echo "new key failed after old-key removal"; exit 1; }
echo "Compromised key removed from authorized_keys"

# Seal the new private key. Only ciphertext is written to the repository.
cd "$REPO"
git diff --quiet && git diff --cached --quiet || { echo "tracked git tree is dirty; commit/stash first"; exit 1; }
git pull --ff-only origin main
TMP_SECRET="$(mktemp)"
TMP_SEALED="$(mktemp)"
trap 'rm -f "$TMP_SECRET" "$TMP_SEALED"' EXIT
chmod 600 "$TMP_SECRET" "$TMP_SEALED"
kubectl -n holmes create secret generic holmes-vps-ssh \
  --from-file=id="$KEY" --dry-run=client -o yaml > "$TMP_SECRET"
"$KUBESEAL" --controller-name sealed-secrets-controller --controller-namespace kube-system \
  -o yaml -f "$TMP_SECRET" > "$TMP_SEALED"
"$KUBESEAL" --validate -f "$TMP_SEALED"
cp "$TMP_SEALED" "$TARGET"
git diff --check
git add "$TARGET"
if git diff --cached --quiet; then
  echo "SealedSecret already matches the new key"
else
  git commit -m "security: rotate exposed Holmes VPS SSH key"
  git push origin main
fi

# Commit first, then apply; ArgoCD will converge to the same ciphertext.
kubectl apply -f "$TARGET"
for _ in $(seq 1 30); do
  TMP_KEY="$(mktemp)"
  kubectl -n holmes get secret holmes-vps-ssh -o jsonpath='{.data.id}' | base64 -d > "$TMP_KEY"
  chmod 600 "$TMP_KEY"
  LIVE_B64="$(ssh-keygen -y -f "$TMP_KEY" | awk '{print $2}')"
  rm -f "$TMP_KEY"
  [[ "$LIVE_B64" == "$NEW_B64" ]] && break
  sleep 2
done
[[ "$LIVE_B64" == "$NEW_B64" ]] || { echo "cluster secret did not converge"; exit 1; }
kubectl -n holmes rollout restart deployment/vps-shell
kubectl -n holmes rollout status deployment/vps-shell --timeout=120s
kubectl -n holmes exec deploy/vps-shell -- sh -c \
  'ssh -i /ssh/id -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o BatchMode=yes '"$VPS"' "echo ROTATED_SECRET_OK"' | grep -qx ROTATED_SECRET_OK
echo "ROTATION_OK"
echo "New private key backup: $KEY"