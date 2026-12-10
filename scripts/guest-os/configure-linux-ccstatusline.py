#!/usr/bin/python3 -I
"""Generate the Cage default theme for ccstatusline 2.2.34."""
import json
import os
from pathlib import Path
import shlex
from tempfile import TemporaryDirectory


ASSETS = Path(__file__).resolve().parent
CONFIG_NAME = "cage-2.2.34.json"


def write_default(path, data, mode):
    if os.path.lexists(path):
        return
    with TemporaryDirectory(prefix=".cage-statusline-", dir=path.parent) as tmp:
        draft = Path(tmp) / path.name
        draft.write_bytes(data)
        draft.chmod(mode)
        try:
            os.link(draft, path)
        except FileExistsError:
            # Another invocation or a user's config won the race.
            pass


def configure(directory):
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    config = json.loads((ASSETS / "ccstatusline-cage.json").read_text(encoding="utf-8"))
    helper = directory.resolve() / "reset-time.py"
    for line in config["lines"]:
        for widget in line:
            if widget["type"] == "custom-command":
                widget["commandPath"] = shlex.join([
                    "/usr/bin/python3", "-I", str(helper), widget["commandPath"],
                ])
    write_default(helper, (ASSETS / "ccstatusline-reset-time.py").read_bytes(), 0o755)
    path = directory / CONFIG_NAME
    write_default(path, (json.dumps(config, indent=2) + "\n").encode("utf-8"), 0o600)
    return path


if __name__ == "__main__":
    print(configure(Path.home() / ".config" / "ccstatusline"))
