# OCM hub images

The four images in controller-resources.yaml are development builds from 2026-12-23. Registration serves both the controller and webhook. Keep the OKD ImageStream tags in open-cluster-management-hub so registry pruning retains these manifests. The cluster currently uses only amd64 nodes.

## Quay source indexes

These upstream indexes can expire. The GitOps manifest pins the corresponding linux/amd64 child digests in the OKD registry.

- `quay.io/open-cluster-management/registration@sha256:2c98985987aef211e4da1ae566db34fe73fd5f4119778fba3137b33fb435af72`
- `quay.io/open-cluster-management/work@sha256:9f22e13b3c79f715c3b552a1d9ada34382d86fcd6ba07775a4e639c912a49351`
- `quay.io/open-cluster-management/placement@sha256:477a75e481b7117f3529b07a6716f79485c078197b0406cc8d370d87c20ad519`
- `quay.io/open-cluster-management/addon-manager@sha256:6889d8adc46d402e08922a65830a377ca2c96003e2c91c0314fc9da64fd51fd0`

## Refresh procedure

Select compatible builds for all four components and verify their linux/amd64 manifests. Copy each with `skopeo copy --preserve-digests` to a new build tag in the same OKD repository. Verify the stored digest and scan each destination with StackRox before updating the ClusterManager fields and this source list. Keep the previous tags for rollback.

After Argo CD sync, verify three available replicas per deployment, both webhook endpoints, and Joined and Available on the managed cluster. For subsequent rollbacks, restore the prior mirrored references. Avoid reverting to untagged Quay images.

## Registry access

OCM supplies its own pull secret, so the normal service account pull secrets are skipped. External Secrets refreshes the previously empty clusteradm source from the dedicated hub puller. The registration operator distributes that config. Do not add unrelated credentials to the generated config.

After recreating the puller, check `oc -n open-cluster-management-hub get sa ocm-mirror-puller -o jsonpath='{.imagePullSecrets[0].name}'` and update both secret name references in ocm-registry.yaml if needed. Check that the ocm-mirror ExternalSecret is Ready and that the hub operator has propagated the change before rolling pods.
