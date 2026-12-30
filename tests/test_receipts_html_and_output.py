"""`run -o` and `receipt --format html` give what they promise, on screen and in the file."""

from gulliver.cli import main


def test_run_output_writes_the_receipt(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    assert main(["--dsn", ":memory:", "run", "select 1 as a", "-o", "run.md"]) == 0
    assert (tmp_path / "run.md").read_text(encoding="utf-8").startswith("# Gulliver receipt")
    capsys.readouterr()


def test_receipt_html_prints_the_page(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    main(["--dsn", ":memory:", "run", "select '<b>' as a"])
    capsys.readouterr()
    assert main(["receipt", "latest", "--format", "html"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("<!DOCTYPE html>") and "&lt;b&gt;" in out
