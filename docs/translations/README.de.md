Das [englische README](../../README.md) ist die Quelle der Wahrheit.

## Schnellstart (2 Minuten, ohne Data Warehouse)

Neu bei Gulliver? Beginne mit dem [Schritt-für-Schritt-Tutorial](../../docs/tutorial.md) auf der Demo-Datenbank (inspect → preflight → lint → fix → rehearse → run → receipt).

```bash
pip install gulliver-mcp
gulliver demo                       # legt gulliver_demo.duckdb mit 5 Mio. Events an
export GULLIVER_DSN=gulliver_demo.duckdb

gulliver inspect
gulliver preflight "select country, count(*) from events e join users u on e.user_id = u.user_id group by 1"
gulliver lint "select * from events e, users u"           # GV003: Join ohne Bedingung -> blockiert
gulliver preflight "select * from read_csv('/etc/passwd')" # GS004: Datei außerhalb der erlaubten Ordner -> blockiert
gulliver rehearse "select a.event_id, b.event_id from events a join events b on a.user_id = b.user_id"
```

Der letzte Befehl zeigt den typischen Fehler eines Agenten: einen Self-Join über einen nicht eindeutigen Schlüssel. Die Probe sagt das volle Ergebnis voraus (etwa 255 Millionen Zeilen aus einer Tabelle mit 5 Millionen Zeilen) und warnt dich, bevor du den Befehl ausführst, dass die Abfrage die Zeilen vervielfacht.

Die Ausgabe unten ist ein Beispiel; Zeiten und gezeigte Spalten können abweichen.

```
| Sample | Runtime  | Output rows |
|--------|----------|-------------|
| 1%     | 0.4955s  | 2,538,840   |
| 3%     | 1.2153s  | 7,625,948   |
| 10%    | 4.0825s  | 25,531,916  |

Prediction for 100%: output rows 256,655,285 (range 179,658,700 - 384,982,928), confidence high
Warning: the query multiplies rows: about 256,655,285 output rows from at most 5,000,000 input rows per table (51x)
```

Beim echten vollständigen Lauf kommen 254.966.150 Zeilen zurück.

Mit `--json` liefert jeder Befehl maschinenlesbare Ausgabe. Exit-Codes: `0` ok, `1` Fehler, `2` blockiert, `3` Probe oder Freigabe nötig, `4` eine Prüfung ist fehlgeschlagen (eine Datenprüfung oder eine Falle, die `verify-answer` gemessen hat). So funktioniert Gulliver auch als CI-Prüfung.

## MCP-Server installieren

Gulliver ist ein MCP-Server (stdio oder Streamable HTTP), veröffentlicht auf [PyPI](https://pypi.org/project/gulliver-mcp/) und [npm](https://www.npmjs.com/package/gulliver-mcp). Starte ihn mit [uv](https://docs.astral.sh/uv/) oder über npx (das im Hintergrund uv nutzt):

```bash
uvx gulliver-mcp --dsn path/to/warehouse.duckdb
npx -y gulliver-mcp --dsn path/to/warehouse.duckdb
```

Mit `--dsn` zeigst du auf eine Datenbank, mit `--config` auf eine [`gulliver.toml`](../../README.md#configuration) mit Verbindungen und Budgets. Noch kein Warehouse? Starte `gulliver demo` und nimm `gulliver_demo.duckdb`.

### Claude Code

```bash
claude mcp add gulliver -- uvx gulliver-mcp --dsn /abs/path/data.duckdb
```

Du kannst Gulliver auch als Plugin installieren. Es fügt den MCP-Server und einen Skill mit dem Probe-Workflow hinzu:

```
/plugin marketplace add laaielichter/gulliver
/plugin install gulliver@gulliver
```
