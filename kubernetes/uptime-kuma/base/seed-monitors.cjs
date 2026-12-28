const mysql = require("mysql2/promise");
const { setTimeout: delay } = require("node:timers/promises");
const groups = [
  "Core Infrastructure",
  "Developer Services",
  "Observability & Storage",
  "Home Services",
  "External Services",
];
// Name, URL, group, weight, optional ignore TLS flag and accepted codes.
const monitors = [
  ["ArgoCD", "https://argocd.apps.okd.claffey.cloud", 1, 2],
  ["Mealie", "https://mealie.apps.okd.claffey.cloud", 4, 1],
  ["Immich", "https://images.apps.okd.claffey.cloud", 4, 2],
  ["Stirling PDF", "https://stirling-pdf.apps.okd.claffey.cloud", 4, 4],
  ["Paperless-ngx", "https://paperless.apps.okd.claffey.cloud", 4, 6],
  ["Nextcloud", "https://nextcloud.apps.okd.claffey.cloud", null, null],
  [
    "Ghostfolio",
    "https://ghostfolio.apps.okd.claffey.cloud/api/v1/health",
    4,
    7,
  ],
  ["Mailu Admin", "https://admin.apps.okd.claffey.cloud/admin/", 4, 8],
  ["Webmail", "https://webmail.apps.okd.claffey.cloud/webmail/", 4, 9],
  ["Weather", "https://weather.apps.okd.claffey.cloud", 4, 5],
  ["GitLab", "https://gitlab.apps.okd.claffey.cloud", 2, 1],
  ["Uptime Kuma", "http://localhost:3001", 1, 3],
  ["Homepage", "https://homepage.apps.okd.claffey.cloud", 1, 4, 1],
  ["Bikely Production", "https://bikely.pro", 5, 1, 1],
  ["Bikely Dev", "https://devbikely.claffey.cloud", 4, 3, 1],
  ["Grafana", "https://grafana.apps.okd.claffey.cloud", 3, 1],
  ["Prometheus", "https://prometheus.apps.okd.claffey.cloud", 3, 2, 1],
  ["Alertmanager", "https://alertmanager.apps.okd.claffey.cloud", 3, 3, 1],
  ["MinIO", "https://minio.claffey.cloud:9000/minio/health/live", 3, 5],
  ["MinIO Console", "https://minio.claffey.cloud:30213", 3, 6],
  ["TrueNAS", "https://nas.claffey.cloud/ui/", 3, 7],
  [
    "WAN: Fiber (PPPoE)",
    "http://wan-failover.monitoring.svc.cluster.local:9096/health/fiber",
    1,
    5,
  ],
  [
    "WAN: Cable (Backup)",
    "http://wan-failover.monitoring.svc.cluster.local:9096/health/cable",
    1,
    6,
  ],
  [
    "WAN: Primary Active",
    "http://wan-failover.monitoring.svc.cluster.local:9096/health/primary-active",
    1,
    7,
  ],
  ["GitLab Registry", "https://registry.apps.okd.claffey.cloud", 2, 2, 1],
  [
    "OpenShift Console",
    "https://console-openshift-console.apps.okd.claffey.cloud",
    1,
    1,
    1,
  ],
  ["Vault", "https://vault.apps.okd.claffey.cloud/v1/sys/health", 3, 4, 1],
];
// Name, hostname, port, group, weight.
const tcpMonitors = [
  ["TrueNAS NFS", "10.0.20.2", 2049, 3, 8],
  ["TrueNAS iSCSI", "10.0.20.2", 3260, 3, 9],
  ["TrueNAS NVMe-oF", "10.0.20.2", 4420, 3, 10],
];

