import contextlib
import errno
import json
import os
import random
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from conftest import make, picture, put

import putback
from putback import PutbackError, __main__, _files, _run, _usage

UNIX = os.name != "nt"
unix_only = pytest.mark.skipif(not UNIX, reason="Unix permissions and links")


def kinds(run):
    return {(c.kind, c.path) for c in run.changes}


def test_edit_delete_new_and_move(folder):
    before = picture(folder)
    with putback.start(folder, quiet=True) as run:
        put(folder / "plan.md", "a\nB\nc\nd\n")
        put(folder / "todo.txt", "")
        (folder / "data.bin").unlink()
        (folder / "old/k.txt").rename(folder / "k2.txt")
        make(folder, {"new/one.txt": "1", "new/two.txt": "2"})
    assert kinds(run) == {
        ("changed", "plan.md"),
        ("emptied", "todo.txt"),
        ("deleted", "data.bin"),
        ("moved", "k2.txt"),
        ("new", "new/one.txt"),
        ("new", "new/two.txt"),
    }
    after = picture(folder)
    result = run.undo()
    assert not result.left_alone
    assert picture(folder) == before
    assert run.undone
    assert not run.redo().left_alone
    assert {k: v[:3] for k, v in picture(folder).items()} == {k: v[:3] for k, v in after.items()}
    run.undo()
    assert picture(folder) == before


def test_the_report_says_it_in_plain_words(folder):
    with putback.start(folder, quiet=True) as run:
        put(folder / "plan.md", "a\nB\nc\nd\n")
        put(folder / "todo.txt", "")
        (folder / "data.bin").unlink()
        make(folder, {"new/one.txt": "1", "new/two.txt": "2"})
    lines = [" ".join(line.split()) for line in run.report().splitlines()]
    assert lines[0] == f"putback 5 changes in notes/ (run {run.id})"
    assert "deleted data.bin 256 bytes" in lines
    assert "emptied todo.txt had 2 lines, now empty" in lines
    assert "changed plan.md +2 -1 lines" in lines
    assert "new new/ 2 files, 2 bytes" in lines
    assert "new new/one.txt 1 line" in [" ".join(line.split()) for line in run.report(everything=True).splitlines()]
    assert "-b\n+B" in run.diff("plan.md")
    assert "data.bin: not shown" in run.diff()


def test_nothing_changed(folder):
    with putback.start(folder, quiet=True) as run:
        put(folder / "plan.md", "a\nb\nc\n")  # The same text again.
    assert run.changes == []
    assert "nothing changed in notes/" in run.report()
    assert "nothing to undo" in str(run.undo())


def test_the_whole_folder_is_deleted(folder, monkeypatch, tmp_path):
    before = picture(folder)
    monkeypatch.chdir(tmp_path)
    with putback.start(folder, quiet=True) as run:
        shutil.rmtree(folder)
    assert not folder.exists()
    assert not run.undo().left_alone
    assert picture(folder) == before


def test_one_file_back(folder):
    with putback.start(folder, quiet=True) as run:
        put(folder / "plan.md", "no")
        shutil.rmtree(folder / "old")
        (folder / "todo.txt").rename(folder / "done.txt")
    result = run.undo("old/k.txt")
    assert result.done == ["old/k.txt"]
    assert "put back old/k.txt in notes/" in str(result)
    assert (folder / "old/k.txt").read_text() == "keep\n"
    assert (folder / "plan.md").read_text() == "no"
    assert not run.undone
    assert "(put back)" in run.report()
    run.undo("done.txt")  # Either name of a moved file means both.
    assert (folder / "todo.txt").exists()
    assert not (folder / "done.txt").exists()
    with pytest.raises(PutbackError, match="didn't change"):
        run.undo("data.bin")
    run.undo(str(folder / "plan.md"))
    assert run.undone


def test_later_edits_are_left_alone(folder):
    with putback.start(folder, quiet=True) as run:
        for name in ("plan.md", "todo.txt", "fresh.txt"):
            put(folder / name, "agent")
    put(folder / "plan.md", "mine")
    put(folder / "fresh.txt", "mine too")
    result = run.undo()
    assert set(result.left_alone) == {"plan.md", "fresh.txt"}
    assert (folder / "plan.md").read_text() == "mine"
    assert (folder / "todo.txt").read_text() == "x\ny\n"
    assert not run.undo(force=True).left_alone
    assert (folder / "plan.md").read_text() == "a\nb\nc\n"
    assert not (folder / "fresh.txt").exists()
    run.redo()  # What force took away wasn't lost either.
    assert (folder / "plan.md").read_text() == "mine"
    assert (folder / "fresh.txt").read_text() == "mine too"


def test_redo_leaves_later_edits_alone(folder):
    with putback.start(folder, quiet=True) as run:
        put(folder / "plan.md", "agent")
    run.undo()
    put(folder / "plan.md", "mine")
    assert run.redo().left_alone == {"plan.md": "changed after the undo"}
    assert (folder / "plan.md").read_text() == "mine"
    assert run.undo().left_alone  # Still mine, and what undo kept is still there.
    put(folder / "plan.md", "a\nb\nc\n")
    run.redo()
    assert (folder / "plan.md").read_text() == "agent"


def test_your_new_file_in_the_agents_new_folder_stays(folder):
    with putback.start(folder, quiet=True) as run:
        make(folder, {"out/a.txt": "agent"})
    make(folder, {"out/mine.txt": "mine"})
    run.undo()
    assert not (folder / "out/a.txt").exists()
    assert (folder / "out/mine.txt").read_text() == "mine"


