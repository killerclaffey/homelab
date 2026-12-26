# StackRox remediation backlog for December 26, 2026

At 17:42 UTC Central reported 270 High alerts, 63 distinct fixable Critical CVEs,
414 distinct fixable Important CVEs, 133 image-age violations, 10 privileged
container violations and 5 latest-tag violations. The High count includes runtime
events. One CVE can affect many workloads.

[Container evidence](baseline-2026-12-26.csv) covers the four image and privilege
policies. The rows include 73 application, 46 operator or managed infrastructure
and 231 OKD container findings, grouped by workload and container. Each row
shows distinct CVE counts and one example component fix, prioritizing Critical.
Central's component versions are leads for selecting a rebuilt image. They do
not establish that a compatible upstream image exists or that a CVE is exploitable.

## Work queue

1. **Restore visibility first. High benefit, low operational risk.** Of 199
   Central image records associated with homelab-cluster, 196 had components and
   a scan within 24 hours. External Secrets v0.20.4 and the local Ghostfolio
   3.103.0 tax-timeout build lacked scan timestamps. Verify registry access for
   oci.external-secrets.io and repository-specific pull access for Ghostfolio.
   Retry the deployed digests. BusyBox 1.38 had a timestamp and zero components.
   Inspect its package inventory before accepting coverage. Ten integrations
   were healthy, six uninitialized and none unhealthy. Recheck after CI pods exit.
2. **Application images. High benefit, moderate risk.** Start with Uptime Kuma
   under uptime-kuma (10 Critical, 83 Important, matching digest). Test a rebuilt
   image against a database copy and verify probes and notifications. Check
   Music Assistant under homeassistant (23, 85) and Home Assistant (9, 23)
   against their runtime digests first. Stage compatible releases and test
   playback, automations and device access. Next evaluate immich-server (2, 53)
   with an isolated media import. Compare the candidate scans with the CSV
   before proposing any pin changes.
3. **GitLab MinIO. High benefit, high recovery risk.** The gitlab-system MinIO
   image has 11 Critical and 3 Important findings and exceeds 90 days. Review
   service reachability and GitLab dependencies now. Preserve its bucket,
   credentials and Velero location through at least January 25, 2027 inclusive.
   The latest observed legacy expiration was January 25 at 02:00:37 UTC.
   Recheck expirations, other consumers and restore access before any retirement
   decision. A prior isolated legacy restore (paperless-check-02) completed.
   Of 32 legacy backups, 5 completed and 27 partially failed. Treat the latter
   as incomplete recovery points.
4. **Operator-managed infrastructure. High benefit, high operational risk.**
   Review the OCM registration image (11 Critical, 69 Important) with
   platform-hardening and the OCM configuration owner. All five latest tags
   are OCM hub controllers. Determine how the operator selects compatible
   versions before pinning. Next review cert-manager controller (10, 17)
   and webhook (10, 15), then the Immich CNPG database image (5, 25 per
   instance). Validate admission, certificate renewal and database restore
   in isolation. Use the parent custom resource or operator release channel.
5. **Privileged services and OKD. High disruption risk.** Review both TrueNAS
   CSI workloads, the TNS node plugin, both thunderbolt-storage workloads,
   AMD labeller and virt-handler with their owners. Document host access needs
   before testing reduced privileges. The remaining three are OKD node-exporter,
   insights-runtime-extractor and iptables-alerter. Track these and the OKD
   controller-manager (10 Critical, 16 Important) against the cluster release.
   Validate registry health and cluster operators before a separate upgrade.

## Interpreting the evidence

The join uses Central violation container names, running pod namespaces,
workload names or owner prefixes, and regular and init container statuses.
239 rows matched the Central digest exactly. For 104 different digest rows
check image index versus architecture manifests and rollout timing before
attributing the findings. Seven rows lacked a running match. Recheck those
workloads before scheduling fixes. Argo application names come from resource
status. Indirect entries infer the parent from the managed namespace and CR.
A dash means no matching direct application or running digest was established.

For follow-up, compare protected pipeline stackrox-report.json results with
the deployed image and Central scan time. Confirm the affected policy clears
after rollout. The dashboard counts Central records, which can include
short-lived jobs. The CSV is a point-in-time snapshot.
