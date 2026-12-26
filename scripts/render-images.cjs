// Compare workloads by application, resource and container, then deduplicate scans.
const fs = require("node:fs");
const path = require("node:path");
const { execFileSync } = require("node:child_process");
const yaml = require("js-yaml");

function run(command, args, cwd, input) {
  return execFileSync(command, args, {
    cwd,
    input,
    encoding: "utf8",
    timeout: 90000,
    maxBuffer: 64 * 1024 ** 2,
    // Rendered manifests and chart diagnostics can contain sensitive values.
    stdio: ["pipe", "pipe", "pipe"],
  });
}

function images(doc, result, namespace) {
  if (!doc) return;
  if (doc.kind === "List") {
    for (const item of doc.items) images(item, result, namespace);
    return;
  }
  const key = [
    doc.kind,
    doc.metadata?.namespace || namespace,
    doc.metadata?.name,
  ].join("/");
  const spec = doc.spec || {};
  if (doc.apiVersion?.startsWith("postgresql.cnpg.io/")) {
    if (spec.imageName) result.set(key, spec.imageName);
    for (const entry of spec.images || [])
      result.set(key + "/" + entry.major, entry.image);
  }
  const pod =
    doc.kind === "Pod"
      ? spec
      : spec.jobTemplate?.spec?.template?.spec || spec.template?.spec;
  for (const field of ["containers", "initContainers"]) {
    for (const container of pod?.[field] || []) {
      result.set([key, field, container.name].join("/"), container.image);
    }
  }
}

function helm(root, app, source) {
  const h = source.helm || {};
  const repo = source.repoURL;
  const args = ["template", h.releaseName || app.name];
  if (source.chart) {
    if (/^https?:/.test(repo)) args.push(source.chart, "--repo", repo);
    else
      args.push("oci://" + repo.replace(/^oci:\/\//, "") + "/" + source.chart);
    args.push("--version", String(source.targetRevision));
  } else args.push(source.path);
  args.push("--namespace", app.namespace);
  for (const file of h.valueFiles || []) {
    const [alias, ...parts] = file.split("/");
    const local = alias.startsWith("$")
      ? parts.join("/")
      : path.join(source.path || "", file);
    if (
      alias.startsWith("$") &&
      !app.sources.some((s) => "$" + s.ref === alias)
    )
      throw Error("unknown values ref");
    if (h.ignoreMissingValueFiles && !fs.existsSync(path.join(root, local)))
      continue;
    args.push("-f", local);
  }
  const values = h.valuesObject ? JSON.stringify(h.valuesObject) : h.values;
  if (values) args.push("-f", "-");
  for (const p of h.parameters || [])
    args.push(p.forceString ? "--set-string" : "--set", p.name + "=" + p.value);
  return run("helm", args, root, values);
}

function applications(root) {
  const docs = yaml.loadAll(
    run("kustomize", ["build", "kubernetes/argocd/applications"], root),
  );
  return new Map(
    docs
      .filter((d) => d?.kind === "Application")
      .map((d) => {
        const name = d.metadata.name;
        return [
          name,
          {
            name,
            namespace: d.spec.destination.namespace || "default",
            sources: d.spec.sources || [d.spec.source],
          },
        ];
      }),
  );
}

function compare(base, head, changes) {
  const errors = [],
    refs = new Set();
  function attempt(label, fn, fallback) {
    try {
      return fn();
    } catch (e) {
      const reason = e.code || (e.status ? "exit " + e.status : e.name);
      errors.push(label + " (" + reason + ")");
      return fallback;
    }
  }
  const before = attempt(
    "base applications",
    () => applications(base),
    new Map(),
  );
  const after = attempt(
    "head applications",
    () => applications(head),
    new Map(),
  );
  for (const [name, app] of after) {
    const prior = before.get(name);
    // Bases and components live beside overlays under kubernetes/<app>.
    const affected =
      JSON.stringify(prior) !== JSON.stringify(app) ||
      app.sources.some((s) =>
        changes.some(
          (f) =>
            (s.path &&
              f.startsWith(s.path.split("/").slice(0, 2).join("/") + "/")) ||
            s.helm?.valueFiles?.some((v) => v.replace(/^\$[^/]+\//, "") === f),
        ),
      );
    if (!affected) continue;
    function render(root, revision, item) {
      const result = new Map();
      for (const s of item?.sources || []) {
        if (s.ref && !s.path && !s.chart) continue;
        attempt([revision, name, s.chart || s.path].join("/"), () => {
          const raw =
            s.chart || s.helm
              ? helm(root, item, s)
              : run("kustomize", ["build", s.path], root);
          yaml.loadAll(raw, (doc) => images(doc, result, item.namespace));
        });
      }
      return result;
    }
    const old = render(base, "base", prior);
    for (const [key, image] of render(head, "head", app)) {
      if (!image || typeof image !== "string")
        errors.push(name + "/" + key + " missing image");
      else if (image !== old.get(key)) refs.add(image);
    }
  }
  return { refs: [...refs].sort(), errors };
}

module.exports = { compare };
if (require.main === module) {
  const [base, revision] = process.argv.slice(2);
  const changes = run(
    "git",
    ["diff", "--no-renames", "--name-only", revision, "HEAD"],
    ".",
  )
    .trim()
    .split("\n");
  const { refs, errors } = compare(base, ".", changes);
  fs.writeFileSync("image-refs.txt", refs.map((x) => x + "\n").join(""));
  fs.writeFileSync("render-errors.json", JSON.stringify(errors, null, 2));
  for (const error of errors) console.error("Unscanned render:", error);
  console.log(refs.length, "changed images,", errors.length, "render failures");
}