def test_undo_twice_and_two_runs(folder):
    with putback.start(folder, quiet=True) as first:
        put(folder / "plan.md", "one")
    with putback.start(folder, quiet=True) as second:
        put(folder / "todo.txt", "two")
    putback.undo()
    assert (folder / "plan.md").read_text() == "one"
    assert "already put back" in str(putback.undo())
    assert (folder / "plan.md").read_text() == "one"  # A second undo doesn't reach into the run before.
    assert putback.last().id == second.id
    assert not first.undo().left_alone
    assert (folder / "plan.md").read_text() == "a\nb\nc\n"


def test_a_run_that_was_cut_off(folder):
    before = picture(folder)
    code = f"import os, putback; putback.start({str(folder)!r}); open('plan.md','w').write('half'); os.remove('data.bin'); os._exit(9)"
    subprocess.run([sys.executable, "-c", code], check=False, cwd=folder)
    run = putback.last()
    assert run.running
    assert "hasn't ended" in run.report()
    with pytest.raises(PutbackError, match="hasn't ended"):
        run.undo()
    run.undo(force=True)
    assert picture(folder) == before


def test_start_without_with_ends_with_the_program(folder):
    code = "import putback; putback.start(); open('plan.md','w').write('x\\n'); raise SystemExit(3)"
    done = subprocess.run([sys.executable, "-c", code], check=False, cwd=folder, capture_output=True, text=True)
    assert done.returncode == 3
    assert "1 change in notes/" in done.stderr
    putback.undo()
    assert (folder / "plan.md").read_text() == "a\nb\nc\n"


def test_starting_again_ends_the_run_before(folder, capsys):
    first = putback.start(folder)
    put(folder / "plan.md", "one")
    second = putback.start(folder)
    assert not first.running
    assert "1 change" in capsys.readouterr().err
    put(folder / "todo.txt", "two")
    second.undo()
    assert (folder / "todo.txt").read_text() == "x\ny\n"
    assert (folder / "plan.md").read_text() == "one"


def test_undo_on_error(folder, capsys):
    with pytest.raises(ValueError, match="boom"), putback.start(folder, undo_on_error=True):
        put(folder / "plan.md", "broken")
        raise ValueError("boom")
    assert (folder / "plan.md").read_text() == "a\nb\nc\n"
    assert "undid it" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("answers", "plan", "todo"), [(["y"], "agent", "agent"), (["n"], "a\nb\nc\n", "x\ny\n"), (["d", "nope", "plan.md", "y"], "a\nb\nc\n", "agent")]
)
def test_ask(folder, monkeypatch, answers, plan, todo):
    monkeypatch.setattr(_usage, "_someone_is_there", lambda: True)
    monkeypatch.setattr("builtins.input", lambda _: answers.pop(0))
    with putback.start(folder, ask=True):
        put(folder / "plan.md", "agent")
        put(folder / "todo.txt", "agent")
    assert not answers
    assert (folder / "plan.md").read_text() == plan
    assert (folder / "todo.txt").read_text() == todo


@pytest.mark.parametrize(
    ("given", "meant"),
    [
        ("Plan.md", "plan.md"),
        ("notes.txt", "my notes.txt"),
        ("k.txt", "old/k.txt"),
        ("plna.md", "plan.md"),
        ("other/k.txt", "old/k.txt"),
        ("zebra.py", None),
        (".txt", None),
    ],
)
def test_a_name_that_is_a_little_off(folder, given, meant):
    with putback.start(folder):
        for name in ("plan.md", "old/k.txt", "my notes.txt"):
            put(folder / name, "agent")
    for act in (putback.undo, putback.last().diff):
        with pytest.raises(PutbackError) as err:
            act(given)
        assert str(err.value).endswith(f"Did you mean {meant}?" if meant else "show --all")


@pytest.mark.parametrize(
    ("typed", "expected"),
    [
        (["undoo"], "Did you mean this? "),
        (["Claude"], "setup claude"),
        (["blah"], "no command called blah"),
        (["undo", "--frce"], "undo --help"),
        (["undo", "--to"], "undo --help"),
    ],
)
def test_a_mistake_gets_a_short_answer(folder, capsys, typed, expected):
    with pytest.raises(SystemExit) as end:
        __main__.main(typed)
    said = capsys.readouterr().err
    assert end.value.code == 2
    assert expected in said
    assert len(said.splitlines()) == 2


def test_help(folder, capsys):
    for typed in (["help"], ["--help"], ["undo", "--help"]):
        with pytest.raises(SystemExit) as end:
            __main__.main(typed)
        assert end.value.code == 0
    assert capsys.readouterr().out.count("putback setup  ") == 2  # Not in the help of undo.


def test_ask_without_a_person_keeps_the_changes(folder, monkeypatch, capsys):
    monkeypatch.setattr("builtins.input", lambda _: pytest.fail("asked"))
    with putback.start(folder, ask=True):
        put(folder / "plan.md", "agent")
    assert (folder / "plan.md").read_text() == "agent"
    assert "can't ask whether to keep these changes" in capsys.readouterr().err


