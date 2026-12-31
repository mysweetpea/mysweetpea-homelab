# Live Authentik Blueprints (auto-mounted on `authentik-worker`)

**Only narrowly-scoped declarative blueprints belong here.** Every `*.yaml` file in
this directory is packed into ConfigMap `authentik-blueprints` (via
`build-configmap.py` -> `values.yaml` `additionalObjects`) and **auto-applied** to
production by Authentik's blueprint watcher and hourly `blueprints_discovery` cron.

- NEVER put a full-instance export (`authentik_core.user` / `authentik_core.group`
  entries, or snapshots of stage/policy/brand settings) in this directory.
  Blueprint apply overwrites M2M fields such as `group.users` and `user.groups`
  from the snapshot, wiping real member group memberships and app access.
- Full-instance snapshots are for manual DR reference only and live in
  `../blueprints-dr/` (not mounted, never auto-applied).
- Keep live blueprints converged with intentional DB state: an apply overwrites
  every field listed in the blueprint entry.

After editing a file here, regenerate the ConfigMap block in `values.yaml`:

```bash
python3 build-configmap.py   # run from this directory; replaces `additionalObjects` in ../values.yaml
```
