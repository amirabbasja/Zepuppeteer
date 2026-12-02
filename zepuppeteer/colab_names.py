"""Preserve saved execution identities across the Colab driver namespace rename."""

from dataclasses import asdict


_NAMES = {"colab" + suffix: "colab_driver" + suffix
          for suffix in ("", "_session", "_runtime_keep_alive", "_stop_runtime")}


def driver_name(value):
    if value.startswith("colab."):
        return "colab_driver." + value.removeprefix("colab.")
    if value.startswith("schedule.colab."):
        return "schedule.colab_driver." + value.removeprefix("schedule.colab.")
    return _NAMES.get(value, value)


def fingerprint_workflow(workflow):
    """A directory/name-only migration must not reset persistent next due times."""
    data = asdict(workflow)
    reverse = {new: old for old, new in _NAMES.items()}
    data["name"] = reverse.get(data["name"], data["name"])
    if data["name"].startswith("schedule.colab_driver."):
        data["name"] = data["name"].replace("schedule.colab_driver.", "schedule.colab.", 1)
    for step in data["steps"]:
        for key in ("id", "task"):
            if step[key].startswith("colab_driver."):
                step[key] = step[key].replace("colab_driver.", "colab.", 1)
    return data