@pytest.mark.skipif(os.name == "nt", reason="needs a made-up terminal")
def test_ask_does_not_wait_when_nobody_can_see_the_question(folder):
    """A coding agent can have a real keyboard behind it and still capture the output."""
    ends = os.openpty()
    code = "import putback\nwith putback.start('.', ask=True): open('new.txt', 'w').close()"
    env = os.environ | {"PYTHONPATH": str(Path(putback.__file__).parent.parent)}
    try:
        done = subprocess.run([sys.executable, "-c", code], stdin=ends[1], capture_output=True, text=True, cwd=folder, env=env, timeout=60, check=False)
    finally:
        for end in ends:
            os.close(end)
    assert done.returncode == 0
    assert "can't ask whether to keep these changes" in done.stderr
    assert (folder / "new.txt").exists()


@pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
@pytest.mark.parametrize("version", ["2", "3", "4"])
def test_a_look_with_git_status_is_not_a_change(folder, version):
    def git(*args):
        full = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "gc.auto=0", "-c", "maintenance.auto=false", *args]
        return subprocess.run(full, check=True, capture_output=True, text=True).stdout

    def look():
        """Like git status, after something touched a file. Git then writes the new time into its index."""
        old = (folder / ".git/index").read_bytes()
        os.utime(folder / "todo.txt", (1e9, 1e9 + look.times))
        look.times += 1
        shown = git("status", "--short")
        assert (folder / ".git/index").read_bytes() != old
        return shown

    look.times = 1
    git("init", "-q")
    git("add", "-A")
    git("commit", "-qm", "first")
    git("update-index", "--index-version", "2" if version == "3" else version)
    if version == "3":
        put(folder / "later.txt", "x")
        git("add", "--intent-to-add", "later.txt")
    assert (folder / ".git/index").read_bytes()[7] == int(version)
    first = git("status", "--short")
    with putback.start(folder, quiet=True) as run:
        put(folder / "plan.md", "agent")
        look()
        git("add", "plan.md")
    assert {c.path for c in run.changes if not c.path.startswith(".git/objects")} == {".git/index", "plan.md"}
    second = look()
    result = run.undo()
    assert not result.left_alone
    assert look() == first
    run.redo()
    assert git("status", "--short") == second
    git("fsck", "--strict")
    with putback.start(folder, quiet=True) as run:
        look()
    assert [c.path for c in run.changes] == []


@pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
def test_git_goes_back_as_a_whole_or_not_at_all(folder):
    def git(*args):
        return subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "gc.auto=0", "-c", "maintenance.auto=false", *args],
            cwd=folder,
            check=True,
            capture_output=True,
            text=True,
        ).stdout

    git("init", "-q")
    git("add", "-A")
    git("commit", "-qm", "first")
    before = picture(folder)
    with putback.start(folder, quiet=True) as run:
        put(folder / "plan.md", "agent\n")
        git("commit", "-qam", "agent")
    assert "Git's own records" in run.report()
    assert run.undo().done == [".git/", "plan.md"]
    assert {k: v[:3] for k, v in picture(folder).items()} == {k: v[:3] for k, v in before.items()}  # Git refreshes file times by itself.
    assert git("log", "--format=%s") == "first\n"
    run.redo()
    assert git("log", "--format=%s") == "agent\nfirst\n"
    put(folder / "x.txt", "x")
    git("add", "x.txt")
    git("commit", "-qm", "mine")
    result = run.undo()
    assert result.left_alone == {".git/": "changed after the run"}
    assert (folder / "plan.md").read_text() == "a\nb\nc\n"
    assert git("log", "--format=%s") == "mine\nagent\nfirst\n"
    git("fsck", "--strict")


def test_a_database_stays_in_one_piece(folder):
    make(folder, {"app.db": "1", "app.db-wal": "1"})
    with putback.start(folder, quiet=True) as run:
        make(folder, {"app.db": "2", "app.db-wal": "2"})
    make(folder, {"app.db-wal": "3"})
    assert set(run.undo().left_alone) == {"app.db", "app.db-wal"}
    assert (folder / "app.db").read_text() == "2"


@unix_only
def test_links_are_never_followed(folder, tmp_path):
    outside = tmp_path / "outside"
    make(outside, {"k.txt": "precious", "other.txt": "precious"})
    (folder / "link").symlink_to(outside)
    before, precious = picture(folder), picture(outside)
    with putback.start(folder, quiet=True) as run:
        shutil.rmtree(folder / "old")
        (folder / "old").symlink_to(outside)  # The folder is now a door to somewhere else.
        (folder / "link").unlink()
        (folder / "link").mkdir()
    assert "was a folder, now a link" in run.report()
    assert not run.undo("old/k.txt").left_alone
    assert not (folder / "old").is_symlink()
    run.undo()
    assert picture(folder) == before
    assert picture(outside) == precious


@unix_only
def test_a_link_put_in_the_way_after_the_run(folder, tmp_path):
    outside = tmp_path / "outside"
    make(outside, {"k.txt": "precious"})
    with putback.start(folder, quiet=True) as run:
        put(folder / "old/k.txt", "agent")
    shutil.rmtree(folder / "old")
    (folder / "old").symlink_to(outside)
    for force in (False, True):
        assert "old/k.txt" in run.undo(force=force).left_alone
    assert (outside / "k.txt").read_text() == "precious"
    folder.rename(folder.with_name("real"))
    folder.symlink_to(outside)
    with pytest.raises(PutbackError, match="not a folder any more"):
        run.undo(force=True)


