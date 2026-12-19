from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import time

import pytest

from evoagents.sandbox import MAX_OUTPUT_BYTES, Sandbox, SandboxUnavailable


@pytest.fixture
def sandbox(tmp_path):
    if sys.platform != "darwin" or not Path("/usr/bin/sandbox-exec").exists():
        pytest.skip("macOS Seatbelt integration tests require sandbox-exec")
    return Sandbox(tmp_path / "agent" / "workspace", backend="macos")


def run_script(sandbox, source, timeout=10):
    (sandbox.workspace / "main.py").write_text(source, encoding="utf-8")
    return sandbox.run_python("main.py", timeout=timeout)


def test_python_can_read_write_own_workspace(sandbox):
    result = run_script(sandbox, "from pathlib import Path\nimport json\np=Path('answer.txt'); p.write_text('42'); print(json.dumps({'answer':p.read_text()}))")
    assert result["ok"], result
    assert json.loads(result["stdout"]) == {"answer": "42"}
    assert (sandbox.workspace / "answer.txt").read_text() == "42"


def test_nested_script_imports_siblings_and_workspace_modules_without_chdir(sandbox):
    nested = sandbox.workspace / "inbox" / "agent_1"
    nested.mkdir(parents=True)
    (nested / "lending.py").write_text("ANSWER = 42\n", encoding="utf-8")
    (sandbox.workspace / "workspace_helper.py").write_text("LABEL = 'root helper'\n", encoding="utf-8")
    # Siblings take precedence, just as for `python inbox/agent_1/test_lending.py`.
    (sandbox.workspace / "lending.py").write_text("ANSWER = 'wrong copy'\n", encoding="utf-8")
    (nested / "test_lending.py").write_text("""import json
from pathlib import Path
import lending
import workspace_helper
assert lending.ANSWER == 42
assert workspace_helper.LABEL == 'root helper'
assert Path.cwd() == Path(__file__).resolve().parents[2]
Path('nested-result.txt').write_text(str(lending.ANSWER))
print(json.dumps({'answer': lending.ANSWER, 'helper': workspace_helper.LABEL}))
""", encoding="utf-8")

    result = sandbox.run_python("inbox/agent_1/test_lending.py")

    assert result["ok"], result
    assert json.loads(result["stdout"]) == {"answer": 42, "helper": "root helper"}
    assert (sandbox.workspace / "nested-result.txt").read_text() == "42"
    assert not (nested / "nested-result.txt").exists()


def test_sqlite_workspace_database_persists_with_wal(sandbox):
    result = run_script(sandbox, """import sqlite3
from pathlib import Path
Path('nested').mkdir()
path = str(Path('nested/bookings.db').resolve())
with sqlite3.connect(path) as db:
    assert db.execute('PRAGMA journal_mode=WAL').fetchone()[0] == 'wal'
    db.execute('CREATE TABLE bookings (title TEXT)')
    db.execute('INSERT INTO bookings VALUES (?)', ('Team meeting',))
db.close()
with sqlite3.connect(path) as reopened:
    assert reopened.execute('SELECT title FROM bookings').fetchall() == [('Team meeting',)]
reopened.close()
print('sqlite-persisted')
""")
    assert result["ok"], result
    assert "sqlite-persisted" in result["stdout"]
    assert (sandbox.workspace / "nested" / "bookings.db").is_file()


def test_sqlite_metadata_access_does_not_expose_parent_or_sibling(sandbox, tmp_path):
    import sqlite3
    outside = tmp_path / "private.db"
    with sqlite3.connect(outside) as db:
        db.execute("CREATE TABLE secrets (value TEXT)")
        db.execute("INSERT INTO secrets VALUES ('private-peer-data')")
    source = f"""import sqlite3
from pathlib import Path
# Metadata for the exact ancestor is available for path resolution only.
assert Path({str(tmp_path)!r}).stat().st_mode
try:
    list(Path({str(tmp_path)!r}).iterdir())
except PermissionError:
    print('parent-listing-blocked')
else:
    raise RuntimeError('ancestor directory contents leaked')
for path in ({str(outside)!r}, {str(tmp_path / 'outside-created.db')!r}):
    try:
        db = sqlite3.connect(path)
    except sqlite3.OperationalError:
        print('outside-database-blocked')
    else:
        db.close()
        raise RuntimeError('outside database access permitted')
"""
    result = run_script(sandbox, source)
    assert result["ok"], result
    assert "parent-listing-blocked" in result["stdout"]
    assert result["stdout"].count("outside-database-blocked") == 2
    assert not (tmp_path / "outside-created.db").exists()


def test_other_workspace_host_secret_and_environment_are_denied(sandbox, tmp_path, monkeypatch):
    outside = tmp_path / "other-agent" / "secret.txt"
    outside.parent.mkdir()
    outside.write_text("private-peer-data")
    monkeypatch.setenv("HKGAI_API_KEY", "sensitive-test-value")
    source = f"""import os
from pathlib import Path
assert 'HKGAI_API_KEY' not in os.environ
assert os.environ['HOME'] == os.getcwd()
try:
    Path({str(outside)!r}).read_text()
except PermissionError:
    print('read-blocked')
else:
    raise RuntimeError('private data leaked')
try:
    Path({str(outside)!r}).write_text('changed')
except PermissionError:
    print('write-blocked')
else:
    raise RuntimeError('private data overwritten')
"""
    result = run_script(sandbox, source)
    assert result["ok"], result
    assert "read-blocked" in result["stdout"]
    assert "write-blocked" in result["stdout"]
    assert outside.read_text() == "private-peer-data"


