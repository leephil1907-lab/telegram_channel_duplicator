# Disaster recovery and off-site backups

Relay runs a daily backup worker inside the web service. It snapshots the complete
`TCD_DATA_DIR` tree, including every registered and guest workspace, YAML configuration,
workspace SQLite state, the account database, and Telegram/Telethon session files.
SQLite databases are copied through SQLite's online backup API so committed WAL data
is included consistently. Symbolic links and transient backup metadata are excluded.

## Storage and encryption

Archives are compressed, then encrypted locally with AES-256-GCM in authenticated
4 MiB chunks. The encryption key is a separate 32-byte URL-safe base64 secret; it is
never uploaded to R2. The encrypted archive is uploaded to Cloudflare R2 through its
S3-compatible API. After upload, Relay downloads the object again, checks SHA-256,
decrypts it, extracts it into a temporary isolated directory, and runs
`PRAGMA integrity_check` against every SQLite database found. This is a restore
verification drill, not a live restore. No customer workspace is overwritten.

The scheduler runs immediately on process start and then every 24 hours by default.
Retention is 30 days by default (configurable from 7 to 365 days). Old objects under
`relay-backups/` are deleted after a successful verified backup. R2 bucket versioning
and lifecycle settings can be configured independently as an additional layer.

## Render environment variables

Create a private Cloudflare R2 bucket and an R2 API token scoped to that bucket with
Object Read, Object Write and Object Delete permissions. Set these variables in the
Render web service environment:

| Variable | Value |
| --- | --- |
| `R2_ENDPOINT_URL` | `https://<account-id>.r2.cloudflarestorage.com` |
| `R2_BUCKET` | Exact R2 bucket name |
| `R2_ACCESS_KEY_ID` | R2 access key ID |
| `R2_SECRET_ACCESS_KEY` | R2 secret access key |
| `BACKUP_ENCRYPTION_KEY` | URL-safe base64 encoding of 32 random bytes |
| `BACKUP_ADMIN_TOKEN` | Long random token used only for protected backup API access |
| `BACKUP_INTERVAL_HOURS` | Optional; default `24` |
| `BACKUP_RETENTION_DAYS` | Optional; default `30` |

Generate the encryption key and admin token locally. Do not commit them, place them in
the repository, or send them in chat. Example generation commands:

```bash
python -c "import base64,secrets; print(base64.urlsafe_b64encode(secrets.token_bytes(32)).decode())"
python -c "import secrets; print(secrets.token_urlsafe(48))"
```

Keep an offline copy of `BACKUP_ENCRYPTION_KEY` in a password manager or secure
recovery vault. R2 archives are not recoverable without it. Rotate it only with a
planned re-encryption/migration of existing backups.

## Operations

The scheduler records the latest attempt and result in `/app/data/backup-status.json`.
This file contains operational metadata, not credentials. The status endpoint is
protected by `BACKUP_ADMIN_TOKEN`:

```bash
curl -H "X-Backup-Admin-Token: $BACKUP_ADMIN_TOKEN" \
  https://<your-render-service>/api/admin/backup/status
```

Trigger an immediate backup and full remote restore verification:

```bash
curl -X POST -H "Content-Type: application/json" \
  -H "X-Backup-Admin-Token: $BACKUP_ADMIN_TOKEN" \
  --data '{}' https://<your-render-service>/api/admin/backup/run
```

A successful result includes the R2 object key, encrypted size, SHA-256 digest,
SQLite verification count and isolated restored-file count. A failed attempt is
recorded as failed and leaves the last successful timestamp intact.

## Recovery procedure

1. Provision a fresh, private service and a new empty persistent data directory.
2. Retrieve the encrypted object from R2 using the configured bucket credentials.
3. Use the exact original `BACKUP_ENCRYPTION_KEY` to decrypt it with the Relay
   disaster-recovery module in a controlled environment.
4. Verify the archive manifest and SQLite integrity before approving a recovery.
5. Restore into the new empty data directory only after review, then start the service.
6. Confirm account login, workspace configuration, Telegram session validity and
   worker status. Telegram may require re-authentication if a session was revoked.

Automated verification deliberately does not write to the live workspace or prove that
Telegram will accept a copied authorization session indefinitely. It verifies the
archive's integrity and recoverability of its files and databases. A separate recovery
exercise on a fresh staging service is still required before relying on a disaster
recovery plan.
