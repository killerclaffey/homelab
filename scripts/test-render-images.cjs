// Run with Helm, Kustomize and js-yaml on PATH / NODE_PATH.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const { compare } = require("./render-images.cjs");
const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "render-test-"));
const digest = "example/db:17@sha256:" + "a".repeat(64);
function fixture(version, tag) {
  const root = fs.mkdtempSync(path.join(tmp, "rev-"));
  function write(file, body) {
    const target = path.join(root, "kubernetes", file);
    fs.mkdirSync(path.dirname(target), { recursive: true });
    fs.writeFileSync(target, body);
  }
  write("argocd/applications/kustomization.yaml", "resources: [app.yaml]");
  write(
    "argocd/applications/app.yaml",
    `apiVersion: argoproj.io/v1alpha1
kind: Application
metadata: {name: example}
spec:
  destination: {namespace: test}
  sources:
    - path: kubernetes/chart
      helm:
        values: |
          version: "${version}"
    - path: kubernetes/app/overlay
`,
  );
  write("chart/Chart.yaml", "apiVersion: v2\nname: example\nversion: 1.0.0\n");
  write(
    "chart/templates/job.yaml",
    `apiVersion: batch/v1
kind: Job
metadata: {name: migrate}
spec:
  template:
    spec:
      containers: [{name: migrate, image: "example/job:{{ .Values.version }}"}]
`,
  );
  write(
    "app/overlay/kustomization.yaml",
    `resources: [../base]
images:
  - name: example/api
    newTag: "${tag}"
`,
  );
  write("app/base/kustomization.yaml", "resources: [resources.yaml]");
  write(
    "app/base/resources.yaml",
    `apiVersion: batch/v1
kind: CronJob
metadata: {name: cron}
spec:
  jobTemplate:
    spec:
      template:
        spec:
          containers: [{name: api, image: example/api:1}]
          initContainers:
            - {name: init, image: "example/init:${tag}"}
            - {name: duplicate, image: "example/init:${tag}"}
---
apiVersion: postgresql.cnpg.io/v1
kind: Cluster
metadata: {name: db}
spec:
  imageName: "${tag === "1" ? "example/db:16" : digest}"
`,
  );
  return root;
}
try {
  const base = fixture("1", "1"),
    head = fixture("2", "1"),
    overlay = fixture("1", "2");
  const changed = ["kubernetes/app/overlay/kustomization.yaml"];
  assert.deepEqual(compare(base, head, []), {
    refs: ["example/job:2"],
    errors: [],
  });
  assert.deepEqual(compare(base, base, changed), { refs: [], errors: [] });
  assert.deepEqual(compare(base, overlay, changed), {
    refs: ["example/api:2", digest, "example/init:2"],
    errors: [],
  });
  fs.unlinkSync(path.join(head, "kubernetes/app/base/resources.yaml"));
  const result = compare(base, head, changed);
  assert.deepEqual(result.refs, ["example/job:2"]);
  assert.match(result.errors[0], /head\/example\/kubernetes\/app/);
} finally {
  fs.rmSync(tmp, { recursive: true, force: true });
}