@unix_only
def test_permissions(folder):
    (folder / "plan.md").chmod(0o640)
    (folder / "old").chmod(0o755)
    before = picture(folder)
    with putback.start(folder, quiet=True) as run:
        (folder / "plan.md").chmod(0o755)
        (folder / "todo.txt").chmod(0)
        put(folder / "old/k.txt", "agent")
        (folder / "old").chmod(0o555)
        make(folder, {"locked/a.txt": "agent"})
        (folder / "locked").chmod(0o500)
    assert ("mode", "plan.md") in kinds(run)
    assert not run.undo().left_alone
    assert picture(folder) == before


@unix_only
@pytest.mark.skipif(UNIX and os.geteuid() == 0, reason="root can read everything")
def test_what_cannot_be_read_is_said_and_never_touched(folder, capsys):
    make(folder, {"secret/s.txt": "s", "closed.txt": "c"})
    (folder / "secret").chmod(0)
    (folder / "closed.txt").chmod(0)
    try:
        with putback.start(folder) as run:
            put(folder / "plan.md", "agent")
            (folder / "secret").chmod(0o755)
        text = capsys.readouterr().err
        assert "can't cover secret, closed.txt" in text or "can't cover closed.txt, secret" in text
        assert "secret" in run.report()
        run.undo()
        assert (folder / "secret/s.txt").read_text() == "s"
    finally:
        (folder / "secret").chmod(0o755)
        (folder / "closed.txt").chmod(0o644)


@unix_only
@pytest.mark.skipif(UNIX and os.geteuid() == 0, reason="root can read everything")
def test_a_folder_the_agent_locked_is_not_called_deleted(folder):
    with putback.start(folder, quiet=True) as run:
        (folder / "old").chmod(0)
    assert kinds(run) == {("mode", "old")}
    run.undo()
    assert (folder / "old/k.txt").read_text() == "keep\n"


def test_rebuilt_folders_are_left_out_and_named(folder):
    make(folder, {"node_modules/a/index.js": "1", "env/pyvenv.cfg": "", "env/lib.py": "1", "raw/big.bin": "1", "src/env/settings.py": "1"})
    with putback.start(folder, skip=["raw"], quiet=True) as run:
        make(folder, {"node_modules/a/index.js": "2", "raw/big.bin": "2", "src/env/settings.py": "2"})
        (folder / "env/pyvenv.cfg").unlink()  # Still the same environment, so still left out.
        make(folder, {"old/pyvenv.cfg": ""})  # Was covered when the run began, so still covered.
        (folder / "old/k.txt").unlink()
    assert kinds(run) == {("changed", "src/env/settings.py"), ("new", "old/pyvenv.cfg"), ("deleted", "old/k.txt")}
    assert "Not covered: env, node_modules/, raw" in run.report()
    run.undo()
    assert (folder / "env/lib.py").exists()
    assert (folder / "node_modules/a/index.js").read_text() == "2"


def test_folders_it_refuses(folder, home, tmp_path, monkeypatch):
    for bad in (Path.home(), Path(folder.anchor), Path.home().parent):
        with pytest.raises(PutbackError, match="too much"):
            putback.start(bad)
    with pytest.raises(PutbackError, match="no folder"):
        putback.start(tmp_path / "missing")
    monkeypatch.setenv("PUTBACK_HOME", str(folder / "inside"))
    with pytest.raises(PutbackError, match="PUTBACK_HOME"):
        putback.start(folder)


def test_too_big_stops_before_the_agent_starts(folder, monkeypatch, home):
    monkeypatch.setattr(_files, "_clone", None)
    with open(folder / "huge.bin", "wb") as f:
        f.truncate(60_000_000)
    with pytest.raises(PutbackError, match=r'huge.bin \(60 MB\).*skip=\["huge.bin"\]'):
        putback.start(folder, max_gb=0.01)
    assert not list((home / "runs").iterdir())
    with putback.start(folder, max_gb=0.01, skip="huge.bin", quiet=True) as run:
        (folder / "huge.bin").unlink()
    assert run.changes == []


def test_files_that_are_only_in_icloud_count_as_a_download(folder, tmp_path, monkeypatch):
    monkeypatch.setattr(_files, "can_clone", lambda src, there: src.name != "movie")  # Trying that one would download it.
    big = {"k": "f", "size": 3_000_000_000}
    _run._check_size(folder, [("small", {"k": "f", "size": 1}), ("local", big | {"blob": "x"})], tmp_path, 2)
    with pytest.raises(PutbackError, match="holds 3 GB that is only in iCloud, and the limit is 2 GB. The biggest parts are movie"):
        _run._check_size(folder, [("small", {"k": "f", "size": 1}), ("movie", big | {"cloud": True})], tmp_path, 2)


def _tags(path, **new):
    """What is attached to a file, after adding something."""
    if sys.platform == "darwin":
        for name, value in new.items():
            subprocess.run(["xattr", "-w", f"user.{name}", value, path], check=True)
        names = subprocess.run(["xattr", path], check=True, capture_output=True, text=True).stdout.split()
        return {n: subprocess.run(["xattr", "-p", n, path], check=True, capture_output=True).stdout for n in names if n.startswith("user.")}
    for name, value in new.items():
        os.setxattr(path, f"user.{name}", value.encode())
    return {n: os.getxattr(path, n) for n in os.listxattr(path) if n.startswith("user.")}