async function seed(db) {
  const [admins] = await db.query("SELECT id FROM user WHERE id = 1");
  if (!admins.length) return false;
  await db.beginTransaction();
  try {
    const [pages] = await db.query(
      "SELECT id FROM status_page WHERE slug = 'default'",
    );
    if (!pages.length) {
      await db.query(
        "INSERT INTO status_page (id, slug, title, description, icon, theme, published) VALUES (1, 'default', 'HomeLab Status', 'Real-time monitoring of HomeLab services and infrastructure.', '', 'dark', 1)",
      );
    } else if (pages[0].id !== 1) throw Error("Unexpected default page ID");

    for (const [index, name] of groups.entries()) {
      const id = index + 1;
      const [existing] = await db.execute(
        "SELECT status_page_id FROM `group` WHERE id=?",
        [id],
      );
      if (!existing.length) {
        await db.execute(
          "INSERT INTO `group` (id,name,public,active,weight,status_page_id) VALUES (?,?,1,1,?,1)",
          [id, name, id],
        );
      } else if (existing[0].status_page_id !== 1)
        throw Error("Unexpected group owner");
    }

    for (const [
      name,
      url,
      group,
      weight,
      ignoreTLS = 0,
      codes = ["200-299"],
    ] of monitors) {
      const [rows] = await db.execute(
        "SELECT id FROM monitor WHERE name=? AND user_id=1",
        [name],
      );
      const config = [url, ignoreTLS, JSON.stringify(codes)];
      let id = rows[0]?.id;
      if (id) {
        await db.execute(
          "UPDATE monitor SET url=?,ignore_tls=?,accepted_statuscodes_json=?,`interval`=60 WHERE id=?",
          [...config, id],
        );
      } else {
        const [insert] = await db.execute(
          "INSERT INTO monitor (url,ignore_tls,accepted_statuscodes_json,name,active,`interval`,type,user_id) VALUES (?,?,?,?,1,60,'http',1)",
          [...config, name],
        );
        id = insert.insertId;
      }
      if (group) {
        // Leave unrelated and manually added groups intact.
        await db.execute(
          "DELETE FROM monitor_group WHERE monitor_id=? AND group_id BETWEEN 1 AND 5",
          [id],
        );
        await db.execute(
          "INSERT INTO monitor_group (monitor_id,group_id,weight) VALUES (?,?,?)",
          [id, group, weight],
        );
      }
    }
    for (const [name, hostname, port, group, weight] of tcpMonitors) {
      const [rows] = await db.execute(
        "SELECT id FROM monitor WHERE name=? AND user_id=1",
        [name],
      );
      let id = rows[0]?.id;
      if (id) {
        await db.execute(
          "UPDATE monitor SET type='port',hostname=?,port=?,url=NULL,`interval`=60 WHERE id=?",
          [hostname, port, id],
        );
      } else {
        const [insert] = await db.execute(
          "INSERT INTO monitor (hostname,port,name,active,`interval`,type,user_id) VALUES (?,?,?,1,60,'port',1)",
          [hostname, port, name],
        );
        id = insert.insertId;
      }
      if (group) {
        await db.execute(
          "DELETE FROM monitor_group WHERE monitor_id=? AND group_id BETWEEN 1 AND 5",
          [id],
        );
        await db.execute(
          "INSERT INTO monitor_group (monitor_id,group_id,weight) VALUES (?,?,?)",
          [id, group, weight],
        );
      }
    }
    await db.commit();
    console.log("Seeded", monitors.length + tcpMonitors.length, "monitors");
    return true;
  } catch (error) {
    await db.rollback();
    throw error;
  }
}

async function main() {
  const env = process.env;
  for (;;) {
    let db;
    try {
      db = await mysql.createConnection({
        host: env.UPTIME_KUMA_DB_HOSTNAME,
        port: Number(env.UPTIME_KUMA_DB_PORT),
        user: env.UPTIME_KUMA_DB_USERNAME,
        password: env.UPTIME_KUMA_DB_PASSWORD,
        database: env.UPTIME_KUMA_DB_NAME,
      });
      if (await seed(db)) return;
    } catch (error) {
      // Never log raw SQL or connection details.
      console.error("Monitor seeding failed", error.code || error.name);
      if (
        ![
          "ECONNREFUSED",
          "ETIMEDOUT",
          "EAI_AGAIN",
          "ENOTFOUND",
          "ER_NO_SUCH_TABLE",
          "PROTOCOL_CONNECTION_LOST",
          "ER_LOCK_DEADLOCK",
        ].includes(error.code)
      ) {
        process.exitCode = 1;
        return;
      }
    } finally {
      if (db) await db.end();
    }
    if (process.argv.includes("--once")) {
      process.exitCode = 1;
      return;
    }
    await delay(5000);
  }
}
main();
