# Retiring GitLab MinIO on OKD

Planning snapshot, 2026-12-24. No storage changes have been applied. Keep the current service, credentials, route and PVC until all consumers have moved and recovery has been tested.

## Scope and decision

The GitLab MinIO Deployment runs the December 2017 release on the 100 GiB `gitlab-system/gitlab-minio` PVC. The service is `gitlab-minio-svc` on port 9000. The route is `minio.apps.okd.claffey.cloud`. The largest directories under /export were registry (6.5 GiB), velero-backups (961 MiB) and gitlab-artifacts (14 MiB). These sizes are estimates. Use S3 listings for migration totals.

Evaluate the existing NAS endpoint `https://minio.claffey.cloud:9000` first. Confirm support status, capacity, certificate trust, availability during OKD outages and backup coverage. The PVC uses TrueNAS NFS, so a second bucket on the same NAS could share its failure domain. Require an independent, restorable copy on separate storage. Never point a new MinIO binary at the old data directory.

## Before scheduling downtime

1. Inventory all 14 visible bucket directories through S3. Record object counts, sizes, metadata, versions, lifecycle rules, incomplete multipart uploads and active writers. Check access logs for consumers outside GitLab and Velero. Include runner-cache and tmp. Confirm whether clients use presigned URLs through the existing route.
2. Provision empty, dedicated buckets per consumer. Check for name collisions. Give Rails, Toolbox, Registry and Velero separate credentials scoped to their buckets. Use Vault or cluster-only Secrets. Keep the CNPG backup credentials separate. Test TLS and put, get, list, multipart and delete on disposable objects from the consumer networks.
3. Confirm working recovery for Rails PostgreSQL, Gitaly, Registry metadata if enabled, and GitLab encryption secrets. The latest daily Velero run had no GitLab PodVolumeBackups. GitLab had no CNPG Backup or ScheduledBackup records. Take a [GitLab Toolbox backup](https://docs.gitlab.com/charts/backup-restore/backup/), export it independently of the source and rehearse a same-version isolated restore. Include a separate Registry backup. Verify repository clone, artifact download and registry pull. Stop if any recovery check fails.
4. Stage a copy through the S3 API with a client tested against both endpoints. Preserve metadata and versions where required. Compare key sets, byte totals and streamed SHA-256 hashes. Multipart ETags alone cannot establish equality. Investigate mismatches before cutover. Keep sensitive listings outside Git.

## Move Velero first

- Add a [second BackupStorageLocation](https://velero.io/docs/v1.19/locations/) and Secret. Keep the original location named default intact. Update both the rendered manifests and values in kubernetes/velero/base. Use a distinct bucket or prefix. Preserve the existing Kopia repository password securely.
- Run a separate Paperless backup to the new location. Confirm the new repository is Ready and both data and media PodVolumeBackups complete. Restore to temporary volumes in isolation and compare media hashes. Keep the previous daily schedule until this succeeds.
- Set the daily schedule's storageLocation explicitly to the new location. Verify the next scheduled backup and restore. Migrate any other implicit default users. Retain the old endpoint and repository for at least the remaining retention window (daily TTL is 30 days). Verify older backups and any longer retention requirements before retiring it. Keep an independent copy of the old repository and metadata. Avoid two writers to a Kopia repository.

## GitLab cutover window

1. Keep a local recovery checkout and the GitHub mirror current. Argo CD reads GitLab, so test the recovery path if GitLab becomes unavailable. Stage distinct new Secret names and a revert commit plan. Verify each consumer's current bucket and endpoint without printing credentials.
2. Pause runners, drain jobs and background writes, stop other upload clients, quiesce Rails and Sidekiq writes and put the [Registry in read-only mode](https://docs.gitlab.com/administration/packages/container_registry/). Verify writes have stopped. Capture a final consistent backup, copy the delta and repeat the comparisons. Reconcile any source deletions against the inventory before switching.
3. Update the GitLab CR in kubernetes/gitlab-system/base/gitlab.yaml through Argo CD. Switch the [Rails object store](https://docs.gitlab.com/charts/advanced/external-object-storage/) from gitlab-object-storage, Toolbox from gitlab-object-storage-s3cmd and Registry from gitlab-registry-storage to their staged equivalents. Keep the source PVC mounted only by the old deployment. Check operator reconciliation and pod readiness.
4. Check existing upload and artifact downloads, LFS, packages, Registry pulls by digest and Toolbox access. Allow controlled test writes only. Run a test pipeline, retrieve its artifact, push and pull a test image and verify the next backup. Reopen writes and resume runners after all checks succeed. Monitor errors, queue depth and source traffic.

## Rollback and retirement

For failed checks, freeze writes. Before new writes, revert the GitLab CR references to the original Secrets and verify reads before reopening. After new writes, reconcile changed objects, deletions and corresponding database records back to the old system under freeze first. If consistency is uncertain, keep writes stopped and recover from the last verified, mutually consistent backup. For Velero, revert schedule targeting independently and preserve both locations.

After the retention window, confirm zero source traffic and test recovery with the old endpoint unavailable. Update Homepage and Uptime Kuma references. Remove the old route, service and deployment through GitOps in a separate change. Protect the PVC from Argo CD pruning until its contents are explicitly cleared for disposal. Retire old credentials and storage last.
