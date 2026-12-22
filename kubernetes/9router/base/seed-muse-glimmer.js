#!/usr/bin/env node
/*
 * Idempotent 9router config seed for the local Muse Glimmer 1.5 30B endpoint.
 * Runs as an initContainer before 9router starts, so SQLite has no concurrent
 * writer. Only touches the fixed IDs below; all other providers/settings are
 * left untouched.
 */
const fs = require("fs");
const Database = require("/app/node_modules/better-sqlite3");

const DB_PATH = process.env.DB_PATH || "/app/data/db/data.sqlite";
if (!fs.existsSync(DB_PATH)) {
  console.log(`[seed-muse-glimmer] database not found at ${DB_PATH}; skipping seed`);
  process.exit(0);
}

const nodeId = process.env.MUSE_NODE_ID || "openai-compatible-chat-muse-glimmer";
const connectionId = process.env.MUSE_CONNECTION_ID || "muse-glimmer-local";
// Note: "muse" collides with a built-in 9router provider alias, so use a
// dedicated custom-node prefix that cannot be resolved to a built-in provider.
const prefix = process.env.MUSE_PREFIX || "muse-glimmer";
const baseUrl = (
  process.env.MUSE_BASE_URL ||
  "http://muse-glimmer.llm-bench.svc.cluster.local:8080/v1"
).replace(/\/$/, "");
const modelId = process.env.MUSE_MODEL_ID || "muse-glimmer-1.5-30b";
const displayName = process.env.MUSE_DISPLAY_NAME || "Muse Glimmer 1.5 (local)";
const nodeName = process.env.MUSE_NODE_NAME || "Muse Glimmer (local)";
const alias = process.env.MUSE_ALIAS || "muse-glimmer";

const db = new Database(DB_PATH, { timeout: 15000 });
db.pragma("busy_timeout = 15000");
const now = new Date().toISOString();

const nodeData = {
  prefix,
  apiType: "chat",
  baseUrl,
};

const connectionData = {
  apiKey: "local-muse-glimmer",
  testStatus: "active",
  providerSpecificData: {
    prefix,
    apiType: "chat",
    baseUrl,
    nodeName,
    connectionProxyEnabled: false,
    connectionProxyUrl: "",
    connectionNoProxy: "",
  },
};

const customModelKey = `${nodeId}|${modelId}|llm`;
const customModelData = {
  providerAlias: nodeId,
  id: modelId,
  type: "llm",
  name: "Muse Glimmer 1.5 30B (local)",
};

// Alias targets the provider node ID so 9router resolves credentials directly.
// (Model strings with the node prefix still resolve via the provider node table.)
const aliasValue = JSON.stringify(`${nodeId}/${modelId}`);

const tx = db.transaction(() => {
  db.prepare(
    `INSERT INTO providerNodes(id, type, name, data, createdAt, updatedAt)
     VALUES(?, ?, ?, ?, ?, ?)
     ON CONFLICT(id) DO UPDATE SET
       type = excluded.type,
       name = excluded.name,
       data = excluded.data,
       updatedAt = excluded.updatedAt`,
  ).run(nodeId, "openai-compatible", nodeName, JSON.stringify(nodeData), now, now);

  db.prepare(
    `INSERT INTO providerConnections(id, provider, authType, name, email, priority, isActive, data, createdAt, updatedAt)
     VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
     ON CONFLICT(id) DO UPDATE SET
       provider = excluded.provider,
       authType = excluded.authType,
       name = excluded.name,
       priority = excluded.priority,
       isActive = excluded.isActive,
       data = excluded.data,
       updatedAt = excluded.updatedAt`,
  ).run(
    connectionId,
    nodeId,
    "apikey",
    displayName,
    null,
    1,
    1,
    JSON.stringify(connectionData),
    now,
    now,
  );

  db.prepare(
    `INSERT INTO kv(scope, key, value) VALUES('customModels', ?, ?)
     ON CONFLICT(scope, key) DO UPDATE SET value = excluded.value`,
  ).run(customModelKey, JSON.stringify(customModelData));

  db.prepare(
    `INSERT INTO kv(scope, key, value) VALUES('modelAliases', ?, ?)
     ON CONFLICT(scope, key) DO UPDATE SET value = excluded.value`,
  ).run(alias, aliasValue);
});

try {
  tx();
  console.log(
    `[seed-muse-glimmer] seeded node=${nodeId} connection=${connectionId} ` +
      `model=${prefix}/${modelId} alias=${alias} upstream=${baseUrl}`,
  );
} finally {
  db.close();
}
