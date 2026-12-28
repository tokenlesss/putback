import os
import stat
import sys

import pytest

from putback import _hook, _run

# putback itself needs Python 3.11. Its plugin has to do with the 3.9 of a Mac, so there everything is tested but the hooks
# that `putback setup` writes, which start Python with -P.
_SETUP = ("test_opencode.py::", "test_the_real_hook_commands", "opencode_with_two", "test_the_command_runs_as_the_agent", "test_the_whole_path_when")


def pytest_collection_modifyitems(items):
    if sys.version_info < (3, 11):  # noqa: UP036
        for item in items:
            if any(name in item.nodeid for name in _SETUP):
                item.add_marker(pytest.mark.skip(reason="needs Python 3.11"))


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("PUTBACK_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))  # Never the real usage counts.
    (tmp_path / "user").mkdir()
    for name in ("HOME", "USERPROFILE"):  # Nor the real settings of a coding agent.
        monkeypatch.setenv(name, str(tmp_path / "user"))
    agents = ("CLAUDE_CONFIG_DIR", "CODEX_HOME", "COPILOT_HOME", "GEMINI_CLI_HOME")
    for name in ("CLAUDE_PROJECT_DIR", "CI", "DO_NOT_TRACK", *agents, *_run._CHATS):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(_run, "_active", [])
    monkeypatch.setattr(_hook, "_check_version", lambda: None)
    return tmp_path / "home"


@pytest.fixture
def folder(tmp_path, monkeypatch):
    root = tmp_path / "work" / "notes"
    make(root, {"plan.md": "a\nb\nc\n", "todo.txt": "x\ny\n", "old/k.txt": "keep\n", "data.bin": bytes(range(256))})
    (root / "empty").mkdir()
    monkeypatch.chdir(root)
    return root


def make(root, files):
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text if isinstance(text, bytes) else text.encode())


def put(path, text):
    path.write_bytes(text.encode())  # Without Windows turning line ends into its own.


def picture(root):
    """Everything about a folder that undo promises to restore."""
    found = {}
    for path in sorted(root.rglob("*")):
        st = path.lstat()
        rel = path.relative_to(root).as_posix()
        if path.is_symlink():
            found[rel] = ("link", os.readlink(path))
        elif path.is_dir():
            found[rel] = ("dir", stat.S_IMODE(st.st_mode))
        else:
            found[rel] = ("file", path.read_bytes(), stat.S_IMODE(st.st_mode), st.st_mtime_ns)
    return found