@pytest.mark.skipif(sys.platform == "win32", reason="Windows has no such tags")
@pytest.mark.parametrize("clone", [True, False])
def test_the_tags_of_a_file_come_back(folder, monkeypatch, clone):
    if not clone and _files._clone:
        monkeypatch.setattr(_files, "_clone", lambda src, dst: (_ for _ in ()).throw(OSError("not on this disk")))
    try:
        tags = _tags(folder / "plan.md", color="red", note="")
    except OSError:
        pytest.skip("this disk has no tags")
    assert len(tags) == 2
    with putback.start(folder, quiet=True) as run:
        put(folder / "temp", "agent")
        (folder / "temp").replace(folder / "plan.md")
        _tags(folder / "plan.md", agent="1")
        (folder / "todo.txt").unlink()
    run.undo()
    assert _tags(folder / "plan.md") == tags
    run.redo()
    assert len(_tags(folder / "plan.md")) == 1
    assert not list(folder.rglob("._*"))


@pytest.mark.skipif(sys.platform == "win32", reason="Windows has no such owners")
def test_the_owner_of_a_file_comes_back(folder):
    """As an administrator, any owner. Otherwise only a group that this person is in too."""
    root = os.geteuid() == 0
    other = [1234, 1234] if root else [-1, next((g for g in os.getgroups() if g != (folder / "plan.md").stat().st_gid), None)]
    if other[1] is None:
        pytest.skip("this person is in one group only")
    paths = [folder / "plan.md", folder / "old", folder / "old/k.txt"]
    for path in paths:
        os.chown(path, *other)
    was = [(p.stat().st_uid, p.stat().st_gid, p.stat().st_mode) for p in paths]
    with putback.start(folder, quiet=True) as run:
        put(folder / "temp", "agent")
        (folder / "temp").replace(folder / "plan.md")
        shutil.rmtree(folder / "old")
    assert folder.stat().st_gid != other[1]
    run.undo()
    assert [(p.stat().st_uid, p.stat().st_gid, p.stat().st_mode) for p in paths] == was


def test_a_change_of_the_same_size_and_time_is_seen(folder):
    path = folder / "todo.txt"
    st = path.stat()
    with putback.start(folder, quiet=True) as run:
        with open(path, "r+") as f:
            f.write("z")
        os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))
    assert kinds(run) == {("changed", "todo.txt")}


def test_only_changed_files_stay_saved(folder, home):
    with putback.start(folder, quiet=True):
        put(folder / "plan.md", "agent")
    place = next((home / "runs").iterdir())
    assert len([p for p in (place / "kept").rglob("*") if p.is_file()]) == 1
    assert sorted(p.name for p in place.iterdir()) == ["kept", "run.json"]


def older(run, days, **more):
    """As if this run had been made days ago."""
    past = {k: run._data[k] - days * 86_400_000_000_000 for k in ("started", "ended", "undone_at") if k in run._data}
    run._data.update(past, **more)
    run._write()


def test_old_runs_are_dropped(folder, monkeypatch):
    monkeypatch.setattr(_run, "KEEP_RUNS", 3)

    def another():
        with putback.start(folder, quiet=True) as run:
            put(folder / "plan.md", str(time.time_ns()))
        return run

    made = [another() for _ in range(6)]
    assert len(_run.saved()) == 6  # More than 3, but all from today.
    for run in made[:3]:
        older(run, 15)
    another()
    assert len(_run.saved()) == 4
    monkeypatch.setattr(_run, "KEEP_MOST", 4)
    another()
    assert len(_run.saved()) == 4
    monkeypatch.setattr(_run, "KEEP_BYTES", 1)
    another()
    assert len(_run.saved()) == 3
    for run in _run.saved():
        older(run, 1000)
    another()
    assert len(_run.saved()) == 3  # The newest 3 stay, however old they are.


def test_what_an_undo_took_away_stays_longer(folder, tmp_path, monkeypatch):
    """It can be the only copy, when a file was moved into the folder."""
    monkeypatch.setattr(_run, "KEEP_RUNS", 0)
    monkeypatch.setattr(_run, "KEEP_BYTES", 0)
    put(tmp_path / "photo.jpg", "the only copy")
    with putback.start(folder, quiet=True) as run:
        shutil.move(tmp_path / "photo.jpg", folder / "photo.jpg")
        monkeypatch.setattr(_run, "KEEP_RUNS", 1)
    run.undo()
    monkeypatch.setattr(_run, "KEEP_RUNS", 0)
    assert not (folder / "photo.jpg").exists()
    older(run, 29)
    with putback.start(folder, quiet=True):
        put(folder / "plan.md", "agent")
    assert putback.runs(folder)[-1].id == run.id
    run.redo()
    assert (folder / "photo.jpg").read_text() == "the only copy"
    with putback.start(folder, quiet=True):
        put(folder / "plan.md", "agent again")
    assert run.id not in [r.id for r in putback.runs(folder)]


def test_a_folder_has_one_name(folder, monkeypatch):
    """A Mac and Windows open Notes as NOTES too."""
    other = folder.parent / folder.name.upper()
    if not other.exists():
        pytest.skip("this disk tells the two apart")
    with putback.start(other, quiet=True):
        put(folder / "plan.md", "agent")
    assert putback.last().folder == folder
    putback.undo(folder=other)
    assert (folder / "plan.md").read_text() == "a\nb\nc\n"
    monkeypatch.chdir(folder.parent)  # Windows doesn't delete the folder that a program is in.
    with putback.start(other, quiet=True):
        shutil.rmtree(folder)
    putback.undo(folder=folder)
    assert (folder / "plan.md").read_text() == "a\nb\nc\n"


