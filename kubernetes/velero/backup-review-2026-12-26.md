# Backup and restore review, December 26, 2026

The [claim inventory](coverage-2026-12-26.csv) covers 69 bound PVCs in 21
namespaces, excluding temporary recovery tests. The daily Velero schedule
includes namespaces containing 45 of them. Namespace selection alone says
nothing about whether file contents were copied.

## Observed protection

| Evidence                                        | Claims | Scope                                                                                           |
| ----------------------------------------------- | -----: | ----------------------------------------------------------------------------------------------- |
| Completed Velero pod volume backups on NAS      |      4 | Home Assistant config, Music Assistant data, Paperless data and media                           |
| Completed Barman backups for four CNPG clusters |      8 | Bikely, Bikely Dev, GitLab Rails and Paperless databases, counting data and WAL claims together |
| Scheduled local TrueNAS snapshots               |      1 | Vault, 14 daily snapshots observed                                                              |
| Manual local snapshot only                      |      1 | Uptime Kuma MariaDB before the slim rollout                                                     |
| No content backup verified                      |     55 | Includes 18 CNPG claims and six storage test claims                                             |

This inventory joins running pod mounts, PVCs, Velero PodVolumeBackups,
CloudNativePG Backup and ScheduledBackup resources, and TrueNAS snapshot
inventory. It cannot exclude other backups outside those systems. A Barman
entry means a cluster-level backup completed. It does not establish that
individual volumes were copied, every WAL segment is recoverable, or a
database restore has been tested. Local ZFS snapshots share the source NAS
failure domain. Backups of live files may need application-level recovery.

## Priorities

1. Protect irreplaceable content. Check independent copies of the 1,598 Gi
   Immich photo library, GitLab repositories and object storage, Nextcloud
   data and Mailu mail storage. Verify capacity, change rate and an independent
   destination before enabling bulk transfers. Avoid copying backup buckets
   into themselves.
2. Establish and restore-test base backups for Ghostfolio, Home Assistant,
   Immich, Mailu and Nextcloud PostgreSQL clusters. Check WAL recovery.
   Replicas and a positive archiving condition alone do not demonstrate this.
   Add a consistent MariaDB backup for Uptime Kuma and verify Vault recovery
   away from the primary NAS.
3. Review the remaining claims with application owners. Separate configuration,
   uploads and historical data from caches, replicas and disposable tests.
   Confirm recovery objectives before assigning retention and schedules.

## Changes and evidence

- On TrueNAS 28 MASTER the installed TNS CSI 0.24.1 driver cannot update
  properties on regular snapshots. Use VolumeSnapshotClass `tns-detached`
  explicitly. The original classes remain unchanged. Detached copies use
  full replication within the source pool, so budget space and time. No CSI
  upgrade or changes to running volumes were needed. A 1 Gi disposable
  tns-nvmeof-nvme claim passed snapshot, restore to a second PVC and SHA-256
  comparison of 8 MiB of random data. The restored PVC, snapshot and
  VolumeSnapshotContent were removed. Delete dependent clones before deleting
  the snapshot. Other storage protocols were not tested.
- The Velero 1.19 transfer pod used the Velero namespace SELinux level and
  could not read a different namespace's private volume. A disposable backup
  reproduced the permission denial. The dedicated velero-data-mover SCC uses
  root and spc_t for cross-namespace filesystem access with RuntimeDefault
  seccomp, no privileged containers and no privilege escalation. The agent
  drops all capabilities. The transfer pods retain file access and ownership
  capabilities. No additional account was granted SCC access. The existing
  velero-server account has cluster-admin. Treat access to that account and
  the backup namespace as sensitive.
- The daily policy uses the PVC label `backup.claffey.cloud/method: filesystem`
  for the two home application volumes. Paperless retains its pod annotation.
  Verify the individual PodVolumeBackup entries after any policy change.
  The manual run `nas-daily-proof-20261226` used the daily template and
  completed 2,367 items and four volume backups with zero errors or warnings.
  The next scheduled run is due December 27 at 02:00 UTC.
- Restore `home-verify-1` copied both home volumes into new claims in a
  network-isolated namespace. Verification containers replaced the original
  services. Six Home Assistant files and three Music Assistant files matched
  the source by SHA-256. This was a file check, not an application failover.
- The initial restores retained source OVN addresses. The default restore
  modifier now removes generated OVN and CNI status annotations before pod
  creation. A per-restore modifier replaces the default. Include the rule
  from [restore-network.yaml](base/restore-network.yaml) in custom modifiers.
  Always use new PVCs, isolate network access and verify fresh addresses
  before running a restored service alongside production.
- After the final changes, `recovery-final` and `recovery-restore-final`
  completed without errors or warnings. The restored pod on the same node
  received a different IP and returned the original SHA-256 checksum.
