import assert from "node:assert/strict";
import test from "node:test";
import { DatabaseSync } from "node:sqlite";
import { readFileSync } from "node:fs";
import worker from "../src/index.js";
import { decodeAccount, parseTrainerMessage, notifyTrainerAlerts } from "../src/trainers.js";

const encoded = (profile = "acc5", scheme = "daily_colab", task = "") => Buffer.from(`${profile}::${scheme}::${task}`).toString("base64");
const target = { profile: "acc5", scheme: "daily_colab", task: "notebook", state: "running", run_id: "run-one" };

function fixture(t, targets = [target]) {
  const sqlite = new DatabaseSync(":memory:");
  for (const file of ["0001_fleet.sql", "0002_trainer_heartbeats.sql"]) {
    sqlite.exec(readFileSync(new URL("../migrations/" + file, import.meta.url), "utf8"));
  }
  t.after(() => sqlite.close());
  const db = { prepare(sql) {
    let values = [];
    return { bind(...args) { values = args; return this; },
      async first() { return sqlite.prepare(sql).get(...values) ?? null; },
      async all() { return { results: sqlite.prepare(sql).all(...values) }; },
      execute() { return sqlite.prepare(sql).run(...values); },
      async run() { return this.execute(); } };
  }, async batch(statements) {
    sqlite.exec("BEGIN");
    try { const result = statements.map((statement) => statement.execute()); sqlite.exec("COMMIT"); return result; }
    catch (error) { sqlite.exec("ROLLBACK"); throw error; }
  } };
  const env = { FLEET_DB: db, TELEGRAM_BOT_TOKEN: "999:test-token", TELEGRAM_CHAT_ID: "123456",
    TELEGRAM_BOT_USERNAME: "zepuppeteerbot", TELEGRAM_WEBHOOK_SECRET: "w".repeat(64),
    TRAINER_BOT_USERNAMES: "pinacclePinappleTestBot" };
  sqlite.prepare("INSERT INTO machines (id,label,key_hash,schedulers_json,snapshot_json,registered_at) VALUES (?,?,?,?,?,?)")
    .run("this-vps", "VPS", "hash", "[]", JSON.stringify([{ id: "pearl_worker", trainer_targets: targets }]), 1);
  const sent = [];
  t.mock.method(globalThis, "fetch", async (url, options) => {
    sent.push(JSON.parse(options.body)); return Response.json({ ok: true });
  });
  return { env, sqlite, sent };
}

function telegram(text, id = 10, patch = {}) {
  return new Request("https://worker.example/telegram", { method: "POST",
    headers: { "Content-Type": "application/json", "X-Telegram-Bot-Api-Secret-Token": "w".repeat(64) },
    body: JSON.stringify({ update_id: id, message: { message_id: id, chat: { id: 42 },
      from: { id: 42, is_bot: true, username: "pinacclePinappleTestBot" },
      date: Math.floor(Date.now() / 1000), text, ...patch } }) });
}

test("account decoding requires canonical Base64, UTF-8, and profile::scheme::", () => {
  assert.deepEqual(decodeAccount(encoded()), { profile: "acc5", scheme: "daily_colab", task: null });
  assert.deepEqual(decodeAccount(encoded("حساب", "daily", "task").replace(/=+$/, "")),
    { profile: "حساب", scheme: "daily", task: "task" });
  for (const value of ["", "!!!", "a", "YQ===", "YR==", Buffer.from([255, 254]).toString("base64"),
    Buffer.from("acc5::daily").toString("base64"), encoded("", "daily"), encoded("acc\n5"), encoded("acc5", "daily", "a::b")]) {
    assert.equal(decodeAccount(value), null, value);
  }
});

