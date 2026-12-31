# Authentik DR snapshot archive (NEVER mount or auto-apply)

`ak-full-export-2026-08-17.yaml` is a historical full-instance export taken on
2026-08-17. It is kept **only** as a manual disaster-recovery reference.

It is intentionally outside `../blueprints/` so it is **not** included in
ConfigMap `authentik-blueprints` and **never** applied by `authentik-worker`.

Why: on 2026-12-31 00:40 UTC this snapshot auto-applied during the Authentik
2026.11.1 rollout and overwrote live state with August values — resetting
`group.users` (`sweetpea` to `[4, 7]`, evicting all six members), resetting admin
pk 4's username/email back to `sweetpea`, reverting TOTP `digits` to 8, reverting
the backup-only MFA recovery-code expression policy, detaching the `groups` scope
mapping from Nextcloud, and restoring 404 logo URLs. Members passed password
verification and then got `Permission denied` (`policies/denied.html`) on every
SSO application.

For disaster recovery, restore the Authentik Postgres backup / SealedSecret-backed
state (see `docs/disaster-recovery.md`) rather than applying this snapshot over a
live instance with newer users and memberships.
