#!/usr/bin/env python3
"""Give every Open WebUI member their own open-terminal, automatically.

Runs in-cluster on a schedule. Reads the user list and the terminal connection
list out of the open-webui pod (its sqlite is the only place OWUI keeps them),
creates a terminal deployment for each member that lacks one, and rewrites the
connection list with a per-user access grant so the terminal shows up in that
member's chats and nowhere else.

Idempotent: reconciles existing resources and reuses their API keys. `--dry-run`
prints what it would do.
"""

import hashlib
import json
import os
import re
import secrets
import subprocess
import sys

NS = os.environ.get("NAMESPACE", "private")
MEMBER_ID = re.compile(r"^term-[0-9a-f]{8}$")
OWUI_DEPLOY = os.environ.get("OWUI_DEPLOY", "deploy/open-webui")
IMAGE = os.environ.get("TERMINAL_IMAGE", "ghcr.io/open-webui/open-terminal:0.19.4")
SHARED_CONNECTION_ID = os.environ.get("SHARED_CONNECTION_ID", "term-1")
DOC_LIBS = os.environ.get("DOC_LIBS", "reportlab python-pptx openpyxl python-docx")
DRY = "--dry-run" in sys.argv

READ_PY = r"""
import json, os, sqlite3
db = sqlite3.connect(os.environ.get('OWUI_DB', '/app/backend/data/webui.db'))
users = [{"id": i, "email": e, "name": (n or e.split('@')[0]), "role": r}
         for i, e, n, r in db.execute("select id, email, name, role from user")]
# OWUI renamed this key once already. Find whichever key currently holds the
# machine list instead of hardcoding a name; fail loudly if none/ambiguous.
key, conns = None, []
for k, raw in db.execute("select key,value from config where key like '%.connections'"):
    try:
        v = json.loads(raw)
    except (ValueError, TypeError):
        continue
    if isinstance(v, list) and any(isinstance(c, dict) and 'url' in c and 'id' in c for c in v):
        if key and key != k:
            raise SystemExit('FATAL: ambiguous OWUI machine keys, refusing to guess')
        key, conns = k, v
if key is None:
    if not db.execute("select 1 from config where key='machines.connections'").fetchone():
        raise SystemExit('FATAL: no OWUI machine-connection key found - unsupported version')
    key = 'machines.connections'
models = []
for mid, base, name, params, meta in db.execute(
        "select id, base_model_id, name, params, meta from model where base_model_id is null and is_active=1"):
    models.append({"id": mid, "name": name, "params": params, "meta": meta})
print(json.dumps({"users": users, "models": models,
                  "conn_key": key, "connections": conns}))
"""

MODEL_PY = r"""
import json, sqlite3, sys, time
payload = json.load(sys.stdin)
db = sqlite3.connect('/app/backend/data/webui.db')
now = int(time.time())
target = payload["terminal_id"]
for mid in payload["model_ids"]:
    row = db.execute("select meta from model where id=?", (mid,)).fetchone()
    if not row:
        continue
    meta = json.loads(row[0] or "{}")
    if target:
        meta["terminalId"] = target
    else:
        meta.pop("terminalId", None)
    db.execute("update model set meta=?, updated_at=? where id=?", (json.dumps(meta), now, mid))
db.commit()
print("models updated:", len(payload["model_ids"]))
"""

WRITE_PY = r"""
import json, os, sqlite3, sys
payload = json.load(sys.stdin)
conns, key = payload['conns'], payload['key']
db = sqlite3.connect(os.environ.get('OWUI_DB', '/app/backend/data/webui.db'))
db.execute("insert into config(key,value,updated_at) values(?,?,cast(strftime('%s','now') as integer)) "
           "on conflict(key) do update set value=excluded.value, updated_at=excluded.updated_at",
           (key, json.dumps(conns)))
db.commit()
# A silent no-op here used to restart OWUI every cron tick. Verify the write
# actually landed before the caller is allowed to restart anything.
row = db.execute("select value from config where key=?", (key,)).fetchone()
if not row or json.loads(row[0]) != conns:
    raise SystemExit('FATAL: connection write did not persist to ' + key)
print(len(conns))
"""


