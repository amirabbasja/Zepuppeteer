/** Authenticated REST fleet control. Service names are never accepted as commands. */
import { notifyTrainerAlerts, trainerReport } from "./trainers.js";
const ID = /^[a-z0-9][a-z0-9_-]{0,63}$/;
const SERVICE = /^[A-Za-z0-9_-]+\.service$/;
const ACTIONS = new Set(["start", "stop", "restart", "status"]);
const validId = (value) => typeof value === "string" && ID.test(value);
const TTL = 300;
const ONLINE = 45;
const now = () => Math.floor(Date.now() / 1000);
const json = (body, status = 200) => Response.json(body, { status, headers: { "Cache-Control": "no-store" } });
const all = async (db, sql, ...values) => (await db.prepare(sql).bind(...values).all()).results;
const first = (db, sql, ...values) => db.prepare(sql).bind(...values).first();
const run = (db, sql, ...values) => db.prepare(sql).bind(...values).run();
const parse = (text, fallback = []) => { try { return JSON.parse(text); } catch { return fallback; } };
const bearer = (request) => /^Bearer ([A-Za-z0-9_-]{32,256})$/.exec(request.headers.get("Authorization") || "")?.[1];

export async function hashKey(key) {
  const bytes = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(key));
  return [...new Uint8Array(bytes)].map((b) => b.toString(16).padStart(2, "0")).join("");
}

async function equalKey(key, expectedHash) {
  if (!key || !expectedHash) return false;
  const actual = await hashKey(key);
  let mismatch = actual.length ^ expectedHash.length;
  for (let i = 0; i < actual.length; i++) mismatch |= actual.charCodeAt(i) ^ expectedHash.charCodeAt(i);
  return mismatch === 0;
}

class BadRequest extends Error {}
function requireThat(condition, message) { if (!condition) throw new BadRequest(message); }

async function bodyOf(request) {
  // Bound streamed bodies too; agents report summaries, never configuration files.
  const reader = request.body?.getReader();
  requireThat(reader, "JSON body required");
  let size = 0;
  const chunks = [];
  while (true) {
    const { done, value } = await reader.read();
    if (done) break;
    size += value.byteLength;
    if (size > 262144) { await reader.cancel(); throw new BadRequest("Body too large"); }
    chunks.push(value);
  }
  const bytes = new Uint8Array(size);
  let offset = 0;
  for (const chunk of chunks) { bytes.set(chunk, offset); offset += chunk.byteLength; }
  let body;
  try { body = JSON.parse(new TextDecoder().decode(bytes)); } catch { throw new BadRequest("Invalid JSON"); }
  requireThat(body && typeof body === "object" && !Array.isArray(body), "JSON object required");
  return body;
}

function schedulerDefinitions(value) {
  requireThat(Array.isArray(value) && value.length > 0 && value.length <= 16, "Register 1 to 16 schedulers");
  const ids = new Set();
  return value.map((entry) => {
    requireThat(validId(entry?.id) && SERVICE.test(entry?.service) && !ids.has(entry.id), "Invalid or duplicate scheduler");
    ids.add(entry.id);
    return { id: entry.id, service: entry.service, label: String(entry.label || entry.id).slice(0, 100) };
  });
}

function snapshot(value, definitions) {
  requireThat(Array.isArray(value) && value.length <= 16, "Invalid scheduler status");
  const registered = new Set(definitions.map((entry) => entry.id));
  const seen = new Set();
  return value.map((entry) => {
    requireThat(registered.has(entry?.id) && !seen.has(entry.id), "Unregistered or duplicate scheduler");
    seen.add(entry.id);
    const clean = { id: entry.id };
    for (const key of ["active", "substate", "enabled", "exit_status"]) clean[key] = String(entry[key] ?? "unknown").slice(0, 80);
    for (const key of ["schedules", "history"]) {
      clean[key] = (Array.isArray(entry[key]) ? entry[key] : []).slice(0, 20).map((row) => {
        const result = {};
        for (const field of ["profile", "task", "status", "next_run", "started_at", "finished_at"]) {
          if (row && typeof row[field] === "string") result[field] = row[field].slice(0, 150);
        }
        return result;
      });
    }
    clean.trainer_targets = (Array.isArray(entry.trainer_targets) ? entry.trainer_targets : []).slice(0, 200).map((target) => {
      const result = {};
      for (const field of ["profile", "scheme", "task", "state", "run_id", "started_at", "stop_at"]) {
        if (typeof target?.[field] === "string") result[field] = target[field].slice(0, 150);
      }
      requireThat(result.profile && result.scheme && result.task, "Invalid trainer task identity");
      return result;
    });
    return clean;
  });
}

