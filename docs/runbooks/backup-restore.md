# Runbook — backup and restore

Applies to the PostgreSQL database and the local object store. The same
procedure applies to any reviewed object-store adapter; only the snapshot
command changes.

## 1. Backup set

| Item | Why it is needed |
| --- | --- |
| PostgreSQL custom-format dump | Executions, events, evidence metadata, patches, validation runs, PR ledger, queue and audit |
| Object-store snapshot | Redacted evidence, validation reports and stored diffs |
| `manifest.json` from `scripts/build_backup_manifest.py` | SHA-256 and size of the dump and every object |
| Alembic revision at backup time | Proves the schema the dump expects |
| Encryption keys | Managed by the platform key service, never stored with the backup |

The manifest is the integrity anchor. Store it with the backup, write it to an
immutable location where available, and record its digest in the release or
incident ticket.

Proposed objectives for review (not yet approved by the platform owner):

- **RPO:** 1 hour for database changes, 24 hours for object content.
- **RTO:** 4 hours for a single-region restore.
- **Restore test cadence:** monthly into an isolated environment; full DR
  exercise quarterly.

## 2. Taking a backup

1. Confirm no migration is in progress.
2. Take a consistent database dump:

   ```bash
   pg_dump --format=custom --no-owner --no-privileges \
       --file var/backups/postgres.dump "$DATABASE_URL"
   ```

3. Snapshot the object-store root with the platform volume snapshot tool.
4. Build the manifest:

   ```bash
   uv run python scripts/build_backup_manifest.py \
       --database-dump var/backups/postgres.dump \
       --object-root var/object-store \
       --out var/backups/manifest.json
   ```

5. Encrypt and copy the dump, snapshot and manifest to the approved backup
   location. Verify the copy with the storage provider's checksum.
6. Record the manifest digest, Alembic revision and backup timestamp.

## 3. Restore (isolated environment first)

Never restore directly over a live database. Restore into an isolated
environment, verify, then switch traffic.

1. **Freeze writers.** Scale API and worker to zero, or block their database
   access. Do not let new jobs claim while the database is being replaced.
2. **Snapshot current state.** Even a damaged environment is evidence; keep a
   copy before overwriting.
3. **Restore PostgreSQL** from the custom dump into an empty database:

   ```bash
   createdb "$RESTORE_DATABASE_NAME"
   pg_restore --no-owner --no-privileges --exit-on-error \
       --dbname "$RESTORE_DATABASE_NAME" var/restore/postgres.dump
   ```

4. **Restore the object store** to the configured root. Preserve file modes and
   do not follow or recreate symlinks.
5. **Verify against the manifest** before starting anything. The restore drill
   runs the fixed sequence and refuses to continue on the first failure:

   ```bash
   uv run python scripts/run_restore_drill.py \
       --database-url "$RESTORE_DATABASE_URL" \
       --dump var/restore/postgres.dump \
       --manifest var/restore/manifest.json \
       --object-root var/restore/object-store \
       --snapshot-dir var/restore/snapshot \
       --confirm-disposable
   ```

   The standalone check remains available:

   ```bash
   uv run python scripts/verify_backup.py \
       --manifest var/restore/manifest.json \
       --database-dump var/restore/postgres.dump \
       --object-root var/restore/object-store
   ```

   Any missing or altered object, or an altered dump, is a hard failure. Do not
   continue. The drill also refuses a production-looking target unless
   `--allow-production-names` is set under a written exception.
6. **Run migrations** to the image's expected revision only when the restore
   target is a newer schema. `alembic current` must match the recorded revision
   before `alembic upgrade head`.
7. **Start one worker**, then the API. Confirm `/health/ready` and that the
   queue drains a synthetic signed event.
8. **Verify health and integrity.** Check audit chain continuity for a sample of
   executions, evidence hash reads, and the golden evaluation oracle run:

   ```bash
   uv run python scripts/run_golden_evaluation.py --provider oracle --enforce
   ```

9. Switch traffic, then scale workers to the normal replica count.

## 4. Verification rules

- A restore is **not complete** until `verify_backup.py` exits zero.
- Extra objects are reported and tolerated: they are content written after the
  snapshot. Missing or altered objects are not.
- A dump whose hash or size differs is rejected even if PostgreSQL accepts it.
- Audit rows are append-only. Restoring an older audit state is a data-loss
  event and must be recorded in the incident timeline.

## 5. Restore test

The repository tests the verification logic and the drill ordering directly:

```bash
uv run pytest tests/unit/test_backup_operations.py tests/unit/test_restore_drill.py
```

The tests cover an untouched backup, a tampered dump, a missing dump, a deleted
object, an altered object, a truncated object, extra objects, unsafe keys,
restore ordering, fail-fast behaviour and the production-target guard. The CI
PostgreSQL job performs a real dump/drop/restore drill against a disposable
service container; a live staging drill is performed by the platform team on the
cadence above.

## 6. Failure handling

| Failure | Action |
| --- | --- |
| Manifest signature or digest mismatch | Stop. Treat as tampering. Escalate to security. |
| Missing object | Restore the object from a second backup copy or accept the documented data loss with owner sign-off. |
| Database dump corrupt | Use the previous verified backup; record the RPO gap. |
| Restore succeeds but health fails | Keep writers frozen, inspect startup validation and database revision, do not force traffic. |
| Keys unavailable | Stop. Do not restore unencrypted copies. Contact the key owner. |