def run(*cmd, stdin=None, check=True):
    res = subprocess.run(cmd, input=stdin, capture_output=True, text=True)
    if check and res.returncode != 0:
        print("FAILED:", " ".join(cmd), file=sys.stderr)
        print(res.stderr[:800], file=sys.stderr)
        raise SystemExit(1)
    return res


def kubectl(*args, stdin=None, check=True):
    return run("kubectl", "-n", NS, *args, stdin=stdin, check=check)


def slug_for(user_id):
    return hashlib.sha256(user_id.encode()).hexdigest()[:8]


def read_state():
    res = kubectl("exec", OWUI_DEPLOY, "--", "python", "-c", READ_PY)
    return json.loads(res.stdout)


def apply(manifest):
    if DRY:
        name = manifest.split("name: ", 1)[1].split("\n", 1)[0]
        print("  would apply:", name)
        return
    kubectl("apply", "-f", "-", stdin=manifest)


def exists(kind, name):
    return kubectl("get", kind, name, check=False).returncode == 0


def terminal_manifests(slug, user, api_key):
    name = f"open-terminal-{slug}"
    labels = lambda pad: (f"{pad}app: open-terminal\n{pad}role: member\n"
                          f"{pad}instance: {slug}")
    pvc = f"""apiVersion: v1
kind: PersistentVolumeClaim
metadata:
  name: term-{slug}
  annotations:
    argocd.argoproj.io/sync-options: Prune=false
  labels:
{labels('    ')}
spec:
  accessModes: [ReadWriteOnce]
  storageClassName: longhorn
  resources:
    requests:
      storage: 5Gi
---
apiVersion: v1
kind: Secret
metadata:
  name: term-{slug}
  labels:
{labels('    ')}
type: Opaque
stringData:
  api-key: "{api_key}"
---
apiVersion: apps/v1
kind: Deployment
metadata:
  name: {name}
  labels:
{labels('    ')}
spec:
  replicas: 1
  strategy:
    type: Recreate
  selector:
    matchLabels:
      app: open-terminal
      instance: {slug}
  template:
    metadata:
      labels:
{labels('        ')}
    spec:
      automountServiceAccountToken: false
      tolerations:
        - key: node.kubernetes.io/not-ready
          operator: Exists
          effect: NoExecute
          tolerationSeconds: 60
        - key: node.kubernetes.io/unreachable
          operator: Exists
          effect: NoExecute
          tolerationSeconds: 60
      securityContext:
        fsGroup: 1000
      containers:
        - name: terminal
          image: {IMAGE}
          env:
            - name: OPEN_TERMINAL_API_KEY
              valueFrom:
                secretKeyRef:
                  name: term-{slug}
                  key: api-key
            - name: OPEN_TERMINAL_EXECUTE_TIMEOUT
              value: "300"
            - name: TOKEN_TTL
              value: "60m"
            - name: HOME
              value: /home/user
          ports:
            - containerPort: 8000
          resources:
            requests:
              cpu: 50m
              memory: 128Mi
            limits:
              cpu: 500m
              memory: 1Gi
          volumeMounts:
            - name: data
              mountPath: /home/user
      volumes:
        - name: data
          persistentVolumeClaim:
            claimName: term-{slug}
---
apiVersion: v1
kind: Service
metadata:
  name: {name}
  labels:
    app: open-terminal
    instance: {slug}
spec:
  selector:
    app: open-terminal
    instance: {slug}
  ports:
    - port: 8000
      targetPort: 8000
"""
    return name, pvc