def test_the_runs_of_a_folder_that_was_renamed(folder, tmp_path, monkeypatch):
    before = picture(folder)
    with putback.start(folder, quiet=True) as first:
        (folder / "todo.txt").unlink()
    with putback.start(folder, quiet=True):
        put(folder / "plan.md", "agent")
    new = tmp_path / "elsewhere" / "journal"
    new.parent.mkdir()
    monkeypatch.chdir(tmp_path)
    folder.rename(new)
    with pytest.raises(PutbackError, match="is not there any more. If you moved it, say where it is now"):
        first.undo()
    assert not folder.exists()
    make(folder, {"plan.md": "of another project"})  # The old name is taken again, and has a run of its own.
    with putback.start(folder, quiet=True):
        put(folder / "plan.md", "agent")
    monkeypatch.chdir(new / "old")
    assert [r.folder for r in putback.runs()] == [new, new]
    assert [r.folder for r in putback.runs(folder)] == [folder]
    putback.undo(to=first.id)
    assert picture(new) == before
    putback.redo()
    assert not (new / "todo.txt").exists()
    assert (folder / "plan.md").read_text() == "agent"


def test_a_folder_that_is_not_known_to_be_the_same(folder, tmp_path, monkeypatch):
    """Copied to another disk, or a new folder that got the number of the old one on the disk."""
    before = picture(folder)
    with putback.start(folder, quiet=True) as run:
        (folder / "todo.txt").unlink()
    new = tmp_path / "copy"
    shutil.copytree(folder, new, symlinks=True)
    monkeypatch.chdir(new)
    shutil.rmtree(folder)
    monkeypatch.setattr(_files, "number", lambda path, real=_files.number: run._data["seen"]["ino"] if path == new else real(path))
    assert putback.last() is None
    with pytest.raises(PutbackError, match="no folder"):
        _run.undo(name=run.id, folder=tmp_path / "typo")
    asked = cli("undo", "--run", run.id, cwd=new)
    assert asked.returncode == 1
    assert "--folder FOLDER" in asked.stderr
    assert not folder.exists()
    assert "put back todo.txt in copy/" in cli("undo", "--run", run.id, "--folder", ".", cwd=new).stdout
    assert (new / "todo.txt").read_bytes() == before["todo.txt"][1]
    assert not folder.exists()
    with pytest.raises(PutbackError, match="that folder is still there"):
        _run.undo(name=run.id, folder=tmp_path)


def test_undo_says_what_it_put_back_and_what_it_took_away(folder):
    with putback.start(folder, quiet=True) as first:
        (folder / "todo.txt").unlink()
        put(folder / "new.txt", "agent")
    with putback.start(folder, quiet=True):
        put(folder / "new.txt", "more")
        put(folder / "other.txt", "agent")
    assert str(putback.undo()).splitlines()[0] == "putback  put back new.txt and took away other.txt in notes/"
    assert str(putback.redo()).splitlines()[0] == "putback  redid the changes to new.txt, other.txt in notes/"
    result = putback.undo(to=first.id)
    assert str(result).splitlines()[0] == "putback  put back todo.txt and took away other.txt, new.txt in notes/  (2 runs)"
    assert result.removed == ["other.txt", "new.txt"]
    putback.redo()
    assert str(putback.undo("other.txt")).splitlines()[0] == "putback  took away other.txt in notes/"


def test_force_makes_a_folder_again(folder, monkeypatch):
    with putback.start(folder, quiet=True) as run:
        (folder / "todo.txt").unlink()
    monkeypatch.chdir(folder.parent)
    shutil.rmtree(folder)
    run.undo(force=True)
    assert [p.name for p in folder.iterdir()] == ["todo.txt"]


# Two at the same moment


def test_two_undos_at_the_same_moment(folder):
    """Such as those of an agent that runs its commands side by side."""
    before = picture(folder)
    with putback.start(folder, quiet=True) as run:
        put(folder / "plan.md", "agent")
        (folder / "todo.txt").unlink()
    after = picture(folder)
    other = _run.find(folder)
    other = _run.Run(other._place, json.loads((other._place / "run.json").read_text()))  # The way another program has read it.
    done = []
    with _run.alone(run.folder):
        waits = threading.Thread(target=lambda: done.append(other.undo("plan.md").done))
        waits.start()
        run.undo("todo.txt")
        waits.join(0.3)
        assert not done
    waits.join()
    assert done == [["plan.md"]]
    assert picture(folder) == before
    putback.redo("plan.md")
    putback.last().redo()
    assert picture(folder) == after


def test_another_command_that_takes_too_long(folder, tmp_path, monkeypatch):
    monkeypatch.setattr(_run, "_PATIENCE", 0.05)
    with putback.start(folder, quiet=True) as run:
        (folder / "todo.txt").unlink()
    said = []

    def undo():
        with pytest.raises(PutbackError, match="still busy") as told:
            run.undo()
        said.append(told)

    with _run.alone(run.folder):
        other = threading.Thread(target=undo)
        other.start()
        other.join()
    assert said
    assert not (folder / "todo.txt").exists()


