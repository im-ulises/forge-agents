# Deployment notes

Templates, not a turnkey installer. Read each unit and script before using it; none of them has been run by anyone but the original author, on one VPS and one PC.

## Principles

- **Loopback only.** The controller binds `127.0.0.1`. Reach it through a private network (for example Tailscale Serve) or an access-controlled tunnel (`deploy/cloudflared.example.yml`; protect the **whole** hostname with an access policy). Never bind the controller to a public interface.
- **Separate users.** The controller and the worker run as different unprivileged users, so jobs executed by the worker cannot read `forge.sqlite3` or `controller.json`.
- **Credentials as read-only files.** The worker's config contains its token. In the systemd template it is root-owned and handed to the unit through `LoadCredential`, so a job cannot rewrite it to add grants or profiles.
- **Read-only code.** The templates assume code at `/opt/forge-link/current` (root-owned), data at `/var/lib/forge-link` (0700).

## Files

| File | Purpose |
| --- | --- |
| `deploy/forge-link-controller.service` | Controller unit (user `forge-link`, loopback port 8787) |
| `deploy/forge-link-worker.service` | VPS worker unit (user `forge-worker`) |
| `deploy/forge-link-backup.{service,timer}` | Online SQLite backup via `scripts/backup.py` |
| `deploy/forge-link-notifications.service`, `notifications.example.json` | Notification dispatcher; SMTP and Web Push settings (placeholders only) |
| `deploy/forge-link-supervisor.{service,timer}`, `deploy/user/*`, `deploy/autonomy/*.example.json` | Unattended-delivery supervisor and activity collectors (see [AUTONOMY.md](AUTONOMY.md); not activated by default) |
| `deploy/install-agents-user.sh` | Installs the multi-agent stack as systemd *user* units (see [MULTI_AGENT_OPERATIONS.md](MULTI_AGENT_OPERATIONS.md)) |
| `deploy/install-chat-user.sh`, `install-chat-tunnel-user.sh` | Forge Chat gateway and its tunnel |
| `deploy/contabo/`, `forge-chat-autodeploy.*` | UI-only auto-deploy runner for one specific VPS provider; shows the release/policy pattern, is not generic |
| `deploy/register-worker.ps1` | Windows scheduled-task registration for a PC worker |

## Minimal path

1. Install Python 3.11+. No packages are needed for the core.
2. `python3 forge_link.py init --data /var/lib/forge-link --url https://<your private https url>`; store the printed admin key in a password manager.
3. Run the controller unit; expose it only through your private network or tunnel.
4. In the panel, add a machine, download its JSON config (it is a credential), place it where the worker unit expects it, and start the worker.
5. Run a `system.info` job end to end before enabling `python.run`.

For a first look without any server, run `bash examples/quickstart.sh`.

## Notifications (optional)

Email uses SMTP (the example config uses a Resend SMTP relay; any SMTP server works); Web Push needs VAPID keys (`scripts/generate_vapid.py`) and the pinned packages in `requirements-notifications.lock.txt`. Install them with `pip install --require-hashes -r requirements-build.lock.txt` then `pip install --no-build-isolation --require-hashes -r requirements-notifications.lock.txt`. Delivery is at-least-once.

## Backup

```bash
python3 scripts/backup.py backup --data /var/lib/forge-link --dest /var/backups/forge-link --keep 14
python3 scripts/backup.py verify /var/backups/forge-link/<file>
python3 scripts/backup.py restore --backup /var/backups/forge-link/<file> --to /var/lib/forge-link-restored
```

Restore always targets a new directory.