test("the three exact formats preserve uptime, status, errors, and pipe characters", () => {
  assert.deepEqual(parseTrainerMessage(`Heartbeat | accnount: ${encoded()} | Uptime: 1d 02:03:04 | Status: epoch 4 | loss 0.2`),
    { kind: "heartbeat", account: { profile: "acc5", scheme: "daily_colab", task: null },
      uptime: "1d 02:03:04", detail: "Status: epoch 4 | loss 0.2" });
  assert.equal(parseTrainerMessage(`ERROR | account: ${encoded()} | Msg: failed`).kind, "error");
  assert.equal(parseTrainerMessage(`VPN ERROR | account: ${encoded()} | Msg: disconnected`).kind, "vpn_error");
  assert.equal(parseTrainerMessage("ordinary text"), null);
});

test("heartbeats are durable and duplicate updates do not inflate statistics or generate replies", async (t) => {
  const { env, sqlite, sent } = fixture(t);
  for (let i = 0; i < 2; i++) {
    const response = await worker.fetch(telegram(`Heartbeat | account: ${encoded()} | Uptime: 00:10:00 | Status: training`), env);
    assert.equal(response.status, 200);
    assert.equal(await response.text(), "OK");
  }
  const rows = sqlite.prepare("SELECT * FROM trainer_events").all();
  assert.equal(rows.length, 1);
  assert.equal(rows[0].task, "notebook");
  assert.equal(rows[0].scheme, "daily_colab");
  assert.equal(rows[0].run_id, "run-one");
  assert.equal(sent.length, 0);
});

test("task and VPN errors notify only the main user and are counted separately", async (t) => {
  const { env, sqlite, sent } = fixture(t);
  for (const [id, label] of [[10, "ERROR"], [11, "VPN ERROR"]]) {
    const message = `${label} | account: ${encoded()} | Msg: connection problem`;
    await worker.fetch(telegram(message, id), env);
    await worker.fetch(telegram(message, id), env);
  }
  assert.equal(sqlite.prepare("SELECT COUNT(*) AS n FROM trainer_events").get().n, 2);
  assert.equal(sent.length, 2);
  assert.ok(sent.every((message) => message.chat_id === "123456"));
  assert.match(sent[0].text, /ERROR reported by trainer.*\nProfile: acc5/);
  assert.match(sent[1].text, /VPN ERROR reported by trainer/);
});

test("invalid and unmapped accounts alert without changing any task statistics", async (t) => {
  const { env, sqlite, sent } = fixture(t);
  await worker.fetch(telegram("Heartbeat | account: !!! | Uptime: 1h | Status", 20), env);
  await worker.fetch(telegram("Heartbeat | account: !!! | Uptime: 1h | Status", 20), env);
  await worker.fetch(telegram(`ERROR | account: ${encoded("unknown")} | Msg: failed`, 21), env);
  assert.equal(sqlite.prepare("SELECT COUNT(*) AS n FROM trainer_events").get().n, 0);
  assert.equal(sent.length, 2);
  assert.match(sent[0].text, /invalid account name/);
  assert.match(sent[1].text, /could not be matched to one task/);
});

test("ambiguous task identities are refused; a uniquely running task can be identified", async (t) => {
  const { env, sqlite, sent } = fixture(t, [{ ...target, state: "pending" }, { ...target, task: "other", state: "pending" }]);
  await worker.fetch(telegram(`Heartbeat | account: ${encoded()} | Uptime: 1h | Status`, 30), env);
  assert.equal(sqlite.prepare("SELECT COUNT(*) AS n FROM trainer_events").get().n, 0);
  assert.equal(sent.length, 1);
  sqlite.prepare("UPDATE machines SET snapshot_json=?").run(JSON.stringify([{ id: "pearl_worker", trainer_targets: [target,
    { ...target, task: "other", state: "pending" }] }]));
  await worker.fetch(telegram(`Heartbeat | account: ${encoded()} | Uptime: 1h | Status`, 31), env);
  assert.equal(sqlite.prepare("SELECT task FROM trainer_events").get().task, "notebook");
});

