"""Prepare, activate, and verify the standalone Cloudflare Telegram webhook.

Reads the existing repository .env without printing or passing tokens in argv.
Deployment is handled by the pinned Wrangler project in cloudflare/telegram-bot.
"""

import argparse
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen


ROOT = Path(__file__).resolve().parents[1]
PROJECT = ROOT / "cloudflare" / "telegram-bot"
SECRETS_FILE = PROJECT / ".secrets.json"
sys.path.insert(0, str(ROOT))

from zepuppeteer.telegram.notifications import _telegram_credentials
from zepuppeteer.telegram.cloudflare import record_cloudflare_bot
from zepuppeteer.state import default_state_db


def api(token, method, payload=None):
    request = Request(
        f"https://api.telegram.org/bot{token}/{method}",
        data=json.dumps(payload or {}).encode(),
        headers={"Content-Type": "application/json", "User-Agent": "Zepuppeteer-Cloudflare-Setup/0.1"},
        method="POST",
    )
    try:
        with urlopen(request, timeout=25) as response:
            result = json.load(response)
    except HTTPError as error:
        raise RuntimeError(f"Telegram {method} failed (HTTP {error.code}).") from None
    except (URLError, TimeoutError, OSError):
        raise RuntimeError(f"Telegram {method} could not be reached.") from None
    if result.get("ok") is not True:
        raise RuntimeError(f"Telegram did not accept {method}.")
    return result["result"]


def credentials():
    token, chat = _telegram_credentials()
    if not token or not chat or not chat.lstrip("-").isdigit():
        raise RuntimeError("Telegram setup required: create or select your bot through @BotFather in Telegram, "
                           "then set telegram_bot_token and numeric telegram_chat_id in the repository .env. "
                           "Rerun ./zep install --cloudflare-bot afterward. Plain ./zep install only sets up the local database.")
    return token, chat


def prepare(token, chat):
    bot = api(token, "getMe")
    previous = json.loads(SECRETS_FILE.read_text()) if SECRETS_FILE.exists() else {}
    values = {
        "TELEGRAM_WEBHOOK_SECRET": previous.get("TELEGRAM_WEBHOOK_SECRET") or secrets.token_hex(32),
        "TELEGRAM_CHAT_ID": chat,
        "TELEGRAM_BOT_USERNAME": bot["username"],
        "TELEGRAM_BOT_TOKEN": token,
        "FLEET_ADMIN_KEY": previous.get("FLEET_ADMIN_KEY") or secrets.token_hex(32),
        "TRAINER_BOT_IDS": previous.get("TRAINER_BOT_IDS", ""),
        "TRAINER_BOT_USERNAMES": previous.get("TRAINER_BOT_USERNAMES", ""),
    }
    descriptor = os.open(SECRETS_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w") as stream:
        os.fchmod(stream.fileno(), 0o600)
        json.dump(values, stream, indent=2)
        stream.write("\n")
    print("Worker secrets prepared in cloudflare/telegram-bot/.secrets.json (permissions 0600).")
    print(f"Bot: @{bot['username']}. Secret values are hidden; the bot token enables delayed command-result replies.")


def base_url(value):
    parsed = urlsplit(value)
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password
            or parsed.query or parsed.fragment or parsed.path not in ("", "/") or parsed.port not in (None, 443)):
        raise ValueError("Provide the Worker's HTTPS root URL without a path, query, or credentials.")
    return value.rstrip("/")


def worker_request(url, *, payload=None, secret=None, admin_key=None, method=None):
    headers = {"User-Agent": "Zepuppeteer-Cloudflare-Setup/0.1"}
    if secret is not None:
        headers["X-Telegram-Bot-Api-Secret-Token"] = secret
    if admin_key is not None:
        headers["Authorization"] = "Bearer " + admin_key
    if payload is not None:
        headers["Content-Type"] = "application/json"
    request = Request(url, headers=headers, method=method,
                      data=json.dumps(payload).encode() if payload is not None else None)
    try:
        with urlopen(request, timeout=25) as response:
            return response.status, response.read().decode()
    except HTTPError as error:
        return error.code, error.read().decode()
    except (URLError, TimeoutError, OSError):
        raise RuntimeError("The Cloudflare Worker could not be reached.") from None


