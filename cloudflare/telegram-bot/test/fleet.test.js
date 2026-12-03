import assert from "node:assert/strict";
import test from "node:test";
import { DatabaseSync } from "node:sqlite";
import { readFileSync } from "node:fs";
import worker from "../src/index.js";
import { fleetApi } from "../src/fleet.js";

function fixture(t) {
  const sqlite = new DatabaseSync(":memory:");
  sqlite.exec(readFileSync(new URL("../migrations/0001_fleet.sql", import.meta.url), "utf8"));
  sqlite.exec(readFileSync(new URL("../migrations/0002_trainer_heartbeats.sql", import.meta.url), "utf8"));
  t.after(() => sqlite.close());
  const db = { prepare(sql) {
    let values = [];
    return { bind(...args) { values = args; return this; },
      async first() { return sqlite.prepare(sql).get(...values) ?? null; },
      async all() { return { results: sqlite.prepare(sql).all(...values) }; },
      async run() { return sqlite.prepare(sql).run(...values); } };
  } };
  const env = { FLEET_DB: db, FLEET_ADMIN_KEY: "a".repeat(64), TELEGRAM_WEBHOOK_SECRET: "w".repeat(64),
    TELEGRAM_CHAT_ID: "123456", TELEGRAM_BOT_USERNAME: "test_bot" };
  return { db, sqlite, env };
}

function api(path, body, key = "a".repeat(64), machine, method = "POST") {
  const headers = { "Content-Type": "application/json" };
  if (key) headers.Authorization = "Bearer " + key;
  if (machine) headers["X-Machine-Id"] = machine;
  return new Request("https://worker.example" + path, {
    method, headers, body: body === undefined ? undefined : JSON.stringify(body),
  });
}

async function register(env, id = "alpha", key = "k".repeat(64)) {
  const response = await fleetApi(api("/api/admin/machines", { machine_id: id, access_key: key,
    schedulers: [{ id: "daily", service: "daily.service" }] }), env);
  assert.equal(response.status, 200);
}

const report = { schedulers: [{ id: "daily", active: "active", substate: "running", enabled: "enabled", exit_status: "0" }], results: [] };
const poll = (env, body = report, id = "alpha", key = "k".repeat(64)) => fleetApi(api("/api/agent/poll", body, key, id), env);

async function queue(env, action = "restart", id = "alpha") {
  const response = await fleetApi(api("/api/admin/commands", { machine_id: id, scheduler_id: "daily", action }), env);
  assert.equal(response.status, 201);
  return (await response.json()).command;
}

function telegram(text, update = 10, chat = 123456, date) {
  return new Request("https://worker.example/telegram", { method: "POST",
    headers: { "Content-Type": "application/json", "X-Telegram-Bot-Api-Secret-Token": "w".repeat(64) },
    body: JSON.stringify({ update_id: update, message: { message_id: 1, from: { id: 123456, is_bot: false },
      chat: { id: chat }, text, date } }) });
}

test("admin and machine authentication are separate; keys are hashed and never returned", async (t) => {
  const { env, sqlite } = fixture(t);
  assert.equal((await fleetApi(api("/api/admin/machines", {}, null), env)).status, 403);
  await register(env);
  const row = sqlite.prepare("SELECT * FROM machines").get();
  assert.notEqual(row.key_hash, "k".repeat(64));
  assert.equal(row.key_hash.length, 64);
  assert.equal((await poll(env, report, "alpha", "x".repeat(64))).status, 403);
  assert.equal((await poll(env, report, "other")).status, 403);
  const listing = await fleetApi(api("/api/admin/machines", undefined, undefined, undefined, "GET"), env);
  assert.doesNotMatch(await listing.text(), /key_hash|kkkkkk/);
});

test("snapshots whitelist public summaries and reject unregistered schedulers", async (t) => {
  const { env, sqlite } = fixture(t);
  await register(env);
  const response = await poll(env, { schedulers: [{ ...report.schedulers[0], secret: "DO-NOT-UPLOAD",
    trainer_targets: [{ profile: "account", scheme: "daily", task: "notebook", state: "running",
      run_id: "run-one", params: "DO-NOT-UPLOAD" }],
    history: [{ profile: "account", task: "notebook", status: "success", credentials: "DO-NOT-UPLOAD" }] }] });
  assert.equal(response.status, 200);
  const snapshot = sqlite.prepare("SELECT snapshot_json,last_seen FROM machines").get();
  assert.doesNotMatch(snapshot.snapshot_json, /DO-NOT-UPLOAD|credentials|secret/);
  assert.ok(snapshot.last_seen > 0);
  assert.equal(JSON.parse(snapshot.snapshot_json)[0].trainer_targets[0].scheme, "daily");
  assert.equal((await poll(env, { schedulers: [{ id: "unregistered" }] })).status, 400);
});