async function expire(db, timestamp) {
  await run(db, "UPDATE commands SET status='expired', completed_at=? WHERE status='pending' AND expires_at<=?", timestamp, timestamp);
  // Lost agents cannot prove whether a claimed operation happened. Never assume success.
  await run(db, "UPDATE commands SET status='unknown' WHERE status='claimed' AND expires_at<=?", timestamp);
}

async function enqueue(db, env, body, id, chat, thread, timestamp) {
  requireThat(validId(body.machine_id) && validId(body.scheduler_id) && ACTIONS.has(body.action), "Invalid command target or action");
  const machine = await first(db, "SELECT * FROM machines WHERE id=? AND enabled=1", body.machine_id);
  requireThat(machine, "Machine is not registered or is revoked");
  requireThat(parse(machine.schedulers_json).some((s) => s.id === body.scheduler_id), "Scheduler is not registered on this machine");
  await run(db, "INSERT OR IGNORE INTO commands (id,machine_id,scheduler_id,action,created_at,expires_at,chat_id,thread_id) VALUES (?,?,?,?,?,?,?,?)",
    id, body.machine_id, body.scheduler_id, body.action, timestamp, timestamp + TTL, String(chat), thread || null);
  return first(db, "SELECT id,machine_id,scheduler_id,action,status FROM commands WHERE id=?", id);
}

async function notifyResults(db, env, machineId) {
  if (!env.TELEGRAM_BOT_TOKEN) return;
  const timestamp = now();
  const row = await first(db, `UPDATE commands SET notify_lease=? WHERE id=(
    SELECT id FROM commands WHERE machine_id=? AND notify_pending=1 AND notify_lease<=? ORDER BY completed_at LIMIT 1
  ) AND notify_pending=1 AND notify_lease<=? RETURNING *`, timestamp + 60, machineId, timestamp, timestamp);
  if (!row) return;
  try {
    const result = parse(row.result_json, {});
    const payload = { chat_id: row.chat_id,
      text: `${row.machine_id} / ${row.scheduler_id}\n${row.action}: ${row.status}\n${result.message || ""}\nRequest: ${row.id}`,
      link_preview_options: { is_disabled: true } };
    if (row.thread_id) payload.message_thread_id = row.thread_id;
    const response = await fetch(`https://api.telegram.org/bot${env.TELEGRAM_BOT_TOKEN}/sendMessage`, {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload),
      signal: AbortSignal.timeout(10000),
    });
    if (response.ok && (await response.json()).ok === true) {
      await run(db, "UPDATE commands SET notify_pending=0 WHERE id=? AND notify_lease=?", row.id, timestamp + 60);
    }
  } catch { /* Retry after the notification lease. Never log credential-bearing URLs. */ }
}