def verify(url, chat):
    values = json.loads(SECRETS_FILE.read_text())
    status, body = worker_request(url + "/healthz")
    if status != 200 or json.loads(body).get("ok") is not True:
        raise RuntimeError("Worker health check failed.")
    update = {"update_id": 0, "message": {
        "message_id": 1, "chat": {"id": int(chat)},
        "from": {"id": abs(int(chat)), "is_bot": False}, "text": "/ping",
    }}
    status, _ = worker_request(url + "/telegram", payload=update)
    if status != 403:
        raise RuntimeError("Worker did not reject an unauthenticated webhook.")
    status, body = worker_request(url + "/telegram", payload=update,
                                  secret=values["TELEGRAM_WEBHOOK_SECRET"])
    if status != 200:
        raise RuntimeError("Authenticated Worker webhook check failed.")
    reply = json.loads(body)
    if reply.get("method") != "sendMessage" or reply.get("chat_id") != int(chat) or "Pong!" not in reply.get("text", ""):
        raise RuntimeError("Worker did not return the expected Telegram reply.")
    update["message"]["chat"]["id"] = int(chat) + 1
    status, body = worker_request(url + "/telegram", payload=update,
                                  secret=values["TELEGRAM_WEBHOOK_SECRET"])
    if status != 200 or body != "OK":
        raise RuntimeError("Worker did not ignore another Telegram chat.")
    print("Worker verified: healthy, authorized /ping replies, missing secrets rejected, other chats ignored.")


def info(token):
    bot = api(token, "getMe")
    webhook = api(token, "getWebhookInfo")
    print(json.dumps({"bot": "@" + bot["username"], "webhook_url": webhook.get("url", ""),
                      "pending_updates": webhook.get("pending_update_count", 0),
                      "last_error_date": webhook.get("last_error_date"),
                      "last_error_message": webhook.get("last_error_message")}, indent=2))


def chat_ids(token):
    if api(token, "getWebhookInfo").get("url"):
        raise RuntimeError("A webhook is already active. Use the existing configured chat ID; "
                           "chat-id does not remove webhooks or interrupt the deployed bot.")
    updates = api(token, "getUpdates", {"timeout": 0, "allowed_updates": ["message"]})
    chats = {}
    for update in updates:
        chat = update.get("message", {}).get("chat", {})
        if isinstance(chat.get("id"), int):
            chats[chat["id"]] = {"chat_id": chat["id"], "type": chat.get("type", "unknown")}
    if not chats:
        raise RuntimeError("No pending messages. Open your bot in Telegram, send /start, then run chat-id again.")
    print(json.dumps(list(chats.values()), indent=2))


def activate(token, chat, url):
    verify(url, chat)
    values = json.loads(SECRETS_FILE.read_text())
    api(token, "setWebhook", {"url": url + "/telegram",
                             "secret_token": values["TELEGRAM_WEBHOOK_SECRET"],
                             "allowed_updates": ["message"], "drop_pending_updates": False})
    webhook = api(token, "getWebhookInfo")
    if webhook.get("url") != url + "/telegram":
        raise RuntimeError("Telegram webhook URL verification failed.")
    commands = [
        {"command": "start", "description": "Open the bot and show available commands"},
        {"command": "help", "description": "Show available commands"},
        {"command": "ping", "description": "Check that the bot is online"},
        {"command": "status", "description": "Show the bot and connection status"},
        {"command": "machines", "description": "List connected scheduler machines"},
        {"command": "schedulers", "description": "List connected schedulers"},
        {"command": "start_scheduler", "description": "Start: MACHINE SCHEDULER"},
        {"command": "stop_scheduler", "description": "Stop: MACHINE SCHEDULER"},
        {"command": "restart_scheduler", "description": "Restart: MACHINE SCHEDULER"},
        {"command": "refresh", "description": "Refresh service status: MACHINE SCHEDULER"},
        {"command": "requests", "description": "Show recent command results"},
        {"command": "schedules", "description": "Saved schedules: MACHINE [SCHEDULER]"},
        {"command": "history", "description": "Recent attempts: MACHINE [SCHEDULER]"},
        {"command": "report", "description": "Trainer report: PROFILE [SCHEME] [TASK]"},
    ]
    api(token, "setMyCommands", {"commands": commands})
    result = api(token, "sendMessage", {
        "chat_id": chat,
        "text": "Zepuppeteer is now running on Cloudflare.\n\nTry /ping, /machines, /status or /help.",
        "link_preview_options": {"is_disabled": True},
    })
    print(f"Telegram webhook activated: {url}/telegram")
    print(f"Command menu registered; startup message accepted (message ID {result['message_id']}).")
    record_cloudflare_bot(token, url)