def connection_for(slug, user):
    return {
        "id": f"term-{slug}",
        "name": f"{user['name']}'s workspace",
        "enabled": True,
        "url": f"http://open-terminal-{slug}.private.svc.cluster.local:8000",
        "path": "/openapi.json",
        "key": None,  # filled from the secret
        "auth_type": "bearer",
        "config": {
            "access_grants": [
                {
                    "principal_type": "user",
                    "principal_id": user["id"],
                    "permission": "read",
                }
            ]
        },
    }


def conns_equal(a, b):
    """Compare full connection dicts (url, key, config.access_grants, enabled, etc), ignoring dict key order."""
    return json.dumps(a, sort_keys=True) == json.dumps(b, sort_keys=True)


def secret_key(slug):
    res = kubectl(
        "get", "secret", f"term-{slug}", "-o", "jsonpath={.data.api-key}", check=False
    )
    if res.returncode != 0 or not res.stdout.strip():
        return None
    import base64

    return base64.b64decode(res.stdout.strip()).decode()


def install_doc_libs(slug):
    """One-time pip install so 'make me a PDF' works on the first try."""
    name = f"open-terminal-{slug}"
    res = kubectl(
        "exec",
        f"deploy/{name}",
        "--",
        "sh",
        "-c",
        f"python3 -c 'import reportlab, pptx' 2>/dev/null || pip3 install --user --quiet {DOC_LIBS}",
        check=False,
    )
    print(f"  doc libs {name}: {'ok' if res.returncode == 0 else 'deferred'}")


def seed_folders(deploy, user_id):
    """OWUI's file browser needs this dir inside the member's terminal PVC."""
    path = f"/home/user/.open-webui/users/{user_id}/folders"
    res = kubectl("exec", deploy, "--", "sh", "-c",
                  f"[ -d {path} ] || mkdir -p {path} && chown user:user {path}",
                  check=False)
    if res.returncode != 0:
        print(f"  WARN folders not seeded for {user_id[:8]}: {res.stderr[:160]}", file=sys.stderr)


