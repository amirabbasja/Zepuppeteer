"""Shared account checks and marker-based objectives for visual Colab tasks."""

import json
from pathlib import Path
import re
from urllib.parse import urlsplit

from ...config import read_toml
from ...models import NeedsAttention
from ...vpn import vpn_required
from .ocr import ColabOCR


def cell_marker(source):
    lines = source.splitlines() if isinstance(source, str) else "".join(source).splitlines()
    first = next((line.strip() for line in lines if line.strip()), "")
    return first if re.fullmatch(r"#(?:config|cleanup|training-[1-9]\d*)", first) else None


def load_settings(ctx):
    metadata = read_toml(ctx.profile.manifest_path) if ctx.profile.manifest_path else {}
    data = metadata.get("profile", {}).get("platforms", {}).get("colab")
    if data is None:
        return None
    if not isinstance(data, dict):
        raise ValueError("profile.platforms.colab must be a TOML table.")
    for key in ("notebook_name", "notebook_url"):
        if not isinstance(data.get(key), str) or not data[key].strip():
            raise ValueError(f"profile.platforms.colab requires {key}.")
    url = urlsplit(data["notebook_url"])
    if url.scheme != "https" or url.hostname != "colab.research.google.com" or url.port not in (None, 443) or url.username or url.password:
        raise ValueError("notebook_url must be a Google Colab HTTPS URL without credentials.")
    data = dict(data)
    if "notebook_reference" not in data and ctx.profile.manifest_path:
        reference = ctx.profile.manifest_path.parent / "src/train.ipynb"
        if reference.is_file():
            data["notebook_reference"] = "src/train.ipynb"
    return data


def training_markers(ctx, settings):
    numbers = ctx.params.get("training_numbers")
    if numbers is not None and (not isinstance(numbers, list) or not numbers
            or any(type(number) is not int or number <= 0 for number in numbers)
            or len(set(numbers)) != len(numbers)):
        raise ValueError("training_numbers must be a nonempty list of unique positive integers.")
    reference = settings.get("notebook_reference")
    if reference is not None:
        path = Path(reference).expanduser()
        if not path.is_absolute():
            if ctx.profile.manifest_path is None:
                raise ValueError("A relative notebook_reference needs a profile manifest path.")
            path = ctx.profile.manifest_path.parent / path
        notebook = json.loads(path.read_text(encoding="utf-8"))
        markers = [cell_marker(cell.get("source", [])) for cell in notebook.get("cells", []) if cell.get("cell_type") == "code"]
        known = [marker for marker in markers if marker]
        if known.count("#config") != 1 or known.count("#cleanup") != 1 or len(known) != len(set(known)):
            raise ValueError("The reference notebook needs unique first-line markers, one #config, and one #cleanup.")
        available = sorted(int(marker.split("-")[1]) for marker in known if marker.startswith("#training-"))
        if numbers is None:
            numbers = available
        elif any(number not in available for number in numbers):
            raise ValueError("A requested training marker is absent from notebook_reference.")
    if numbers is None:
        raise ValueError("Set training_numbers or profile.platforms.colab.notebook_reference for colab_human startup.")
    if not isinstance(numbers, list) or not numbers or any(type(number) is not int or number <= 0 for number in numbers) or len(set(numbers)) != len(numbers):
        raise ValueError("training_numbers must be a nonempty list of unique positive integers.")
    return [f"#training-{number}" for number in sorted(numbers)]


async def perform(ctx, settings, stage, *, markers=(), wait_for_completion=False, task_number=None):
    if not callable(getattr(ctx.browser, "capture", None)) or not callable(getattr(ctx.browser, "act", None)):
        raise NeedsAttention("colab_human requires a native desktop session, not a browser driver.")
    if vpn_required(ctx.profile, platforms={"colab"}):
        route = getattr(ctx.browser, "_zepuppeteer_vpn_route", None)
        if route is None:
            raise NeedsAttention("Colab requires a VPN, but this native browser has no active profile tunnel.")
        await route.check_connection()
    return await ColabOCR(ctx, settings, stage).stage(stage, markers=markers,
        wait_for_completion=wait_for_completion, task_number=task_number)