test("trust is limited to allowed trainer identities, and bot messages cannot control schedulers", async (t) => {
  const { env, sqlite, sent } = fixture(t);
  const text = `ERROR | account: ${encoded()} | Msg: failed`;
  for (const from of [{ id: 77, is_bot: true, username: "untrusted_bot" },
    { id: 999, is_bot: true, username: "zepuppeteerbot" }, { id: 42, is_bot: false }]) {
    assert.equal(await (await worker.fetch(telegram(text, 40, { from }), env)).text(), "OK");
  }
  assert.equal(await (await worker.fetch(telegram("/restart_scheduler this-vps pearl_worker", 41), env)).text(), "OK");
  assert.equal(sqlite.prepare("SELECT COUNT(*) AS n FROM trainer_events").get().n, 0);
  assert.equal(sqlite.prepare("SELECT COUNT(*) AS n FROM commands").get().n, 0);
  assert.equal(sent.length, 0);
  env.TRAINER_BOT_USERNAMES = "";
  env.TRAINER_BOT_IDS = "42";
  await worker.fetch(telegram(text, 42), env);
  assert.equal(sent.length, 1);
});

test("failed notifications retry from their durable outbox without duplicating events", async (t) => {
  const { env, sqlite, sent } = fixture(t);
  t.mock.method(globalThis, "fetch", async () => Response.json({ ok: false }, { status: 503 }));
  await worker.fetch(telegram(`VPN ERROR | account: ${encoded()} | Msg: tunnel failed`, 50), env);
  assert.equal(sqlite.prepare("SELECT delivered_at FROM trainer_alerts").get().delivered_at, null);
  sqlite.exec("UPDATE trainer_alerts SET lease_until=0");
  t.mock.method(globalThis, "fetch", async (url, options) => {
    sent.push(JSON.parse(options.body)); return Response.json({ ok: true });
  });
  await notifyTrainerAlerts(env.FLEET_DB, env);
  assert.equal(sqlite.prepare("SELECT COUNT(*) AS n FROM trainer_events").get().n, 1);
  assert.ok(sqlite.prepare("SELECT delivered_at FROM trainer_alerts").get().delivered_at);
  assert.equal(sent.length, 1);
});

test("reports filter profile, scheme, task, time, and machine and use event time for latest state", async (t) => {
  const { env, sqlite } = fixture(t);
  const timestamp = Math.floor(Date.now() / 1000);
  await worker.fetch(telegram(`ERROR | account: ${encoded()} | Msg: old failure`, 60, { date: timestamp - 20 }), env);
  await worker.fetch(telegram(`Heartbeat | account: ${encoded()} | Uptime: 2h | Status: recovered`, 61), env);
  await worker.fetch(telegram(`VPN ERROR | account: ${encoded()} | Msg: delayed old failure`, 62, { date: timestamp - 10 }), env);
  async function report(text) {
    return worker.fetch(telegram(text, 100, { chat: { id: 123456 }, from: { id: 123456, is_bot: false } }), env);
  }
  const result = await (await report("/report acc5 daily_colab notebook days=1 machine=this-vps")).json();
  assert.match(result.text, /Latest: Status: recovered/);
  assert.match(result.text, /Heartbeats: 1; errors: 1; VPN errors: 1/);
  assert.match(result.text, /uptime: 2h/);
  for (const command of ["/report different", "/report acc5 other", "/report acc5 daily_colab other", "/report acc5 machine=other"]) {
    assert.match((await (await report(command)).json()).text, /No trainer messages recorded/);
  }
  for (const command of ["/report", "/report acc5 days=0", "/report acc5 extra=bad"]) {
    assert.match((await (await report(command)).json()).text, /Use \/report/);
  }
  assert.equal(sqlite.prepare("SELECT COUNT(*) AS n FROM trainer_events").get().n, 3);
});

test("delayed telemetry never attaches to a newer run outside the message's execution window", async (t) => {
  const timestamp = Math.floor(Date.now() / 1000);
  const { env, sqlite } = fixture(t, [{ ...target, started_at: new Date(timestamp * 1000).toISOString() }]);
  await worker.fetch(telegram(`Heartbeat | account: ${encoded()} | Uptime: 1h | Status`, 70, { date: timestamp - 60 }), env);
  assert.equal(sqlite.prepare("SELECT run_id FROM trainer_events").get().run_id, null);
});
