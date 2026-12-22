# Deploying GovKit

| Install | Address | Where | Update |
|---|---|---|---|
| workers.vc teams | dash.workers.vc | cohort VM, set up by `earnkit` | a push to `main` deploys it |
| LinkedTrust team | govkit.linkedtrust.us | VM 200, `/opt/govkit`, `govkit.service`, 127.0.0.1:8064 | `deploy/update-linkedtrust.sh` |

## LinkedTrust team

- Checkout `/opt/govkit`, its own: work on the code in the shared checkout, never here.
- Settings: `/opt/govkit/.env` (0600, not in git).
- Database `govkit` on VM 100. `govkit_owner` runs migrations (`GOVKIT_MIGRATE_DATABASE_URL`), `govkit_user` runs the app.
- systemd unit: `govkit-linkedtrust.service`, installed as `/etc/systemd/system/govkit.service`.
- nginx: `nginx-govkit.linkedtrust.us.conf`, installed in `/etc/nginx/sites-available/`.
- Sign-in: a LinkedTrust OIDC client with redirect `https://govkit.linkedtrust.us/accounts/linkedtrust/callback/`.

## Autodrop

`manage.py autodrop` syncs every org's task sources and opens a drop run where finished work is
waiting. A person approves; the command never does. Units: `govkit-autodrop.service` and
`govkit-autodrop.timer` (set `User` and `WorkingDirectory` per VM).
