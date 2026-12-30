La [versión en inglés](../../README.md) es la que manda.

## Inicio rápido (2 minutos, sin almacén de datos)

¿Primera vez con Gulliver? Prueba el [tutorial paso a paso](../../docs/tutorial.md) en la base de datos de demostración (inspect → preflight → lint → fix → rehearse → run → receipt).

```bash
pip install gulliver-mcp
gulliver demo                       # crea gulliver_demo.duckdb con 5 millones de eventos
export GULLIVER_DSN=gulliver_demo.duckdb

gulliver inspect
gulliver preflight "select country, count(*) from events e join users u on e.user_id = u.user_id group by 1"
gulliver lint "select * from events e, users u"           # GV003: unión sin condición -> bloqueado
gulliver preflight "select * from read_csv('/etc/passwd')" # GS004: un archivo fuera de las carpetas permitidas -> bloqueado
gulliver rehearse "select a.event_id, b.event_id from events a join events b on a.user_id = b.user_id"
```

El último comando es el error clásico de un agente: una autoconexión sobre una clave que no es única. El ensayo predice el resultado completo (unos 255 millones de filas de una tabla de 5 millones) y avisa de que la consulta multiplica filas antes de que la ejecutes.

El resultado de abajo es de ejemplo; los tiempos y las columnas mostradas pueden variar.

```
| Sample | Runtime  | Output rows |
|--------|----------|-------------|
| 1%     | 0.4955s  | 2,538,840   |
| 3%     | 1.2153s  | 7,625,948   |
| 10%    | 4.0825s  | 25,531,916  |

Prediction for 100%: output rows 256,655,285 (range 179,658,700 - 384,982,928), confidence high
Warning: the query multiplies rows: about 256,655,285 output rows from at most 5,000,000 input rows per table (51x)
```

La ejecución completa real devuelve 254 966 150 filas.

Añade `--json` a cualquier comando para un resultado legible por máquinas. Códigos de salida: `0` correcto, `1` error, `2` bloqueado, `3` necesita ensayo o aprobación, `4` una comprobación falló (ya sea una comprobación de datos o un problema que `verify-answer` midió), así que también sirve como comprobación en CI.

## Instalar el servidor MCP

Gulliver es un servidor MCP (stdio o Streamable HTTP), publicado en [PyPI](https://pypi.org/project/gulliver-mcp/) y [npm](https://www.npmjs.com/package/gulliver-mcp). Ejecútalo con [uv](https://docs.astral.sh/uv/) o con npx (que usa uv por debajo):

```bash
uvx gulliver-mcp --dsn path/to/warehouse.duckdb
npx -y gulliver-mcp --dsn path/to/warehouse.duckdb
```

Apunta a una base de datos con `--dsn`, o a un [`gulliver.toml`](../../README.md#configuration) con conexiones y presupuestos (`--config`). ¿Aún no tienes un almacén? Ejecuta `gulliver demo` y usa `gulliver_demo.duckdb`.

### Claude Code

```bash
claude mcp add gulliver -- uvx gulliver-mcp --dsn /abs/path/data.duckdb
```

También puedes instalar Gulliver como plugin. Añade el servidor MCP y una habilidad con el flujo de ensayo:

```
/plugin marketplace add laaielichter/gulliver
/plugin install gulliver@gulliver
```