def main():
    state = read_state()
    members = [u for u in state["users"] if u["role"] == "user"]
    conns = state["connections"]

    wanted, created = [], []
    for user in members:
        slug = slug_for(user["id"])
        name = f"open-terminal-{slug}"
        print(f"member {user['email']} -> {name}")
        key = secret_key(slug) or secrets.token_hex(16)
        name, manifests = terminal_manifests(slug, user, key)
        if not exists("deployment", name):
            created.append(slug)
        else:
            print("  reconciling existing terminal")
        apply(manifests)
        conn = connection_for(slug, user)
        conn["key"] = key
        wanted.append(conn)

    # Keep everything that is not a per-member terminal (the shared admin one,
    # or anything added by hand in the UI).
    kept = [c for c in conns if not MEMBER_ID.match(str(c.get("id", "")))]
    merged = kept + wanted

    # Model meta can only carry ONE terminal id, and it is validated against
    # what the user can actually reach. With a single member we can point the
    # shared models at their terminal so new chats open with it selected; with
    # several members there is no per-user slot for it, so leave it empty and
    # they pick once (the sidebar then remembers it for that chat).
    bases = state.get("models", [])
    target = f"term-{slug_for(members[0]['id'])}" if len(members) == 1 else ""
    if bodies_changed := [
        b for b in bases if json.loads(b.get("meta") or "{}").get("terminalId") != (target or None)
    ]:
        if DRY:
            print(f"would set meta.terminalId={target or '(none)'} on {len(bodies_changed)} models")
        else:
            kubectl("exec", "-i", OWUI_DEPLOY, "--", "python", "-c", MODEL_PY,
                    stdin=json.dumps({"terminal_id": target, "model_ids": [b["id"] for b in bases]}))
            print(f"model meta.terminalId set to {target or '(none)'} on {len(bodies_changed)} models")

    stale = [c for c in conns
             if MEMBER_ID.match(str(c.get("id", "")))
             and c.get("id") not in {w["id"] for w in wanted}]

    changed = not conns_equal(conns, merged)
    if changed:
        if DRY:
            print("would rewrite connections:", [c["id"] for c in merged])
        else:
            kubectl("exec", "-i", OWUI_DEPLOY, "--", "python", "-c", WRITE_PY,
                    stdin=json.dumps({"conns": merged, "key": state["conn_key"]}))
            print("connections rewritten (live without restart: OWUI 0.14 Config.get reads SQLite per request)")
    else:
        print("connections already current:", [c["id"] for c in merged])

    for conn in stale:
        print("stale connection for a removed member:", conn["id"])
        slug = conn["id"][5:]
        if not DRY:
            kubectl("delete", "deploy", f"open-terminal-{slug}", "--ignore-not-found")
            kubectl("delete", "svc", f"open-terminal-{slug}", "--ignore-not-found")

    if created and not DRY:
        for slug in created:
            kubectl("rollout", "status", f"deploy/open-terminal-{slug}",
                    "--timeout=150s", check=False)
            install_doc_libs(slug)

    if not DRY:
        for user in members:
            seed_folders(f"deploy/open-terminal-{slug_for(user['id'])}", user["id"])


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        key = "0123456789abcdef0123456789abcdef"
        name, rendered = terminal_manifests("abc12345", {"id": "u1"}, key)
        assert name == "open-terminal-abc12345"
        assert rendered.count(f'api-key: "{key}"') == 1
        for marker in ("storage: 5Gi", "Prune=false", "automountServiceAccountToken: false",
                       'OPEN_TERMINAL_EXECUTE_TIMEOUT', 'value: "300"', 'TOKEN_TTL',
                       'value: "60m"', "cpu: 500m", "memory: 1Gi", "tolerationSeconds: 60"):
            assert marker in rendered, marker
        import inspect
        assert 'rollout", "restart"' not in inspect.getsource(main), "never restart open-webui for connection updates (0.14 reads DB live)"
        assert slug_for("u1") == slug_for("u1") and slug_for("u1") != slug_for("u2")
        base_c = [{"id": "term-abc12345", "url": "http://t:8000", "key": "k1", "config": {"access_grants": [{"principal_id": "u1"}]}}]
        assert conns_equal(base_c, [{"key": "k1", "config": {"access_grants": [{"principal_id": "u1"}]}, "url": "http://t:8000", "id": "term-abc12345"}])
        assert not conns_equal(base_c, [{**base_c[0], "url": "http://other:8000"}])
        assert not conns_equal(base_c, [{**base_c[0], "config": {"access_grants": [{"principal_id": "u2"}]}}])

        # dynamic key discovery: current OWUI and a hypothetical future rename
        import sqlite3, io, tempfile, contextlib
        tdb = tempfile.mktemp(suffix='.db')
        os.environ['OWUI_DB'] = tdb
        c = sqlite3.connect(tdb)
        c.execute('create table config("key" text primary key, value json, updated_at bigint)')
        c.execute('create table user(id text, email text, name text, role text)')
        c.execute('create table model(id text, base_model_id text, name text, params json, meta json, is_active int)')
        c.execute("insert into config values('tool_server.connections','[]',0)")
        c.execute('insert into config values(?,?,0)',
                  ('machines.connections', json.dumps([{'id': 'term-1', 'url': 'u'}])))
        c.commit(); c.close()
        for expected in ('machines.connections', 'agent.connections'):
            if expected == 'agent.connections':
                c = sqlite3.connect(tdb)
                c.execute("update config set key='agent.connections' where key='machines.connections'")
                c.commit(); c.close()
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                exec(READ_PY, {})
            assert json.loads(buf.getvalue())['conn_key'] == expected, expected
        os.environ.pop('OWUI_DB', None)
        os.unlink(tdb)
        print("selftest ok")
    else:
        main()
