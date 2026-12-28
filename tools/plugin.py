"""Copies putback into the plugin, because a plugin can only use what is in its own folder. Run it after every change in src."""

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FROM, TO = ROOT / "src" / "putback", ROOT / "plugin" / "lib" / "putback"
# Not _usage.py: the plugin has one of its own that counts nothing, so there is nothing in it that can use the network.
FILES = ("__init__.py", "__main__.py", "_files.py", "_hook.py", "_plugin.py", "_run.py", "_words.py")


def version() -> str:
    return re.search(r'__version__ = "(.+)"', (FROM / "__init__.py").read_text(encoding="utf-8")).group(1)


if __name__ == "__main__":
    TO.mkdir(parents=True, exist_ok=True)
    for name in FILES:
        (TO / name).write_bytes((FROM / name).read_bytes())
    (ROOT / "plugin" / "LICENSE").write_bytes((ROOT / "LICENSE").read_bytes())
    for file in (ROOT / "plugin" / ".claude-plugin" / "plugin.json", ROOT / "plugin" / ".codex-plugin" / "plugin.json"):
        manifest = json.loads(file.read_text(encoding="utf-8")) | {"version": version()}
        file.write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
