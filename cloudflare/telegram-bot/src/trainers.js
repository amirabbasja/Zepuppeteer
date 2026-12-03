/** Telegram trainer telemetry. Trainer messages never enter command handling. */
const all = async (db, sql, ...values) => (await db.prepare(sql).bind(...values).all()).results;
const run = (db, sql, ...values) => db.prepare(sql).bind(...values).run();
const now = () => Math.floor(Date.now() / 1000);
const parse = (value) => { try { return JSON.parse(value); } catch { return []; } };
const list = (value) => String(value || "").split(/[,\s]+/).filter(Boolean);

export function allowedTrainer(message, env) {
  if (message?.from?.is_bot !== true) return false;
  if (String(message.from.id) === String(env.TELEGRAM_BOT_TOKEN || "").split(":")[0]
      || String(message.from.username || "").toLowerCase() === String(env.TELEGRAM_BOT_USERNAME || "").toLowerCase()) return false;
  return list(env.TRAINER_BOT_IDS).includes(String(message.from.id))
    || list(env.TRAINER_BOT_USERNAMES).map((name) => name.replace(/^@/, "").toLowerCase())
      .includes(String(message.from.username || "").toLowerCase());
}

export function decodeAccount(encoded) {
  if (typeof encoded !== "string" || encoded.length > 640
      || !/^[A-Za-z0-9+/_-]+={0,2}$/.test(encoded) || encoded.length % 4 === 1) return null;
  try {
    const normalized = encoded.replace(/-/g, "+").replace(/_/g, "/");
    const binary = atob(normalized);
    if (btoa(binary).replace(/=+$/, "") !== normalized.replace(/=+$/, "")) return null;
    const decoded = new TextDecoder("utf-8", { fatal: true })
      .decode(Uint8Array.from(binary, (char) => char.charCodeAt(0)));
    const parts = decoded.split("::");
    if (parts.length !== 3 || !parts[0] || !parts[1]
        || parts.some((part) => part.length > 150 || /[\x00-\x1f\x7f|]/.test(part) || part.trim() !== part)) return null;
    return { profile: parts[0], scheme: parts[1], task: parts[2] || null };
  } catch { return null; }
}

export function parseTrainerMessage(text) {
  if (typeof text !== "string" || text.length > 4096) return null;
  const header = /^(Heartbeat|VPN ERROR|ERROR)\s*\|\s*(?:account|accnount)\s*:\s*([^|\r\n]*?)\s*\|\s*([\s\S]*)$/i.exec(text.trim());
  if (!header) return null;
  const kind = header[1].toLowerCase().replace(/ /g, "_");
  const content = kind === "heartbeat"
    ? /^Uptime:\s*([^|\r\n]+?)\s*\|\s*([\s\S]+)$/i.exec(header[3])
    : /^Msg:\s*([\s\S]+)$/i.exec(header[3]);
  if (!content) return null;
  return { kind, account: decodeAccount(header[2].trim()),
    uptime: kind === "heartbeat" ? content[1].trim().slice(0, 150) : null,
    detail: (kind === "heartbeat" ? content[2] : content[1]).trim().slice(0, 2000) };
}

async function targetFor(db, account, timestamp) {
  const machines = await all(db, "SELECT id,snapshot_json FROM machines WHERE enabled=1");
  const targets = [];
  for (const machine of machines) {
    for (const scheduler of parse(machine.snapshot_json)) {
      for (const target of scheduler.trainer_targets || []) {
        if (target.profile === account.profile && target.scheme === account.scheme
            && (!account.task || target.task === account.task)) {
          targets.push({ ...target, machine: machine.id, scheduler: scheduler.id });
        }
      }
    }
  }
  const within = (target) => (!target.started_at || Date.parse(target.started_at) / 1000 <= timestamp)
    && (!target.stop_at || Date.parse(target.stop_at) / 1000 >= timestamp);
  const active = targets.filter((target) => target.state === "running" && within(target));
  if (active.length === 1) return active[0];
  const keys = new Set(targets.map((target) => JSON.stringify([target.machine, target.scheduler, target.task])));
  if (keys.size !== 1) return null;
  // The account identifies one logical task. Only attach a run when its
  // reported execution window uniquely contains the Telegram message time.
  return { ...targets[0], run_id: null };
}

export async function notifyTrainerAlerts(db, env) {
  if (!env.TELEGRAM_BOT_TOKEN) return;
  const timestamp = now();
  const row = await db.prepare(`UPDATE trainer_alerts SET lease_until=? WHERE update_id=(
    SELECT update_id FROM trainer_alerts WHERE delivered_at IS NULL AND lease_until<=?
    ORDER BY created_at,update_id LIMIT 1
  ) AND delivered_at IS NULL AND lease_until<=? RETURNING *`)
    .bind(timestamp + 60, timestamp, timestamp).first();
  if (!row) return;
  try {
    const response = await fetch(`https://api.telegram.org/bot${env.TELEGRAM_BOT_TOKEN}/sendMessage`, {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ chat_id: env.TELEGRAM_CHAT_ID, text: row.message,
        link_preview_options: { is_disabled: true } }), signal: AbortSignal.timeout(10000),
    });
    if (response.ok && (await response.json()).ok === true) {
      await run(db, "UPDATE trainer_alerts SET delivered_at=? WHERE update_id=? AND lease_until=?",
        now(), row.update_id, timestamp + 60);
    }
  } catch { /* Keep the alert for the next agent poll or trainer message. */ }
}

