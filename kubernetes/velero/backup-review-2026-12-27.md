# Backup coverage, December 27, 2026 UTC

The [claim inventory](coverage-2026-12-27.csv) covers 69 bound claims in 21 namespaces.
Temporary recovery tests are excluded. Compared with the [previous review](backup-review-2026-12-26.md),
scheduled protection with observed backup evidence rose from 13 to 47 claims.

| Evidence               | Claims | Scope                                                                                   |
| ---------------------- | -----: | --------------------------------------------------------------------------------------- |
| Velero filesystem      |     18 | Completed pod volume backups joined by PVC UID                                          |
| Barman PostgreSQL      |     26 | Nine clusters, including data, replica and WAL claims represented by the cluster backup |
| MariaDB logical export |      1 | Uptime Kuma application database                                                        |
| Local ZFS snapshots    |      2 | Vault and Immich photos                                                                 |
| Unverified             |     22 | Includes six storage test claims                                                        |

## Scheduled Velero run

At 02:00 UTC, `daily-app-backup-20261227020047` completed on `nas` with
2,823 of 2,823 items, zero errors and zero warnings. Its 19 completed volume
backups reported 3,973,025,182 bytes including the SQL export. Retention is
30 days. Namespace selection covers 56 claims. Check the actual volume
backups to confirm content coverage.

The daily job now includes 9router, Mealie, Stirling PDF, WeeWX, Uptime Kuma,
five Nextcloud claims, Mailu mail storage, GitLab Gitaly and Paperless consume
and export. Both Paperless directories were empty. Home Assistant, Music
Assistant and Paperless data and media remain covered. These are live files.
GitLab still needs a coordinated restore plan for repositories, application
secrets, PostgreSQL and object storage. Keep GitLab MinIO available through
at least January 25, 2027. The latest observed legacy backup expiration was
02:00:37 UTC that day. Recheck expiration and dependencies before retirement.

## Database recovery

Uptime Kuma's exporter runs a single-transaction dump before Velero reads its
temporary volume. The scheduled run saved 7,033,492 bytes and the post-hook
removed the file. A separate backup, `kuma-export-check-20261227`, restored
through Velero into a namespace with network traffic blocked. Importing the
SQL into a fresh socket-only MariaDB recovered 28 tables and 22 monitors.

For recovery, restore the exporter pod and its volume into an isolated namespace.
Remove the exporter credential environment variable, clear the original network
annotations as in [restore-network](base/restore-network.yaml), and allow the
restore pod to read the owner-only file under its original UID. Import
`/dump/kuma.sql` into an empty `kuma` database before starting the application.
Provision user credentials separately. Recheck the storage engines after upgrades
because the transaction snapshot depends on InnoDB.

The five new PostgreSQL schedules use 14-day Barman retention and continuous
WAL archiving to NAS MinIO. Initial backups were triggered individually.
For each recovery test, use a separate namespace, matching PostgreSQL image,
source ObjectStore without retention management, and the original plugin's
server name under `externalClusters`. Bootstrap one recovery instance without
an outgoing WAL archiver. Verify that recovery has ended and compare public
table and column counts against the source.

| Database       | Daily UTC | First backup finished UTC | Tables | Columns |
| -------------- | --------- | ------------------------- | -----: | ------: |
| Ghostfolio     | 03:00     | 01:52:36                  |     32 |     295 |
| Mailu          | 03:15     | 01:58:58                  |     10 |      84 |
| Nextcloud      | 03:30     | 02:01:15                  |    173 |   1,279 |
| Home Assistant | 03:45     | 02:06:13                  |     13 |     148 |
| Immich         | 04:30     | 02:11:07                  |     85 |     583 |

Nextcloud's test instance omitted the two pg_stat_statements monitoring
views. Its application table and column counts matched, as did row counts
for the file cache and users. The recovery checks exercise physical restore
and WAL replay. They do not validate every record or a coordinated application
restore.

Mailu's first restore attempts started while the final WAL segment was still
open on the primary. A backup from a standby can complete before the last
segment reaches storage. Check the Backup resource's `status.endWal` against
`pg_stat_archiver.last_archived_wal` on the primary on the same timeline.
Wait for archival or run `SELECT pg_switch_wal();` on the primary and recheck.
The Mailu retry succeeded after archival. All five end segments were verified.

## Local snapshots and remaining gaps

TrueNAS task 2 snapshots `Hddwithcache/immich-photos-library` daily at
00:15 NAS local time, non-recursively, retaining 30 days. The first observed
snapshot was `auto-2026-12-26_20-48`. The 1.55 TiB library still needs an
independent destination for a full copy. Neither these snapshots nor Vault's
local snapshots protect against pool loss. NAS MinIO also shares NAS hardware.

Of the 22 unverified claims, six are storage tests. Review GitLab object
storage and StackRox database recovery first. The remainder includes Valkey,
monitoring history, map tiles, model data, benchmark data and the Renovate
cache. Confirm which can be regenerated before excluding them from recovery
plans.
