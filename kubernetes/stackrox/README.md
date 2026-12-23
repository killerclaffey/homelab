# StackRox runtime policy operations

Central manages the two built-in pod access policies and their companion policy through its policy API. ArgoCD deploys Central but does not reconcile these three policy records. Keep the following settings together when restoring or upgrading Central.

## GitLab Runner in ly-ci-jobs

1. Enable the High severity runtime policy `Ly CI jobs: unexpected pod exec or attach` on `homelab-cluster`, namespace `ly-ci-jobs`. Use one section matching either Kubernetes Resource `PODS_EXEC` or `PODS_ATTACH` and a negated Kubernetes User Name equal to `system:serviceaccount:ly-ci-manager:ly-runner`. Use alerting only.
2. Verify that a non-runner exec into a disposable job produces an alert under the companion policy.
3. In both `Kubernetes Actions: Exec into Pod` and `Kubernetes Actions: Attach to Pod`, exclude only deployments in that same cluster and namespace whose names match the following expression.

   ```text
   ^runner-kbcfu5gvh-project-[0-9]+-concurrent-[0-9]+-[a-z0-9]+$
   ```

4. Verify a normal pipeline has no routine exec or attach alerts. Check a non-runner exec again. Other policies must continue to evaluate job pods.

If the runner identifier changes, review new events before updating the expression. To roll back, remove both job exclusions first. Confirm built-in alerting works before disabling the companion policy.

## AMD GPU token finding

The chart at 0.22.0 leaves token automount unset in the device plugin pod template. The GitOps-managed default ServiceAccount disables automount in the amd-gpu namespace. The labeller uses a separate account. Verify the admitted pods after upgrades with the following command. Expect an empty mount list for each device plugin.

```sh
oc -n amd-gpu get pods -l name=amd-gpu-dp-ds -o json |
  jq '.items[] | [.metadata.name, [.spec.containers[].volumeMounts[]? | select(.mountPath | contains("serviceaccount"))]]'
```