export async function receiveTrainerMessage(message, updateId, env) {
  const event = parseTrainerMessage(message.text);
  if (!event) return false;
  const saved = await env.FLEET_DB.prepare(`SELECT update_id FROM trainer_events WHERE update_id=?
    UNION ALL SELECT update_id FROM trainer_alerts WHERE update_id=? LIMIT 1`).bind(updateId, updateId).first();
  if (saved) { await notifyTrainerAlerts(env.FLEET_DB, env); return true; }
  const timestamp = now();
  const sentAt = Number.isSafeInteger(message.date) ? message.date : timestamp;
  const target = event.account ? await targetFor(env.FLEET_DB, event.account, sentAt) : null;
  let alert = null;
  const statements = [];
  if (!event.account) {
    alert = "Received a trainer message with an invalid account name (Base64 decoding or account format failed)."
      + `\nSender: ${message.from.id}\nTelegram message: ${message.message_id}`;
  } else if (!target) {
    alert = "Received a trainer message whose account could not be matched to one task. No task statistics were changed."
      + `\nAccount: ${event.account.profile}::${event.account.scheme}::${event.account.task || ""}`;
  } else {
    statements.push(env.FLEET_DB.prepare(`INSERT OR IGNORE INTO trainer_events
      (update_id,sender_id,message_id,machine_id,scheduler_id,profile,scheme,task,run_id,kind,uptime,detail,sent_at,received_at)
      VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)`).bind(updateId, String(message.from.id), message.message_id,
    target.machine, target.scheduler, event.account.profile, event.account.scheme, target.task,
    target.run_id || null, event.kind, event.uptime, event.detail, sentAt, timestamp));
    if (event.kind !== "heartbeat") {
      alert = `${event.kind === "vpn_error" ? "VPN ERROR" : "ERROR"} reported by trainer`
        + `\nProfile: ${event.account.profile}\nScheme: ${event.account.scheme}\nTask: ${target.task}`
        + `\nScheduler: ${target.machine} / ${target.scheduler}\nMsg: ${event.detail}`;
    }
  }
  if (alert) statements.push(env.FLEET_DB.prepare(
    "INSERT OR IGNORE INTO trainer_alerts (update_id,message,created_at) VALUES (?,?,?)").bind(updateId, alert, timestamp));
  await env.FLEET_DB.batch(statements);
  await notifyTrainerAlerts(env.FLEET_DB, env);
  return true;
}

export async function trainerReport(db, args) {
  const usage = "Use /report PROFILE [SCHEME] [TASK] [days=7] [machine=ID] [scheduler=ID].";
  const names = [], filters = {};
  for (const arg of args) {
    if (arg.includes("=")) {
      const [key, value, extra] = arg.split("=");
      if (!["days", "machine", "scheduler"].includes(key) || !value || extra !== undefined || key in filters) return usage;
      filters[key] = value;
    } else names.push(arg);
  }
  if (!names.length || names.length > 3) return usage;
  const days = filters.days === undefined ? 7 : Number(filters.days);
  if (!Number.isInteger(days) || days < 1 || days > 365) return usage + " Days must be 1–365.";
  const values = [names[0], now() - days * 86400];
  let where = "profile=? AND sent_at>=?";
  for (const [field, value] of [["scheme", names[1]], ["task", names[2]],
    ["machine_id", filters.machine], ["scheduler_id", filters.scheduler]]) {
    if (value) { where += ` AND ${field}=?`; values.push(value); }
  }
  const groups = await all(db, `SELECT machine_id,scheduler_id,profile,scheme,task,
    SUM(kind='heartbeat') AS heartbeats,SUM(kind='error') AS errors,SUM(kind='vpn_error') AS vpn_errors,
    COUNT(DISTINCT run_id) AS runs,MAX(sent_at) AS last_seen
    FROM trainer_events WHERE ${where} GROUP BY machine_id,scheduler_id,profile,scheme,task
    ORDER BY last_seen DESC LIMIT 10`, ...values);
  if (!groups.length) return `No trainer messages recorded for ${names.join(" / ")} in the last ${days} day(s).`;
  const lines = [`Trainer report: ${names[0]} — last ${days} day(s)`];
  for (const group of groups) {
    const identity = [group.machine_id, group.scheduler_id, group.profile, group.scheme, group.task];
    const latest = (await all(db, `SELECT kind,detail,uptime,sent_at FROM trainer_events
      WHERE machine_id=? AND scheduler_id=? AND profile=? AND scheme=? AND task=? AND sent_at>=?
      ORDER BY sent_at DESC,update_id DESC LIMIT 1`, ...identity, values[1]))[0];
    const heartbeat = (await all(db, `SELECT uptime,sent_at FROM trainer_events
      WHERE machine_id=? AND scheduler_id=? AND profile=? AND scheme=? AND task=? AND kind='heartbeat' AND sent_at>=?
      ORDER BY sent_at DESC,update_id DESC LIMIT 1`, ...identity, values[1]))[0];
    lines.push(`\n${group.scheme} / ${group.task} (${group.machine_id} / ${group.scheduler_id})`,
      `Latest: ${latest.kind === "heartbeat" ? latest.detail : latest.kind.toUpperCase().replace(/_/g, " ")}`,
      `Heartbeats: ${group.heartbeats}; errors: ${group.errors}; VPN errors: ${group.vpn_errors}; identified runs: ${group.runs}`,
      `Last message: ${new Date(latest.sent_at * 1000).toISOString()}`);
    if (heartbeat) lines.push(`Last heartbeat: ${new Date(heartbeat.sent_at * 1000).toISOString()}; uptime: ${heartbeat.uptime}`);
    if (latest.kind !== "heartbeat") lines.push(`Msg: ${latest.detail}`);
  }
  return lines.join("\n");
}
