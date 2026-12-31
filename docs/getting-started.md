# Your first recovered workflow

For Python developers with small local data pipelines. Start in an empty folder on a local
disk with Python 3.11 or newer and Git on your PATH. No containers, cloud accounts, or
API keys are required. Use the same terminal throughout.

## 1. Install

```sh
python -m venv .venv
```

**macOS/Linux**

```sh
source .venv/bin/activate
python -m pip install git+https://github.com/Sanjays2402/retrace.git
retrace --version
```

**Windows PowerShell**

You can use the virtual environment directly, even if your execution policy blocks
`.\.venv\Scripts\Activate.ps1`. The call operator `&` runs the path stored in `$retrace`.

```powershell
.\.venv\Scripts\python.exe -m pip install git+https://github.com/Sanjays2402/retrace.git
$retrace = '.\.venv\Scripts\retrace.exe'
& $retrace --version
```

This installs from GitHub. PyPI publication is pending; `pip install retrace-engine`
is not the documented installation path yet. Releases also provide wheel downloads.

## 2. Run, crash, recover

The demo stops deliberately during embedding. **Exit code 86 is expected.** Copy the
ID printed after `Run:` and replace `RUN_ID` below. The two-second wait lets the
first worker's lease expire.

**macOS/Linux**

```sh
retrace --db first-run.db --lease-ttl 1.5 demo --crash
```

```sh
sleep 2
retrace --db first-run.db resume retrace.demo:workflow RUN_ID
retrace --db first-run.db inspect RUN_ID
retrace --db first-run.db serve
```

**Windows PowerShell**

```powershell
& $retrace --db first-run.db --lease-ttl 1.5 demo --crash
$LASTEXITCODE
```

```powershell
$runId = 'RUN_ID'
Start-Sleep -Seconds 2
& $retrace --db first-run.db resume retrace.demo:workflow $runId
& $retrace --db first-run.db inspect $runId
& $retrace --db first-run.db serve
```

Open http://127.0.0.1:7760. The run should be succeeded, the report should contain
512 simulated vectors, and the attempt timeline should retain interrupted work.
Select `ingest`: it should still have one attempt. Completed tasks were reused.

This demo simulates document indexing. To see an actual file/API integration, continue
with [the examples](examples.md).

## 3. Export evidence

Stop the inspector with Ctrl+C in the same terminal before exporting.

**macOS/Linux**

```sh
retrace --db first-run.db events RUN_ID > events.jsonl
retrace --db first-run.db trace RUN_ID > trace.json
```

**Windows PowerShell**

In Windows PowerShell 5.1, `>` writes UTF-16 by default. These commands keep the
demo's JSON readable by UTF-8 tools. Retrace escapes non-ASCII characters in JSON.

```powershell
& $retrace --db first-run.db events $runId | Set-Content -Encoding Ascii events.jsonl
& $retrace --db first-run.db trace $runId | Set-Content -Encoding Ascii trace.json
```

The inspector also offers trace downloads and permalinks to individual steps.
Keep the database: deleting it deletes the checkpoints.

## If you get stuck

- `retrace` not found: activate the virtual environment, or use `python -m retrace`.
- Run busy: wait for the previous worker's lease; do not delete the database to recover.
- Definition mismatch: resume with the original workflow version. Changed implementations
  should use a new version and run.
- Port busy: use `retrace --db first-run.db serve --port 7761`.
- Failed task: fix its external cause, then use `retry`; `resume` does not reset failures.

[Report a problem](https://github.com/Sanjays2402/retrace/issues/new/choose) with your Python
version, command, expected behavior, and a small workflow. Remove secrets from logs.
