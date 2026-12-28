"""Gives this project another GitHub account, another name, or both, in every file: python tools/rename.py --owner NAME --name NAME

The name is the one of the package, the command, the plugin and the folder with the saved copies. What it can't change are
pictures and videos, and saved copies and hooks that people already have under the old name.
Run `ruff check --fix` and `python tools/plugin.py` after it: imports are sorted by name.
"""

import argparse
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--owner")
    parser.add_argument("--name")
    given = parser.parse_args()
    if given.name and not re.fullmatch("[a-z][a-z0-9]*", given.name):
        parser.error("The name can only have small letters and digits, because it is also the name to import.")
    old_owner, old_name = re.search(r"github\.com/([\w-]+)/([\w-]+)", (ROOT / "pyproject.toml").read_text(encoding="utf-8")).groups()
    new_owner, new_name = given.owner or old_owner, given.name or old_name
    changes = [(old_owner, new_owner)] + [(form(old_name), form(new_name)) for form in (str.lower, str.upper, str.capitalize)]
    files = subprocess.run(["git", "ls-files", "--cached", "--others", "--exclude-standard"], cwd=ROOT, capture_output=True, text=True, check=True).stdout
    for name in files.splitlines():
        file = ROOT / name
        data = file.read_bytes()
        if b"\0" not in data:  # Not a picture.
            for old, new in changes:
                data = data.replace(old.encode(), new.encode())
            file.write_bytes(data)
        to = ROOT / name.replace(old_name, new_name)
        to.parent.mkdir(parents=True, exist_ok=True)
        file.rename(to)
        if to != file and not any(file.parent.iterdir()):
            file.parent.rmdir()
    subprocess.run([sys.executable, ROOT / "tools" / "plugin.py"], check=True)


if __name__ == "__main__":
    main()
