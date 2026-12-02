"""Observe local fixture actions from Camoufox's page world without JS handles."""

import json
from uuid import uuid4


async def record_actions(context, name, actions):
    prefix = "zepuppeteer-fixture-" + uuid4().hex + ":"

    def listen(page):
        def recorded(message):
            if message.text.startswith(prefix):
                actions.append(json.loads(message.text[len(prefix):]))
        page.on("console", recorded)

    context.on("page", listen)
    for page in context.pages:
        listen(page)
    await context.add_init_script(
        "mw:globalThis[" + json.dumps(name) + "] = action => console.log("
        + json.dumps(prefix) + " + JSON.stringify(action));")