def healthy(url):
    try:
        status, body = worker_request(url + "/healthz")
        result = json.loads(body)
        return status == 200 and result.get("ok") is True and result.get("service") == "zepuppeteer-telegram"
    except (RuntimeError, ValueError, AttributeError):
        return False


def run_tool(arguments):
    environment = dict(os.environ, WRANGLER_SEND_METRICS="false")
    result = subprocess.run(arguments, cwd=PROJECT, env=environment, text=True,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    print(result.stdout, end="", flush=True)
    if result.returncode:
        raise RuntimeError("Cloudflare setup command failed. Check Node.js/npm and authenticate with "
                           "npx wrangler@4.170.0 login --device --browser=false, then rerun ./zep install --cloudflare-bot.")
    return result.stdout


def deploy_fleet(token, chat):
    if not (PROJECT / "node_modules/.bin/wrangler").is_file():
        run_tool(["npm", "ci", "--no-audit", "--no-fund"])
    databases = json.loads(run_tool(["npm", "exec", "--", "wrangler", "d1", "list", "--json"]))
    database = next((item for item in databases if item["name"] == "zepuppeteer-fleet"), None)
    if database is None:
        run_tool(["npm", "exec", "--", "wrangler", "d1", "create", "zepuppeteer-fleet",
                  "--binding", "FLEET_DB", "--update-config"])
    else:
        path = PROJECT / "wrangler.jsonc"
        config = json.loads(path.read_text())
        bindings = [entry for entry in config.get("d1_databases", []) if entry["binding"] != "FLEET_DB"]
        bindings.append({"binding": "FLEET_DB", "database_name": "zepuppeteer-fleet", "database_id": database["uuid"]})
        config["d1_databases"] = bindings
        path.write_text(json.dumps(config, indent=2) + "\n")
    run_tool(["npm", "exec", "--", "wrangler", "d1", "migrations", "apply", "FLEET_DB", "--remote"])
    prepare(token, chat)
    output = run_tool(["npm", "run", "deploy", "--", "--secrets-file", ".secrets.json"])
    urls = re.findall(r"https://zepuppeteer-telegram\.[a-z0-9-]+\.workers\.dev\b", output)
    if not urls:
        raise RuntimeError("No Worker URL was returned by deployment.")
    url = urls[-1]
    activate(token, chat, url)


def admin_request(url, path, *, payload=None, method=None):
    values = json.loads(SECRETS_FILE.read_text())
    key = values.get("FLEET_ADMIN_KEY")
    if not key:
        raise RuntimeError("Run deploy-fleet on the deployment machine before registering agents.")
    status, body = worker_request(url + path, payload=payload, admin_key=key, method=method)
    if status not in (200, 201):
        raise RuntimeError(f"Fleet administration request failed (HTTP {status}).")
    return json.loads(body)


def register_machine(args):
    from zepuppeteer.telegram.agent import IDENTIFIER, SERVICE
    if not IDENTIFIER.fullmatch(args.machine) or not IDENTIFIER.fullmatch(args.scheduler) or not SERVICE.fullmatch(args.service):
        raise ValueError("Use simple machine/scheduler IDs and a configured .service name.")
    # A registration prepared on the deployment machine may name paths on a different VPS.
    schedule = args.schedule.expanduser().resolve()
    destination = args.config.expanduser().resolve()
    existing = json.loads(destination.read_text()) if destination.exists() else {}
    if existing and (existing.get("machine_id") != args.machine or existing.get("worker_url") != args.url):
        raise RuntimeError("This config belongs to another machine/Worker; choose a different --config path.")
    key = secrets.token_hex(32) if args.rotate_key else existing.get("access_key") or secrets.token_hex(32)
    definitions = [entry for entry in existing.get("schedulers", []) if entry["id"] != args.scheduler]
    definitions.append({"id": args.scheduler, "service": args.service, "scope": "system" if args.system_service else "user",
                        "schedule": str(schedule), "state_db": str(args.state_db.expanduser().resolve())})
    config = {"machine_id": args.machine, "worker_url": args.url, "access_key": key,
              "poll_seconds": args.poll_seconds, "schedulers": definitions}
    # Persist the generated key before registration so a lost response can be retried safely.
    destination.parent.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w") as stream:
        os.fchmod(stream.fileno(), 0o600)
        json.dump(config, stream, indent=2)
        stream.write("\n")
    admin_request(args.url, "/api/admin/machines", payload={"machine_id": args.machine, "access_key": key,
                  "schedulers": [{"id": d["id"], "service": d["service"]} for d in definitions]})
    print(f"Registered {args.machine} / {args.scheduler}. Private agent configuration: {destination}")


def install_bot(token, chat, *, timeout=600):
    """Reuse a healthy webhook; otherwise provision and activate this project's Worker."""
    webhook = api(token, "getWebhookInfo")
    existing = webhook.get("url", "")
    if existing:
        parsed = urlsplit(existing)
        hostname = parsed.hostname or ""
        if (parsed.scheme != "https" or parsed.path != "/telegram" or parsed.query or parsed.fragment
                or not hostname.startswith("zepuppeteer-telegram.") or not hostname.endswith(".workers.dev")):
            raise RuntimeError("This bot already has a different webhook. The installer left it unchanged. "
                               "Use the documented activate command to explicitly move it to this Worker.")
        url = base_url(existing.removesuffix("/telegram"))
        if healthy(url):
            record_cloudflare_bot(token, url)
            print(f"Cloudflare Telegram bot already running at {url}; existing deployment reused.")
            return
    if not shutil.which("npm"):
        raise RuntimeError("Install Node.js/npm and authorize Cloudflare with "
                           "npx wrangler@4.170.0 login --device --browser=false, then rerun ./zep install --cloudflare-bot.")
    print("Installing Cloudflare deployment tools...", flush=True)
    run_tool(["npm", "ci", "--no-audit", "--no-fund"])
    run_tool(["npm", "exec", "--", "wrangler", "whoami", "--json"])
    prepare(token, chat)
    print("Creating or restoring the Cloudflare Telegram Worker...", flush=True)
    output = run_tool(["npm", "run", "deploy", "--", "--secrets-file", ".secrets.json"])
    urls = re.findall(r"https://zepuppeteer-telegram\.[a-z0-9-]+\.workers\.dev\b", output)
    if not urls:
        raise RuntimeError("Deployment returned no workers.dev URL. Inspect the deployment output before activating Telegram.")
    url = urls[-1]
    deadline = time.monotonic() + timeout
    print(f"Waiting for HTTPS readiness at {url}...", flush=True)
    while not healthy(url):
        if time.monotonic() >= deadline:
            raise RuntimeError("Worker HTTPS is not ready yet. Rerun ./zep install --cloudflare-bot after Cloudflare finishes provisioning it.")
        time.sleep(5)
    activate(token, chat, url)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    subcommands = parser.add_subparsers(dest="command", required=True)
    installer = subcommands.add_parser("install", help="Reuse the existing Cloudflare bot or deploy and activate it when missing")
    installer.add_argument("--timeout", type=int, default=600, help="Seconds to wait for a new Worker's HTTPS endpoint (default: 600)")
    subcommands.add_parser("info", help="Show bot identity and Telegram webhook delivery status")
    subcommands.add_parser("chat-id", help="Read numeric chat IDs from pending messages before webhook activation")
    subcommands.add_parser("prepare", help="Prepare ignored Worker secrets using existing .env credentials")
    subcommands.add_parser("deploy-fleet", help="Create/reuse D1 storage, migrate it, deploy fleet APIs, and activate the bot")
    trainer = subcommands.add_parser("configure-trainers", help="Save allowed Telegram trainer bots for the next deployment")
    trainer.add_argument("--bot-id", action="append", default=[], help="Allowed numeric sender bot ID; repeatable")
    trainer.add_argument("--bot-username", action="append", default=[], help="Allowed sender @username; repeatable")
    account = subcommands.add_parser("encode-account", help="Encode profile::scheme:: for Telegram trainer messages")
    account.add_argument("--profile", required=True)
    account.add_argument("--scheme", required=True)
    registration = subcommands.add_parser("register-machine", help="Register an agent with a unique key and an allowlisted scheduler service")
    registration.add_argument("--url", required=True, type=base_url)
    registration.add_argument("--machine", required=True)
    registration.add_argument("--scheduler", required=True)
    registration.add_argument("--service", required=True)
    registration.add_argument("--schedule", required=True, type=Path)
    registration.add_argument("--config", type=Path, default=ROOT / "data/telegram-agent.json")
    registration.add_argument("--state-db", type=Path, default=default_state_db())
    registration.add_argument("--system-service", action="store_true", help="Control a system service instead of the default user service")
    registration.add_argument("--poll-seconds", type=float, default=5)
    registration.add_argument("--rotate-key", action="store_true", help="Replace this machine's access key, then restart its agent")
    for name in ("machines", "revoke-machine", "queue-status"):
        management = subcommands.add_parser(name, help={"machines": "List registered machines and their last reported status",
            "revoke-machine": "Revoke one machine key and cancel its pending commands", "queue-status": "Queue a harmless service-status command for end-to-end verification"}[name])
        management.add_argument("--url", required=True, type=base_url)
        if name != "machines":
            management.add_argument("--machine", required=True)
        if name == "queue-status":
            management.add_argument("--scheduler", required=True)
    for command, help_text in (("verify", "Check the deployed Worker's health, authentication, and replies"),
                               ("activate", "Verify the Worker, register its webhook, and send a startup message")):
        command_parser = subcommands.add_parser(command, help=help_text)
        command_parser.add_argument("--url", required=True, type=base_url, help="Deployed Worker's HTTPS root URL")
    args = parser.parse_args()
    try:
        if args.command == "encode-account":
            import base64
            for part in (args.profile, args.scheme):
                if not part or len(part) > 150 or "::" in part or "|" in part or part.strip() != part or any(ord(c) < 32 or ord(c) == 127 for c in part):
                    raise ValueError("Profile and scheme need nonempty names without delimiters or control characters.")
            print(base64.b64encode(f"{args.profile}::{args.scheme}::".encode()).decode())
            return 0
        if args.command == "configure-trainers":
            names = sorted({name.removeprefix("@").lower() for name in args.bot_username})
            ids = sorted(set(args.bot_id))
            if (not names and not ids or any(not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{4,31}", name) for name in names)
                    or any(not re.fullmatch(r"[1-9]\d{0,15}", value) for value in ids)):
                raise ValueError("Supply valid sender bot usernames or numeric bot IDs.")
            values = json.loads(SECRETS_FILE.read_text())
            if values.get("TELEGRAM_BOT_USERNAME", "").lower() in names or str(values.get("TELEGRAM_BOT_TOKEN", "")).split(":")[0] in ids:
                raise ValueError("Use a separate trainer sender bot, not Zepuppeteer itself.")
            values.update(TRAINER_BOT_IDS=",".join(ids), TRAINER_BOT_USERNAMES=",".join(names))
            descriptor = os.open(SECRETS_FILE, os.O_WRONLY | os.O_TRUNC, 0o600)
            with os.fdopen(descriptor, "w") as stream:
                os.fchmod(stream.fileno(), 0o600)
                json.dump(values, stream, indent=2)
                stream.write("\n")
            print("Allowed trainer senders saved; run deploy-fleet to apply. No bot tokens were changed.")
            return 0
        if args.command == "register-machine":
            if not 1 <= args.poll_seconds <= 30:
                raise ValueError("Poll interval must be between 1 and 30 seconds.")
            register_machine(args)
            return 0
        if args.command in {"machines", "revoke-machine", "queue-status"}:
            if args.command == "machines":
                result = admin_request(args.url, "/api/admin/machines")
            elif args.command == "revoke-machine":
                from zepuppeteer.telegram.agent import IDENTIFIER
                if not IDENTIFIER.fullmatch(args.machine):
                    raise ValueError("Invalid machine ID.")
                result = admin_request(args.url, "/api/admin/machines/" + args.machine, method="DELETE")
            else:
                result = admin_request(args.url, "/api/admin/commands", payload={"machine_id": args.machine,
                    "scheduler_id": args.scheduler, "action": "status"})
            print(json.dumps(result, indent=2))
            return 0
        if args.command == "chat-id":
            token, _ = _telegram_credentials()
            if not token:
                raise RuntimeError("Set telegram_bot_token in the repository .env using your token from @BotFather.")
            chat_ids(token)
            return 0
        token, chat = credentials()
        if args.command == "deploy-fleet":
            deploy_fleet(token, chat)
        elif args.command == "install":
            if args.timeout <= 0:
                raise ValueError("Timeout must be positive.")
            install_bot(token, chat, timeout=args.timeout)
        elif args.command == "info":
            info(token)
        elif args.command == "prepare":
            prepare(token, chat)
        elif args.command == "verify":
            verify(args.url, chat)
        else:
            activate(token, chat, args.url)
    except (RuntimeError, ValueError, OSError, KeyError) as error:
        if isinstance(error, RuntimeError):
            print(str(error), file=sys.stderr)
        else:
            print(f"Setup failed ({type(error).__name__}); check the local configuration.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