test("Telegram delivery retries queue one command and never accept other chats", async (t) => {
  const { env, sqlite } = fixture(t);
  await register(env);
  for (let attempt = 0; attempt < 2; attempt++) {
    const response = await worker.fetch(telegram("/restart_scheduler alpha daily", 77), env);
    assert.equal(response.status, 200);
    assert.match((await response.json()).text, /tg-77/);
  }
  assert.equal(sqlite.prepare("SELECT COUNT(*) AS n FROM commands").get().n, 1);
  await worker.fetch(telegram("/start_scheduler alpha daily", 78, 999), env);
  assert.equal(sqlite.prepare("SELECT COUNT(*) AS n FROM commands").get().n, 1);
  const stale = await worker.fetch(telegram("/stop_scheduler alpha daily", 79, 123456, 1), env);
  assert.match((await stale.json()).text, /over five minutes/);
  assert.equal(sqlite.prepare("SELECT COUNT(*) AS n FROM commands").get().n, 1);
});

test("one command is in flight per machine and a lost poll returns the same receipt", async (t) => {
  const { env, sqlite } = fixture(t);
  await register(env);
  await queue(env);
  await queue(env, "stop");
  const [a, b] = await Promise.all([poll(env), poll(env)]);
  const commands = [(await a.json()).command, (await b.json()).command].filter(Boolean);
  assert.ok(commands.length > 0);
  assert.equal(new Set(commands.map((c) => c.id)).size, 1);
  assert.equal(sqlite.prepare("SELECT COUNT(*) AS n FROM commands WHERE status='claimed'").get().n, 1);
  const replay = (await (await poll(env)).json()).command;
  assert.equal(replay.id, commands[0].id);
  assert.equal(replay.claim_token, commands[0].claim_token);
});

test("receipts belong to one machine and duplicate completion cannot overwrite the result", async (t) => {
  const { env, sqlite } = fixture(t);
  await register(env);
  await register(env, "beta", "b".repeat(64));
  await queue(env);
  const command = (await (await poll(env)).json()).command;
  const receipt = { id: command.id, claim_token: command.claim_token, ok: true, message: "Started" };
  const body = { ...report, results: [receipt], accept_commands: false };
  const wrong = await poll(env, body, "beta", "b".repeat(64));
  assert.deepEqual((await wrong.json()).acknowledged, []);
  assert.equal(sqlite.prepare("SELECT status FROM commands").get().status, "claimed");
  assert.deepEqual((await (await poll(env, body)).json()).acknowledged, [command.id]);
  await poll(env, { ...body, results: [{ ...receipt, ok: false, message: "Changed" }] });
  const saved = sqlite.prepare("SELECT status,result_json FROM commands").get();
  assert.equal(saved.status, "succeeded");
  assert.match(saved.result_json, /Started/);
  assert.doesNotMatch(saved.result_json, /Changed/);
});

test("expired work is never claimed and revoked machine keys stop working", async (t) => {
  const { env, sqlite } = fixture(t);
  await register(env);
  await queue(env);
  sqlite.exec("UPDATE commands SET expires_at=1");
  assert.equal((await (await poll(env)).json()).command, null);
  assert.equal(sqlite.prepare("SELECT status FROM commands").get().status, "expired");
  await fleetApi(api("/api/admin/machines/alpha", undefined, undefined, undefined, "DELETE"), env);
  assert.equal((await poll(env)).status, 403);
  await register(env, "alpha", "z".repeat(64));
  assert.equal((await poll(env)).status, 403);
  assert.equal((await poll(env, report, "alpha", "z".repeat(64))).status, 200);
});

test("completion notifications are retried without executing a command again", async (t) => {
  const { env, sqlite } = fixture(t);
  env.TELEGRAM_BOT_TOKEN = "test-token";
  const sent = [];
  t.mock.method(globalThis, "fetch", async (url, options) => {
    sent.push(JSON.parse(options.body));
    return Response.json({ ok: sent.length > 1 }, { status: sent.length > 1 ? 200 : 503 });
  });
  await register(env);
  await queue(env, "status");
  const command = (await (await poll(env)).json()).command;
  const body = { ...report, accept_commands: false,
    results: [{ id: command.id, claim_token: command.claim_token, ok: true, message: "Service active" }] };
  await poll(env, body);
  assert.equal(sqlite.prepare("SELECT notify_pending FROM commands").get().notify_pending, 1);
  sqlite.exec("UPDATE commands SET notify_lease=0");
  await poll(env, body);
  assert.equal(sqlite.prepare("SELECT notify_pending FROM commands").get().notify_pending, 0);
  assert.equal(sent.length, 2);
  assert.match(sent[1].text, /Service active/);
});

test("long command history replies stay within Telegram's text limit", async (t) => {
  const { env, sqlite } = fixture(t);
  await register(env);
  for (let i = 0; i < 10; i++) await queue(env, "status");
  sqlite.prepare("UPDATE commands SET result_json=?").run(JSON.stringify({ message: "Status 😀 ".repeat(130) }));
  const response = await worker.fetch(telegram("/requests alpha", 101), env);
  const reply = (await response.json()).text;
  assert.ok(reply.length <= 3500);
  assert.doesNotMatch(reply, /[\uD800-\uDBFF]$/);
});
