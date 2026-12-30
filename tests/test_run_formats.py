"""gulliver run: preview output as CSV or JSON lines."""

from __future__ import annotations

import csv
import io
import json

import duckdb

from gulliver.cli import main


def test_run_csv_and_jsonl_handle_null_comma_quote(demo_db, state, capsys):
    sql = "select null as a, 'x,y' as b, 'he said \"hi\"' as c"
    assert main(["--dsn", demo_db, "run", sql, "--format", "csv"]) == 0
    out = capsys.readouterr()
    rows = list(csv.reader(io.StringIO(out.out)))
    assert rows[0] == ["a", "b", "c"]
    assert rows[1] == ["", "x,y", 'he said "hi"']
    assert out.err.startswith("receipt: ")

    assert main(["--dsn", demo_db, "run", sql, "--format", "jsonl"]) == 0
    out = capsys.readouterr()
    data = json.loads(out.out.strip())
    assert data == {"a": None, "b": "x,y", "c": 'he said "hi"'}
    assert out.err.startswith("receipt: ")


def test_run_csv_writes_file_and_masks_secrets(tmp_path, state, capsys):
    db = tmp_path / "people.duckdb"
    with duckdb.connect(str(db)) as con:
        con.execute("create table people (id integer, password varchar)")
        con.execute("insert into people values (1, 'hunter2'), (2, 'pw2')")
    outfile = tmp_path / "preview.csv"
    assert main(["--dsn", str(db), "run", "select * from people where id = 1",
                 "--format", "csv", "-o", str(outfile)]) == 0
    text = outfile.read_text(encoding="utf-8")
    assert "hunter2" not in text and "[masked:password]" in text
    assert "password" in text.splitlines()[0]
    out = capsys.readouterr()
    assert out.out == "" and out.err.startswith("receipt: ")


def test_run_csv_output_folder_is_a_clear_error(demo_db, state, tmp_path, capsys):
    folder = tmp_path / "out"
    folder.mkdir()
    assert main(["--dsn", demo_db, "run", "select 1 as a", "--format", "csv", "-o", str(folder)]) == 1
    out = capsys.readouterr()
    assert "could not write the output file" in out.out and "folder" in out.out