export async function fleetApi(request, env) {
  const db = env.FLEET_DB;
  if (!db) return json({ error: "Fleet storage is not configured" }, 503);
  const path = new URL(request.url).pathname;
  try {
    if (path.startsWith("/api/admin/")) {
      if (!env.FLEET_ADMIN_KEY || !await equalKey(bearer(request), await hashKey(env.FLEET_ADMIN_KEY))) return json({ error: "Forbidden" }, 403);
      if (path === "/api/admin/machines" && request.method === "GET") {
        const rows = await all(db, "SELECT id,label,enabled,registered_at,last_seen,schedulers_json,snapshot_json FROM machines ORDER BY id");
        return json({ machines: rows.map((m) => ({ id: m.id, label: m.label, enabled: Boolean(m.enabled),
          last_seen: m.last_seen, online: Boolean(m.enabled && m.last_seen > now() - ONLINE),
          schedulers: parse(m.schedulers_json), snapshot: parse(m.snapshot_json) })) });
      }
      if (path === "/api/admin/machines" && request.method === "POST") {
        const body = await bodyOf(request);
        requireThat(validId(body.machine_id) && /^[A-Za-z0-9_-]{32,256}$/.test(body.access_key), "Invalid machine identity or access key");
        const definitions = schedulerDefinitions(body.schedulers);
        await run(db, `INSERT INTO machines (id,label,key_hash,schedulers_json,registered_at) VALUES (?,?,?,?,?)
          ON CONFLICT(id) DO UPDATE SET label=excluded.label,key_hash=excluded.key_hash,enabled=1,schedulers_json=excluded.schedulers_json`,
        body.machine_id, String(body.label || body.machine_id).slice(0, 100), await hashKey(body.access_key), JSON.stringify(definitions), now());
        return json({ ok: true, machine_id: body.machine_id });
      }
      const revoke = /^\/api\/admin\/machines\/([a-z0-9_-]+)$/.exec(path);
      if (revoke && request.method === "DELETE") {
        await run(db, "UPDATE machines SET enabled=0 WHERE id=?", revoke[1]);
        await run(db, "UPDATE commands SET status='expired' WHERE machine_id=? AND status='pending'", revoke[1]);
        return json({ ok: true });
      }
      if (path === "/api/admin/commands" && request.method === "POST") {
        const row = await enqueue(db, env, await bodyOf(request), "admin-" + crypto.randomUUID(), env.TELEGRAM_CHAT_ID, null, now());
        return json({ command: row }, 201);
      }
      return json({ error: "Not found" }, 404);
    }
    if (path !== "/api/agent/poll" || request.method !== "POST") return json({ error: "Not found" }, 404);
    const machineId = request.headers.get("X-Machine-Id");
    if (!ID.test(machineId || "")) return json({ error: "Forbidden" }, 403);
    const machine = await first(db, "SELECT * FROM machines WHERE id=? AND enabled=1", machineId);
    if (!machine || !await equalKey(bearer(request), machine.key_hash)) return json({ error: "Forbidden" }, 403);
    const body = await bodyOf(request);
    const report = snapshot(body.schedulers, parse(machine.schedulers_json));
    requireThat(body.accept_commands === undefined || typeof body.accept_commands === "boolean", "Invalid command acceptance flag");
    requireThat(body.results === undefined || (Array.isArray(body.results) && body.results.length <= 20), "Invalid results");
    const timestamp = now();
    await run(db, "UPDATE machines SET last_seen=?,snapshot_json=? WHERE id=?", timestamp, JSON.stringify(report), machineId);
    const acknowledged = [];
    for (const result of body.results || []) {
      requireThat(typeof result?.id === "string" && typeof result.claim_token === "string" && typeof result.ok === "boolean", "Invalid command receipt");
      const row = await first(db, "SELECT * FROM commands WHERE id=? AND machine_id=? AND claim_token=?", result.id, machineId, result.claim_token);
      if (!row) continue;
      if (["claimed", "unknown"].includes(row.status)) {
        const clean = { ok: result.ok, message: String(result.message || "").slice(0, 1000) };
        await run(db, `UPDATE commands SET status=?,completed_at=?,result_json=?,notify_pending=1
          WHERE id=? AND machine_id=? AND claim_token=? AND status IN ('claimed','unknown')`,
        result.ok ? "succeeded" : "failed", timestamp, JSON.stringify(clean), result.id, machineId, result.claim_token);
      }
      acknowledged.push(result.id);
    }
    await expire(db, timestamp);
    let command = null;
    if (body.accept_commands !== false) {
      command = await first(db, "SELECT * FROM commands WHERE machine_id=? AND status='claimed' ORDER BY created_at LIMIT 1", machineId);
      if (!command) {
        command = await first(db, `UPDATE commands SET status='claimed',claim_token=?,claimed_at=? WHERE id=(
          SELECT id FROM commands WHERE machine_id=? AND status='pending' AND expires_at>? ORDER BY created_at,id LIMIT 1
        ) AND status='pending' AND NOT EXISTS (SELECT 1 FROM commands WHERE machine_id=? AND status='claimed') RETURNING *`,
        crypto.randomUUID(), timestamp, machineId, timestamp, machineId);
      }
    }
    await notifyResults(db, env, machineId);
    await notifyTrainerAlerts(db, env);
    return json({ ok: true, acknowledged, command: command ? {
      id: command.id, scheduler_id: command.scheduler_id, action: command.action,
      claim_token: command.claim_token, expires_at: command.expires_at,
    } : null });
  } catch (error) {
    if (error instanceof BadRequest) return json({ error: error.message }, 400);
    return json({ error: "Fleet service unavailable" }, 503);
  }
}

const HELP = "Zepuppeteer fleet bot\n\n/ping — check the bot.\n/machines — list machines.\n"
  + "/schedulers [MACHINE] — list schedulers.\n/status [MACHINE [SCHEDULER]] — last reported status.\n"
  + "/schedules MACHINE [SCHEDULER] — saved schedule summaries.\n/history MACHINE [SCHEDULER] — recent attempts.\n"
  + "/report PROFILE [SCHEME] [TASK] [days=7] — trainer heartbeats and errors.\n"
  + "/start_scheduler MACHINE SCHEDULER\n/stop_scheduler MACHINE SCHEDULER\n/restart_scheduler MACHINE SCHEDULER\n"
  + "/refresh MACHINE SCHEDULER — request current service status.\n/requests [MACHINE] — command results.\n\n"
  + "Agents poll over HTTPS. Commands expire after five minutes. Machine status is offline after 45 seconds without a heartbeat.";