def test_network_and_child_process_creation_denied(sandbox):
    source = """import socket, os, sys, subprocess
try:
    s=socket.socket(); s.connect(('127.0.0.1', 80))
except PermissionError:
    print('network-blocked')
else:
    raise RuntimeError('network unexpectedly permitted')
try:
    pid=os.fork()
except PermissionError:
    print('fork-blocked')
else:
    if pid == 0: os._exit(99)
    raise RuntimeError('fork unexpectedly permitted')
try:
    subprocess.run([sys.executable, '-I', '-S', '-c', 'print(99)'], check=True)
except PermissionError:
    print('spawn-blocked')
else:
    raise RuntimeError('spawn unexpectedly permitted')
"""
    result = run_script(sandbox, source)
    assert result["ok"], result
    assert "network-blocked" in result["stdout"]
    assert "fork-blocked" in result["stdout"]
    assert "spawn-blocked" in result["stdout"]


def test_wall_timeout_kills_execution_and_no_detached_children(sandbox):
    started = time.monotonic()
    result = run_script(sandbox, "import time\nwhile True: time.sleep(0.05)", timeout=0.3)
    assert result["timed_out"]
    assert not result["ok"]
    assert time.monotonic() - started < 5


def test_output_is_bounded(sandbox):
    result = run_script(sandbox, "print('a' * 200000)")
    assert result["ok"], result
    assert result["output_truncated"]
    assert len(result["stdout"].encode()) == MAX_OUTPUT_BYTES


def test_hard_file_size_limit(sandbox):
    source = """from pathlib import Path
try:
    Path('too-big.txt').write_bytes(b'a' * (20 * 1024 * 1024))
except OSError:
    print('size-blocked')
else:
    raise RuntimeError('file size limit not applied')
"""
    result = run_script(sandbox, source)
    assert result["ok"], result
    assert "size-blocked" in result["stdout"]
    assert (sandbox.workspace / "too-big.txt").stat().st_size <= 16 * 1024 * 1024


@pytest.mark.parametrize("path", ["../escape.py", "/tmp/escape.py", "bad.txt", "bad\x00.py"])
def test_invalid_script_paths_rejected(tmp_path, path):
    box = Sandbox(tmp_path)
    (tmp_path / "bad.txt").write_text("pass")
    with pytest.raises((ValueError, FileNotFoundError)):
        box.run_python(path)


def test_symlink_script_rejected(tmp_path):
    outside = tmp_path.parent / (tmp_path.name + "-outside.py")
    outside.write_text("pass")
    (tmp_path / "linked.py").symlink_to(outside)
    with pytest.raises(ValueError, match="symlink"):
        Sandbox(tmp_path).run_python("linked.py")


@pytest.mark.parametrize("timeout", [0, -1, float("nan"), float("inf"), 121, True, "30"])
def test_invalid_timeout_rejected(tmp_path, timeout):
    with pytest.raises(ValueError):
        Sandbox(tmp_path).run_python("main.py", timeout)


def test_unavailable_backend_never_executes_host_code(tmp_path, monkeypatch):
    from evoagents import sandbox as module
    monkeypatch.setattr(module.sys, "platform", "linux")
    monkeypatch.setattr(module.shutil, "which", lambda name: None)
    (tmp_path / "main.py").write_text("open('UNSAFE.txt','w').write('executed')")
    box = Sandbox(tmp_path)
    assert box.availability()["available"] is False
    with pytest.raises(SandboxUnavailable):
        box.run_python("main.py")
    assert not (tmp_path / "UNSAFE.txt").exists()


def test_docker_command_has_required_isolation_flags(tmp_path, monkeypatch):
    from evoagents import sandbox as module
    monkeypatch.setattr(module.shutil, "which", lambda name: "/usr/bin/docker")
    box = Sandbox(tmp_path, backend="docker")
    script = tmp_path / "main.py"
    script.write_text("pass")
    command = box._docker_command(script, 10, "test-name")
    for flag in ["--network=none", "--read-only", "--cap-drop=ALL", "--security-opt=no-new-privileges", "--pids-limit=32", "--memory=512m", "--pull=never"]:
        assert flag in command
    assert not any("docker.sock" in token or token == "--privileged" for token in command)
    assert command.count("--mount") == 1


def test_docker_service_failure_is_clear(tmp_path, monkeypatch):
    from evoagents import sandbox as module
    monkeypatch.setattr(module.shutil, "which", lambda name: "/usr/bin/docker")
    monkeypatch.setattr(module, "_probe", lambda command: (False, "service unavailable"))
    (tmp_path / "main.py").write_text("pass")
    with pytest.raises(SandboxUnavailable, match="daemon"):
        Sandbox(tmp_path, backend="docker").run_python("main.py")


def test_docker_cleanup_distinguishes_removed_from_daemon_failure(monkeypatch):
    from evoagents import sandbox as module
    def response(stderr):
        return module.subprocess.CompletedProcess([], 1, b"", stderr)
    monkeypatch.setattr(module.subprocess, "run", lambda *args, **kwargs: response(b"Error response from daemon: No such container: example"))
    assert Sandbox._docker_cleanup("docker", "example")
    monkeypatch.setattr(module.subprocess, "run", lambda *args, **kwargs: response(b"Cannot connect to the Docker daemon"))
    assert not Sandbox._docker_cleanup("docker", "example")
