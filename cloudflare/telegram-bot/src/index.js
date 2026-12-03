/** Telegram webhook hosted independently of any scheduler machine. */
import { fleetApi, fleetReply } from "./fleet.js";
import { allowedTrainer, receiveTrainerMessage } from "./trainers.js";

const NO_MACHINES = "No scheduler machines are connected yet.\n"
  + "The bot is online on Cloudflare; scheduler control will be available after machines are connected.";

const HELP = "Zepuppeteer bot\n\n"
  + "/ping — check that the bot is online.\n"
  + "/status — show the bot and connection status.\n"
  + "/machines — list connected scheduler machines.\n"
  + "/schedulers — list connected schedulers.\n"
  + "/help — show this guide.\n\n"
  + NO_MACHINES;

const SCHEDULER_COMMANDS = new Set([
  "schedulers", "active_schedules", "schedules", "profile_schedule", "task_schedule",
  "upcoming", "history", "run", "stop", "requests", "start_scheduler",
  "stop_scheduler", "restart_scheduler",
]);

function configured(env) {
  return typeof env.TELEGRAM_WEBHOOK_SECRET === "string"
    && /^[A-Za-z0-9_-]{32,256}$/.test(env.TELEGRAM_WEBHOOK_SECRET)
    && typeof env.TELEGRAM_CHAT_ID === "string"
    && /^-?\d+$/.test(env.TELEGRAM_CHAT_ID)
    && typeof env.TELEGRAM_BOT_USERNAME === "string"
    && /^[A-Za-z0-9_]+$/.test(env.TELEGRAM_BOT_USERNAME);
}

async function validSecret(expected, supplied) {
  if (!supplied || supplied.length > 256) return false;
  // Compare fixed-size digests without leaking a matching prefix.
  const encoder = new TextEncoder();
  const digests = await Promise.all([expected, supplied].map((value) =>
    crypto.subtle.digest("SHA-256", encoder.encode(value))));
  const left = new Uint8Array(digests[0]);
  const right = new Uint8Array(digests[1]);
  let difference = 0;
  for (let i = 0; i < left.length; i++) difference |= left[i] ^ right[i];
  return difference === 0;
}

export function commandReply(text, username) {
  if (typeof text !== "string") return null;
  const match = /^\/([a-z][a-z0-9_]*)(?:@([a-z0-9_]+))?(?:\s|$)/i.exec(text.trim());
  if (!match || (match[2] && match[2].toLowerCase() !== username.toLowerCase())) return null;
  const command = match[1].toLowerCase();
  if (["start", "help", "helpp"].includes(command)) return HELP;
  if (command === "ping") return "Pong! Zepuppeteer is online on Cloudflare.";
  if (command === "status") return "Bot: online\nHosting: Cloudflare Workers\n"
    + "Connected machines: 0\nConnected schedulers: 0";
  if (command === "machines" || SCHEDULER_COMMANDS.has(command)) return NO_MACHINES;
  return "Unknown command. Use /help to see available commands.";
}

const json = (body, status = 200) => Response.json(body, {
  status, headers: { "Cache-Control": "no-store" },
});

export default {
  async fetch(request, env) {
    const path = new URL(request.url).pathname;
    if (path.startsWith("/api/")) return fleetApi(request, env);
    if (request.method === "GET" && ["/", "/healthz"].includes(path)) {
      let ready = configured(env);
      if (env.FLEET_DB) {
        ready = ready && Boolean(env.TELEGRAM_BOT_TOKEN && env.FLEET_ADMIN_KEY);
        try { await env.FLEET_DB.prepare("SELECT id FROM machines LIMIT 1").first(); } catch { ready = false; }
      }
      return json({ ok: ready, service: "zepuppeteer-telegram", mode: env.FLEET_DB ? "fleet" : "standalone" }, ready ? 200 : 503);
    }
    if (path !== "/telegram") return new Response("Not found", { status: 404 });
    if (request.method !== "POST") return new Response("Method not allowed", {
      status: 405, headers: { Allow: "POST" },
    });
    if (!configured(env)) return new Response("Service unavailable", { status: 503 });
    if (!await validSecret(env.TELEGRAM_WEBHOOK_SECRET,
      request.headers.get("X-Telegram-Bot-Api-Secret-Token"))) {
      return new Response("Forbidden", { status: 403 });
    }

    let update;
    try {
      update = await request.json();
    } catch {
      return new Response("Invalid JSON", { status: 400 });
    }
    if (!Number.isSafeInteger(update?.update_id) || update.update_id < 0) {
      return new Response("Invalid update", { status: 400 });
    }
    const message = update.message;
    if (!Number.isSafeInteger(message?.chat?.id)
      || !Number.isSafeInteger(message?.from?.id)
      || !Number.isSafeInteger(message?.message_id)
      || message.message_id < 1) {
      return new Response("OK");
    }
    if (message.from.is_bot === true) {
      if (!env.FLEET_DB || !allowedTrainer(message, env)) return new Response("OK");
      try {
        await receiveTrainerMessage(message, update.update_id, env);
      } catch { return new Response("Service unavailable", { status: 503 }); }
      return new Response("OK");
    }
    if (message.from.is_bot !== false || String(message.chat.id) !== env.TELEGRAM_CHAT_ID) return new Response("OK");
    let reply;
    try {
      reply = env.FLEET_DB ? await fleetReply(message.text, env, message, update.update_id)
        : commandReply(message.text, env.TELEGRAM_BOT_USERNAME);
    } catch {
      return new Response("Service unavailable", { status: 503 });
    }
    if (reply === null) return new Response("OK");

    // Telegram executes immediate replies as the webhook response. Delayed
    // command results use the fleet outbox and the Worker's bot-token secret.
    const payload = {
      method: "sendMessage",
      chat_id: message.chat.id,
      text: (reply.length > 3500 ? reply.slice(0, 3490).replace(/[\uD800-\uDBFF]$/, "") + "\n…"
        : reply.replace(/[\uD800-\uDBFF]$/, "")),
      link_preview_options: { is_disabled: true },
    };
    if (Number.isSafeInteger(message.message_thread_id) && message.message_thread_id > 0) {
      payload.message_thread_id = message.message_thread_id;
    }
    return json(payload);
  },
};
