"""Unreadable `-f/--file` paths must give a clean status:error, never a traceback (issue #250)."""

import io
import json
import os
import subprocess
import sys
import threading

import pytest

from gulliver.cli import main


@pytest.mark.parametrize("command", ["lint", "preflight", "translate", "incremental", "fix"])
@pytest.mark.parametrize("as_json", [True, False])
def test_missing_sql_file_reports_error(command, as_json, state, capsys):
    args = [command, "-f", "models/does_not_exist.sql"]
    if command == "translate":
        args += ["--to", "bigquery"]
    if as_json:
        args.append("--json")

    assert main(args) == 1
    out = capsys.readouterr()
    if as_json:
        data = json.loads(out.out)
        assert data["status"] == "error"
        assert "models/does_not_exist.sql" in data["error"]
        assert data["next_step"] == "Check the arguments."
    else:
        assert "models/does_not_exist.sql" in out.out
    assert "Traceback" not in out.err


@pytest.mark.parametrize("as_json", [True, False])
def test_sql_file_path_is_a_folder_reports_error(as_json, state, capsys, tmp_path):
    folder = tmp_path / "models"
    folder.mkdir()
    args = ["lint", "-f", str(folder)]
    if as_json:
        args.append("--json")

    assert main(args) == 1
    out = capsys.readouterr()
    if as_json:
        data = json.loads(out.out)
        assert data["status"] == "error"
        assert str(folder) in data["error"]
    else:
        assert str(folder) in out.out
    assert "Traceback" not in out.err


def test_unreadable_sql_file_reports_error_on_os_error(state, capsys, tmp_path, monkeypatch):
    """A path that exists but cannot be read (e.g. PermissionError on Windows)
    must also become a clean status:error. Force OSError so this is platform
    independent and does not depend on running as a non-root user."""
    sql = tmp_path / "blocked.sql"
    sql.write_text("select 1", encoding="utf-8")
    from pathlib import Path

    real_read_text = Path.read_text

    def deny_read(self, *a, **kw):
        if self == sql:
            raise PermissionError(13, "Permission denied", str(self))
        return real_read_text(self, *a, **kw)

    monkeypatch.setattr(Path, "read_text", deny_read)
    assert main(["lint", "-f", str(sql), "--json"]) == 1
    captured = capsys.readouterr()
    data = json.loads(captured.out)
    assert data["status"] == "error"
    assert str(sql) in data["error"]
    assert "Traceback" not in captured.err


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="no named pipes on Windows")
def test_a_pipe_can_still_be_read(state, capsys, tmp_path):
    """`-f <(generate-sql)` gives a pipe, which exists but is not a regular file."""
    pipe = tmp_path / "pipe.sql"
    os.mkfifo(pipe)
    writer = threading.Thread(target=lambda: pipe.write_text("select 1 as one", encoding="utf-8"))
    writer.start()
    assert main(["translate", "-f", str(pipe), "--to", "bigquery", "--json"]) == 0
    writer.join()
    assert json.loads(capsys.readouterr().out)["sql"].lower().split() == ["select", "1", "as", "one"]


@pytest.mark.parametrize("command", ["lint", "preflight", "fix", "run"])
@pytest.mark.parametrize("file_flag", ["-f", "--file"])
def test_sql_file_dash_matches_positional_stdin(command, file_flag, state, monkeypatch):
    def invoke(args, name):
        monkeypatch.setenv("GULLIVER_HOME", str(state / name))
        result = subprocess.run(
            [sys.executable, "-m", "gulliver.cli", command, "--json", *args],
            input="select 1 as one\n", capture_output=True, text=True, check=False, timeout=30,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        data = json.loads(result.stdout)
        data.pop("receipt_id", None)
        data.pop("created_at", None)
        if "actual" in data:
            data["actual"].pop("runtime_s", None)
        return data

    expected = invoke(["-"], "positional")
    assert expected["status"] == "ok"
    assert invoke([file_flag, "-"], "file") == expected


@pytest.mark.parametrize("sql_args", [["-"], ["-f", "-"], ["--file", "-"]])
def test_explicit_stdin_without_pipe_reports_error(sql_args, state, capsys, monkeypatch):
    class Terminal(io.StringIO):
        def isatty(self):
            return True

        def read(self, *args):
            pytest.fail("must not read from a terminal")

    monkeypatch.setattr(sys, "stdin", Terminal())
    assert main(["lint", "--json", *sql_args]) == 1
    data = json.loads(capsys.readouterr().out)
    assert data["status"] == "error"
    assert "stdin" in data["error"]
    assert "pipe" in data["error"].lower()


@pytest.mark.parametrize("command", ["lint", "preflight", "fix", "run"])
def test_file_help_documents_stdin(command, capsys):
    with pytest.raises(SystemExit) as exc:
        main([command, "--help"])
    assert exc.value.code == 0
    help_text = capsys.readouterr().out
    file_help = help_text.split("--file FILE", 1)[1].split("\n  -", 1)[0]
    assert "stdin" in file_help