def test_a_folder_and_one_inside_it_wait_for_each_other(folder, monkeypatch):
    monkeypatch.setattr(_run, "_PATIENCE", 0.2)
    busy = []

    def enter(one):
        try:
            with _run.alone(one):
                busy.append(False)
        except PutbackError:
            busy.append(True)

    root = _files.true_path(folder)
    enter(root)
    for held, wanted in ((root, root / "old"), (root / "old", root), (root / "old", root / "other"), (root / "old", root / "old" / "k")):
        with _run.alone(held):
            other = threading.Thread(target=enter, args=(wanted,))
            other.start()
            other.join()
    assert busy == [False, True, True, False, True]


def test_a_run_that_was_deleted_since(folder):
    with putback.start(folder, quiet=True) as run:
        (folder / "todo.txt").unlink()
    shutil.rmtree(run._place)
    with pytest.raises(PutbackError, match="isn't saved any more"):
        run.undo()


def test_the_disk_is_full(folder, monkeypatch):
    before = picture(folder)
    with putback.start(folder, quiet=True):
        (folder / "todo.txt").unlink()

    def full(*given, **more):
        raise OSError(errno.ENOSPC, "No space left on device")

    with monkeypatch.context() as patch:
        patch.setattr(_run.json, "dump", full)
        with pytest.raises(PutbackError, match="is full, so putback can't keep its records"):
            putback.undo()
        assert not list(_run.home().rglob("*.part"))
    putback.undo()
    assert picture(folder) == before


def test_find_the_run_for_a_folder(folder, tmp_path, monkeypatch):
    other = tmp_path / "work" / "other"
    make(other, {"a.txt": "1"})
    with putback.start(folder, quiet=True) as run:
        put(folder / "plan.md", "agent")
    monkeypatch.chdir(folder / "old")
    assert putback.last().id == run.id
    monkeypatch.chdir(other)
    assert putback.last() is None
    with pytest.raises(PutbackError, match="There is no undo point for other/ yet"):
        putback.undo()
    assert putback.last(folder).id == run.id


def test_a_move_onto_a_name_that_differs_only_in_case(folder):
    """Taking back A.txt means taking away a.txt, which is where todo.txt went."""
    put(folder / "A.txt", "old")
    start = picture(folder)
    with putback.start(folder, quiet=True) as run:
        (folder / "A.txt").unlink()
        (folder / "todo.txt").rename(folder / "a.txt")
    end = picture(folder)
    run.undo("A.txt")
    if not _files.look(folder, "a.txt") or (folder / "todo.txt").exists():  # Many disks take the two for one name.
        assert picture(folder) == start
        run.redo("A.txt")
    else:
        run.undo("a.txt")
        assert picture(folder) == start
        run.redo()
    assert picture(folder) == end


# Random damage: whatever happens inside the folder, undo gives back exactly what was there.

NAMES = ["a", "A", "b.txt", "B.txt", "C.md", "d e", "\u00e9t\u00e9", "e\u0301te\u0301", "f"]


def damage(root, rng, steps):
    for _ in range(steps):
        inside = [p for p in root.rglob("*") if not p.is_symlink()]
        folders = [root, *(p for p in inside if p.is_dir())]
        files = [p for p in inside if p.is_file()]
        spot = rng.choice(folders) / rng.choice(NAMES)
        action = rng.randrange(9 if UNIX else 6)
        try:
            if action == 0:
                spot.write_bytes(rng.randbytes(rng.randrange(0, 40)))
            elif action == 1:
                spot.mkdir()
            elif action == 2 and files:
                rng.choice(files).unlink()
            elif action == 3 and len(folders) > 1:
                shutil.rmtree(rng.choice(folders[1:]))
            elif action == 4 and inside:
                rng.choice(inside).rename(spot)
            elif action == 5 and files:
                with open(rng.choice(files), "ab") as f:
                    f.write(b"more")
            elif action == 6:
                spot.symlink_to(rng.choice(["a", "nowhere", str(root), ".."]))
            elif action == 7 and files:
                rng.choice(files).chmod(rng.choice([0o600, 0o644, 0o755, 0o400]))
            elif action == 8 and len(folders) > 1:
                rng.choice(folders[1:]).chmod(rng.choice([0o700, 0o755, 0o500]))
        except OSError:
            pass


def loosen(root):
    for path in [root, *root.rglob("*")]:
        if not path.is_symlink() and path.is_dir():
            path.chmod(0o755)


