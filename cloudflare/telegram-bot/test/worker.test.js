import assert from "node:assert/strict";
import test from "node:test";
import worker from "../src/index.js";

const env = {
  TELEGRAM_WEBHOOK_SECRET: "a".repeat(64),
  TELEGRAM_CHAT_ID: "123456",
  TELEGRAM_BOT_USERNAME: "zepuppeteer_test_bot",
};

function update(text, patch = {}) {
  return { update_id: 42, message: {
    message_id: 7, chat: { id: 123456 }, from: { id: 123456, is_bot: false },
    text, ...patch,
  } };
}

function request(body, secret = env.TELEGRAM_WEBHOOK_SECRET, path = "/telegram") {
  const headers = { "Content-Type": "application/json" };
  if (secret !== null) headers["X-Telegram-Bot-Api-Secret-Token"] = secret;
  return new Request(`https://bot.example${path}`, {
    method: "POST", headers, body: typeof body === "string" ? body : JSON.stringify(body),
  });
}

test("health is ready only after the required secrets are configured", async () => {
  for (const bindings of [env, {}, { ...env, TELEGRAM_WEBHOOK_SECRET: "" }]) {
    const response = await worker.fetch(new Request("https://bot.example/healthz"), bindings);
    assert.equal(response.status, bindings === env ? 200 : 503);
    const body = await response.text();
    assert.doesNotMatch(body, /123456|aaaaaaaa|test_bot/);
  }
});

test("missing or incorrect webhook authentication is rejected before reading JSON", async () => {
  for (const secret of [null, "wrong", "a".repeat(63) + "b", "a".repeat(257)]) {
    const response = await worker.fetch(request("not json", secret), env);
    assert.equal(response.status, 403);
    assert.equal(await response.text(), "Forbidden");
  }
});

test("only the authorized chat and human senders can receive replies", async () => {
  for (const patch of [
    { chat: { id: 999999 } },
    { chat: { id: "123456" } },
    { from: { id: 123456, is_bot: true } },
    { from: undefined },
    { message_id: undefined },
  ]) {
    const response = await worker.fetch(request(update("/status", patch)), env);
    assert.equal(response.status, 200);
    assert.equal(await response.text(), "OK");
  }
});

test("authorized commands return Telegram method responses without network calls", async () => {
  for (const [command, expected] of [
    ["/start", /Zepuppeteer bot/], ["/help", /\/ping/], ["/helpp", /\/ping/],
    ["/ping", /Pong!.*Cloudflare/], ["/status", /Connected machines: 0/],
    ["/machines", /No scheduler machines/], ["/schedulers", /No scheduler machines/],
    ["/run demo account", /No scheduler machines/], ["/stop", /No scheduler machines/],
    ["/profile_schedule account", /No scheduler machines/], ["/unknown", /Unknown command/],
  ]) {
    const response = await worker.fetch(request(update(command)), env);
    assert.equal(response.status, 200);
    const payload = await response.json();
    assert.equal(payload.method, "sendMessage");
    assert.equal(payload.chat_id, 123456);
    assert.match(payload.text, expected);
    assert.doesNotMatch(JSON.stringify(payload), new RegExp(env.TELEGRAM_WEBHOOK_SECRET));
  }
});

test("group commands addressed to another bot and ordinary messages are ignored", async () => {
  for (const text of ["/ping@another_bot", "hello", "/pingextra@another_bot", undefined]) {
    const response = await worker.fetch(request(update(text)), env);
    assert.equal(await response.text(), "OK");
  }
  const response = await worker.fetch(request(update("/PING@ZEPUPPETEER_TEST_BOT")), env);
  assert.match((await response.json()).text, /Pong/);
});

test("forum replies stay in the topic and negative group IDs are supported", async () => {
  const bindings = { ...env, TELEGRAM_CHAT_ID: "-100123456" };
  const response = await worker.fetch(request(update("/ping", {
    chat: { id: -100123456 }, message_thread_id: 19,
  })), bindings);
  const payload = await response.json();
  assert.equal(payload.chat_id, -100123456);
  assert.equal(payload.message_thread_id, 19);
});

test("unsupported updates are acknowledged; malformed updates are rejected", async () => {
  const edited = { update_id: 43, edited_message: update("/run").message };
  assert.equal(await (await worker.fetch(request(edited), env)).text(), "OK");
  for (const body of ["invalid", "null", {}, { update_id: -1 }, { update_id: "42" }]) {
    assert.equal((await worker.fetch(request(body), env)).status, 400);
  }
});

test("only the webhook path accepts POST and only POST is accepted there", async () => {
  assert.equal((await worker.fetch(request(update("/ping"), undefined, "/other"), env)).status, 404);
  const response = await worker.fetch(new Request("https://bot.example/telegram"), env);
  assert.equal(response.status, 405);
  assert.equal(response.headers.get("Allow"), "POST");
});