export async function fleetReply(text, env, message, updateId) {
  if (typeof text !== "string") return null;
  const match = /^\/([a-z][a-z0-9_]*)(?:@([a-z0-9_]+))?(?:\s+(.*))?$/i.exec(text.trim());
  if (!match || (match[2] && match[2].toLowerCase() !== env.TELEGRAM_BOT_USERNAME.toLowerCase())) return null;
  const command = match[1].toLowerCase();
  const args = (match[3] || "").trim().split(/\s+/).filter(Boolean);
  if (["help", "helpp", "start"].includes(command)) return HELP;
  if (command === "ping") return "Pong! Zepuppeteer is online on Cloudflare.";
  const db = env.FLEET_DB;
  const timestamp = now();
  if (command === "report") return trainerReport(db, args);
  if (["start_scheduler", "stop_scheduler", "restart_scheduler", "refresh"].includes(command)) {
    if (args.length !== 2) return `Use /${command} MACHINE SCHEDULER.`;
    if (message.date && timestamp - message.date > TTL) return "This command is over five minutes old. Send it again.";
    try {
      const action = command === "refresh" ? "status" : command.split("_")[0];
      const row = await enqueue(db, env, { machine_id: args[0], scheduler_id: args[1], action },
        "tg-" + updateId, message.chat.id, message.message_thread_id, timestamp);
      return `Request ${row.id}: ${row.action} ${row.machine_id} / ${row.scheduler_id}\nStatus: ${row.status}.\n`
        + "The agent will report the result. Use /requests to check progress.";
    } catch (error) {
      if (error instanceof BadRequest) return error.message;
      throw error;
    }
  }
  if (command === "requests") {
    if (args.length > 1) return "Use /requests [MACHINE].";
    await expire(db, timestamp);
    const rows = await all(db, "SELECT id,machine_id,scheduler_id,action,status,result_json FROM commands WHERE (? IS NULL OR machine_id=?) ORDER BY created_at DESC LIMIT 10", args[0] || null, args[0] || null);
    return rows.length ? rows.map((r) => `${r.id}: ${r.machine_id} / ${r.scheduler_id} — ${r.action}: ${r.status}`
      + (r.result_json ? "\n" + parse(r.result_json, {}).message : "")).join("\n\n") : "No command requests yet.";
  }
  if (!["machines", "schedulers", "status", "schedules", "active_schedules", "upcoming", "history"].includes(command)) return "Unknown command. Use /help.";
  if (args.length > 2 || (["schedules", "active_schedules", "upcoming", "history"].includes(command) && !args.length)) return `Use /${command} MACHINE [SCHEDULER].`;
  const machines = await all(db, "SELECT id,label,enabled,last_seen,schedulers_json,snapshot_json FROM machines WHERE (? IS NULL OR id=?) ORDER BY id", args[0] || null, args[0] || null);
  if (!machines.length) return args[0] ? "No matching machine. Use /machines." : "No scheduler machines are connected yet.";
  const lines = [];
  for (const m of machines) {
    const seen = m.last_seen ? new Date(m.last_seen * 1000).toISOString() : "never";
    const state = !m.enabled ? "revoked" : m.last_seen > timestamp - ONLINE ? "online" : "offline";
    lines.push(`${m.id}: ${state}\nLast seen: ${seen}`);
    if (command === "machines") continue;
    for (const definition of parse(m.schedulers_json).filter((s) => !args[1] || s.id === args[1])) {
      const report = parse(m.snapshot_json).find((s) => s.id === definition.id);
      lines.push(`${m.id} / ${definition.id}: ${report?.active || "not reported"} (${report?.substate || "unknown"})\nService: ${definition.service}`
        + (report ? `\nEnabled: ${report.enabled}; exit status: ${report.exit_status}` : ""));
      if (["schedules", "active_schedules", "upcoming", "history"].includes(command)) {
        const rows = report?.[command === "history" ? "history" : "schedules"] || [];
        lines.push(rows.length ? rows.map((r) => `${r.profile || ""} / ${r.task || ""}: ${r.status || ""}\n`
          + (r.next_run ? "Next: " + r.next_run : `${r.started_at || ""} → ${r.finished_at || ""}`)).join("\n") : "No saved entries reported.");
      }
    }
  }
  return lines.join("\n\n").slice(0, 3500);
}