@pytest.mark.parametrize("seed", range(150))
def test_random_damage(tmp_path, seed):
    rng = random.Random(seed)
    root = tmp_path / "w"
    root.mkdir()
    damage(root, rng, 25)
    before = picture(root)
    try:
        with putback.start(root, quiet=True) as run:
            damage(root, rng, 25)
        after = picture(root)
        assert not run.undo().left_alone
        assert picture(root) == before
        assert not run.redo().left_alone
        assert picture(root) == after
        for change in rng.sample(run.changes, len(run.changes)):
            assert not run.undo(change.path).left_alone  # One at a time, in any order.
        assert picture(root) == before
        for change in rng.sample(run.changes, len(run.changes)):
            if change.path in run._data["undone"]:
                assert not run.redo(change.path).left_alone
        assert picture(root) == after
        for change in rng.sample(run.changes, len(run.changes) // 2):
            run.undo(change.path)  # Some by themselves, then the rest.
        assert not run.undo().left_alone
        assert picture(root) == before
    finally:
        loosen(root)


@pytest.mark.parametrize("seed", range(40))
def test_undo_cut_off_anywhere_can_be_run_again(tmp_path, monkeypatch, seed):
    """Stop an undo dead at a random step. Running it again finishes the job, and redo still has everything."""
    rng = random.Random(1000 + seed)
    root = tmp_path / "w"
    root.mkdir()
    damage(root, rng, 20)
    before = picture(root)
    try:
        with putback.start(root, quiet=True) as run:
            damage(root, rng, 20)
        after = picture(root)
        steps = [rng.randrange(1, 30)]

        class Dead(BaseException):
            pass

        def deadly(real):
            def step(*args, **kwargs):
                steps[0] -= 1
                if steps[0] <= 0:  # Nothing runs after this, not even tidying up, as when a program is killed.
                    raise Dead
                return real(*args, **kwargs)

            return step

        with monkeypatch.context() as m:
            for name in ("replace", "unlink", "rmdir", "mkdir", "chmod", "symlink"):
                m.setattr(_files.os, name, deadly(getattr(os, name)))
            with contextlib.suppress(Dead):
                run.undo()
        again = putback.last(root)
        assert not again.undo().left_alone
        assert picture(root) == before
        steps[0] = rng.randrange(1, 30)
        with monkeypatch.context() as m:
            for name in ("replace", "unlink", "rmdir", "mkdir", "chmod", "symlink"):
                m.setattr(_files.os, name, deadly(getattr(os, name)))
            with contextlib.suppress(Dead):
                again.redo()
        again = putback.last(root)
        assert not again.redo().left_alone
        assert picture(root) == after
    finally:
        loosen(root)


# The command


def cli(*args, cwd, **kwargs):
    return subprocess.run([sys.executable, "-m", "putback", *args], cwd=cwd, capture_output=True, text=True, check=False, encoding="utf-8", **kwargs)


def test_the_command(folder):
    script = "import os; open('plan.md','w').write('agent\\n'); os.remove('todo.txt'); raise SystemExit(7)"
    done = cli("run", "--", sys.executable, "-c", script, cwd=folder)
    assert done.returncode == 7
    assert "2 changes in notes/" in done.stderr
    assert "deleted   todo.txt" in cli(cwd=folder).stdout
    assert "+agent" in cli("diff", "plan.md", cwd=folder).stdout
    assert cli("undo", "todo.txt", cwd=folder).returncode == 0
    assert (folder / "todo.txt").exists()
    put(folder / "plan.md", "mine")
    left = cli("undo", cwd=folder)
    assert left.returncode == 1
    assert "changed after the run" in left.stdout
    assert cli("undo", "--force", cwd=folder).returncode == 0
    assert (folder / "plan.md").read_text() == "a\nb\nc\n"
    assert "undone" in cli("list", cwd=folder).stdout
    assert "Deleted 1 saved run" in cli("forget", cwd=folder).stdout
    assert "There is no undo point for notes/ yet" in cli("undo", cwd=folder).stderr


def test_the_command_undoes_a_failure(folder):
    script = "open('plan.md','w').write('agent'); raise SystemExit(1)"
    assert cli("run", "--undo-on-error", "--", sys.executable, "-c", script, cwd=folder).returncode == 1
    assert (folder / "plan.md").read_text() == "a\nb\nc\n"


def test_the_command_protects_files(folder):
    script = "open('plan.md','w').write('agent'); open('todo.txt','w').write('agent')"
    done = cli("run", "--protect", "plan.md", "--", sys.executable, "-c", script, cwd=folder)
    assert "Put back, because it is protected: plan.md" in done.stderr
    assert (folder / "plan.md").read_text() == "a\nb\nc\n"
    assert (folder / "todo.txt").read_text() == "agent"


def test_command_mistakes(folder):
    assert "Say what to run" in cli("run", cwd=folder).stderr
    assert "no command called nope-nope" in cli("run", "--", "nope-nope", cwd=folder).stderr
    assert "no saved run zzz" in cli("undo", "--run", "zzz", cwd=folder).stderr


def test_the_saved_file_is_plain_data(folder, home):
    with putback.start(folder, quiet=True):
        make(folder, {"\u00fcber/\u65e5\u672c.txt": "agent"})
    data = json.loads(next((home / "runs").iterdir()).joinpath("run.json").read_text())
    assert "\u00fcber/\u65e5\u672c.txt" in data["changes"]


# On a Mac and on Windows, readme.md and README.md are the same file.


def test_only_the_case_of_a_name_changed(folder):
    before = picture(folder)
    with putback.start(folder, quiet=True) as run:
        (folder / "plan.md").rename(folder / "PLAN.md")
        (folder / "old").rename(folder / "Old")
        (folder / "todo.txt").rename(folder / "TODO.txt")
        put(folder / "TODO.txt", "agent")
    after = picture(folder)
    assert not run.undo().left_alone
    assert picture(folder) == before
    assert not run.redo().left_alone
    assert picture(folder) == after
    for name in ("Old/k.txt", "plan.md", "todo.txt"):
        assert not run.undo(name).left_alone
    assert picture(folder) == before


def test_your_later_file_with_the_same_name_in_another_case_stays(folder):
    with putback.start(folder, quiet=True) as run:
        (folder / "plan.md").unlink()
    put(folder / "PLAN.md", "mine")
    result = run.undo()
    assert (folder / "PLAN.md").read_text() == "mine"
    if (folder / "plan.md").read_text() == "mine":  # The disk doesn't tell the two names apart.
        assert result.left_alone == {"plan.md": "another file has that name now"}
