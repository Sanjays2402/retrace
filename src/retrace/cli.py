"""Command-line entry point. Workflow imports execute trusted Python code."""

from __future__ import annotations

import argparse
import asyncio
import importlib
import json
import math
import os
import shlex
import signal
import sqlite3
import sys
import time
from dataclasses import asdict
from graphlib import TopologicalSorter
from pathlib import Path

from retrace import (
    DefinitionMismatch,
    Engine,
    LeaseLost,
    QueueFull,
    RunBusy,
    Store,
    Workflow,
    __version__,
)


def load_workflow(spec: str) -> Workflow:
    """Load MODULE:ATTRIBUTE, where ATTRIBUTE may be dotted, e.g. pkg:jobs.nightly."""
    if not isinstance(spec, str):
        raise ValueError("workflow must be MODULE:ATTRIBUTE, e.g. examples.pipeline:workflow")
    module_name, separator, attribute = spec.partition(":")
    parts = attribute.split(".")
    if (
        not separator
        or not module_name
        or not attribute
        or any(not part.isidentifier() for part in parts)
    ):
        raise ValueError("workflow must be MODULE:ATTRIBUTE, e.g. examples.pipeline:workflow")
    sys.path.insert(0, str(Path.cwd()))
    try:
        workflow = importlib.import_module(module_name)
        for part in parts:
            workflow = getattr(workflow, part)
    except AttributeError as exc:
        raise AttributeError(f"{spec}: no such attribute ({exc})") from exc
    finally:
        sys.path.pop(0)
    if not isinstance(workflow, Workflow):
        raise TypeError(f"{spec} is not a Workflow")
    return workflow


def _json_arg(value: str | None, file: str | None, label: str):
    """Parse a JSON argument inline, from a file, or from stdin with --*-file -."""
    if value is not None and file is not None:
        raise ValueError(f"use only one of --{label} and --{label}-file")
    if file is not None:
        # Read bytes so JSON's own rules pick UTF-8, UTF-16, or a byte order mark.
        # Text mode would decode with the Windows code page and corrupt the data.
        stdin = getattr(sys.stdin, "buffer", sys.stdin)
        text = stdin.read() if file == "-" else Path(file).read_bytes()
        source = "stdin" if file == "-" else file
    else:
        text = value if value is not None else "null"
        source = f"--{label}"
    try:
        return json.loads(text)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise ValueError(f"invalid JSON in {source}: {exc}") from exc
    except RecursionError:
        raise ValueError(f"invalid JSON in {source}: nested too deeply") from None


def _elapsed(seconds: float) -> str:
    seconds = max(0.0, seconds)
    if seconds < 60:
        return f"{seconds:.1f}s"
    minutes, seconds = divmod(int(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    days, hours = divmod(hours, 24)
    if days:
        return f"{days}d {hours}h"
    return f"{hours}h {minutes}m" if hours else f"{minutes}m {seconds}s"


def _table(rows: list[tuple[str, ...]]) -> str:
    widths = [max(map(len, column)) for column in zip(*rows, strict=True)]
    return "\n".join(
        "  ".join(cell.ljust(width) for cell, width in zip(row, widths, strict=True)).rstrip()
        for row in rows
    )


def _status(run: dict, now: float) -> str:
    expired = run["status"] == "running" and run["lease_until"] < now
    return "running (lease expired)" if expired else run["status"]


def _run_table(run: dict, tasks: dict[str, dict], attempts: list[dict], now: float) -> str:
    """Summarize one run's steps in dependency order, without inputs or outputs."""
    end = now if run["status"] == "running" else run["updated_at"]
    heading = (
        f"{json.dumps(run['id'])[1:-1]}\n{run['name']} v{json.dumps(run['version'])[1:-1]}"
        f" - {_status(run, now)} - {_elapsed(end - run['created_at'])}"
    )
    gates = {task["name"]: task.get("wait_for") for task in run["manifest"]["tasks"]}
    graph = {task["name"]: task["needs"] for task in run["manifest"]["tasks"]}
    latest = {attempt["task_name"]: attempt for attempt in attempts}
    rows = [("STEP", "STATUS", "ATTEMPTS", "LAST ATTEMPT", "DETAIL")]
    for name in TopologicalSorter(graph).static_order():
        task, attempt = tasks[name], latest.get(name)
        detail = ""
        if task["error"]:
            # Errors are arbitrary text: keep one printable, bounded line.
            detail = json.dumps(task["error"])[1:-1]
            detail = detail if len(detail) <= 100 else detail[:97] + "..."
        elif task["status"] == "waiting":
            detail = f"waiting for signal {gates[name]}"
        took = "-"
        if attempt is not None:
            took = _elapsed((attempt["finished_at"] or now) - attempt["started_at"])
        rows.append((name, task["status"], str(task["attempts"]), took, detail))
    return f"{heading}\n\n{_table(rows)}"


def _runs_table(runs: list[dict], now: float) -> str:
    """Align run summaries for a terminal; JSON stays the format for scripts."""
    rows = [("RUN ID", "WORKFLOW", "STATUS", "CREATED", "ELAPSED")]
    for run in runs:
        running = run["status"] == "running"
        rows.append(
            (
                # Caller-chosen run IDs may hold control characters or text the
                # terminal cannot encode; JSON escaping makes both safe to print.
                json.dumps(run["id"])[1:-1],
                run["name"],
                _status(run, now),
                time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(run["created_at"])),
                _elapsed((now if running else run["updated_at"]) - run["created_at"]),
            )
        )
    return _table(rows)


def _health_table(metrics: dict) -> str:
    checks = metrics.get("checks")
    statuses = {w["fingerprint"]: w["status"] for w in checks["workflows"]} if checks else {}
    header = ("WORKFLOW", "DEFINITION", "RUNS", "FAILURE RATE", "P95", "EXPIRED LEASES")
    rows = [header + (("CHECK",) if checks else ())]
    for item in metrics["workflows"]:
        rate = item["failure_rate"]
        p95 = item["p95_completion_seconds"]
        fingerprint = item["fingerprint"]
        row = (
            item["name"],
            fingerprint[:8],
            str(item["runs"]),
            f"{rate:.1%}" if rate is not None else "-",
            _elapsed(p95) if p95 is not None else "-",
            str(item["expired_leases"]),
        )
        rows.append(row + ((statuses[fingerprint],) if checks else ()))

    lines = [_table(rows)]
    if metrics["truncated"]:
        lines.append(
            f"Showing the latest {metrics['sampled_runs']} of {metrics['matched_runs']} runs."
        )
    if checks:
        lines.append(f"Overall: {checks['status']}")
    return "\n".join(lines)


def _queue_table(queues: list[dict]) -> str:
    counts = ("ready", "delayed", "paused", "waiting", "active", "recoverable")
    rows = [
        (
            "WORKFLOW",
            "DEFINITION",
            *(key.upper() for key in counts),
            "MAX ACTIVE",
            "MAX QUEUED",
            "OLDEST WAIT",
        )
    ]
    for item in queues:
        age = item["oldest_ready_age_seconds"]
        rows.append(
            (
                item["name"],
                item["fingerprint"][:8],
                *(str(item[key]) for key in counts),
                str(item["max_active"]) if item["max_active"] is not None else "unlimited",
                str(item["max_queued"]) if item["max_queued"] is not None else "unlimited",
                _elapsed(age) if age is not None else "-",
            )
        )
    return _table(rows)


def _print_events(store: Store, run_id: str, cursor: int, follow: bool, interval: float) -> None:
    """Print the journal as JSONL, optionally until the run reaches a final status."""
    while True:
        # Read the status before draining: a run that was already final cannot
        # append events after the drain below finds none left.
        final = store.run(run_id)["status"] in ("succeeded", "failed", "cancelled")
        while page := store.events(run_id, after=cursor):
            for event in page:
                print(json.dumps(event), flush=follow)
            cursor = page[-1]["id"]
        if final or not follow:
            return
        time.sleep(interval)


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(description="Retrace · crash-resumable Python workflows")
    root.add_argument("--version", action="version", version=f"retrace {__version__}")
    root.add_argument(
        "--db", default="retrace.db", help="SQLite database path (default: retrace.db)"
    )
    root.add_argument("--concurrency", type=int, default=4)
    root.add_argument("--lease-ttl", type=float, default=15)
    commands = root.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="execute a trusted MODULE:ATTRIBUTE workflow")
    run.add_argument("workflow")
    run.add_argument("--input", help="JSON input")
    run.add_argument("--input-file", help="read JSON input from a file, or stdin with -")
    submit = commands.add_parser("submit", help="enqueue a workflow run for local workers")
    submit.add_argument("workflow")
    submit.add_argument("--input", help="JSON input")
    submit.add_argument("--input-file", help="read JSON input from a file, or stdin with -")
    submit.add_argument("--key", help="idempotent submission key, unique within this database")
    submit.add_argument(
        "--delay",
        type=float,
        default=0,
        help="wait this many seconds before a worker claims the run",
    )
    worker = commands.add_parser("worker", help="claim and execute queued runs on this machine")
    worker.add_argument("workflow", nargs="+", help="one or more MODULE:ATTRIBUTE definitions")
    worker.add_argument("--max-runs", type=int, default=1, help="parallel runs in this process")
    worker.add_argument("--poll-interval", type=float, default=1.0, help="idle poll seconds")
    worker.add_argument("--once", action="store_true", help="drain available runs and exit")
    commands.add_parser("metrics", help="export read-only Prometheus queue gauges")
    queue = commands.add_parser("queue", help="show queue depth, wait age, and policies")
    queue.add_argument(
        "--configure", metavar="WORKFLOW", help="persist limits for MODULE:ATTRIBUTE"
    )
    queue.add_argument("--max-active", type=int, help="max live runs across all local workers")
    queue.add_argument("--max-queued", type=int, help="max pending or paused runs")
    queue.add_argument(
        "--clear-max-active", action="store_true", help="remove the active-run limit"
    )
    queue.add_argument(
        "--clear-max-queued", action="store_true", help="remove the queued-run limit"
    )
    worker.add_argument(
        "--drain-timeout",
        type=float,
        default=30.0,
        help="seconds to finish active runs after SIGTERM before pausing them (default: 30)",
    )
    cancel = commands.add_parser("cancel", help="cancel a queued or active run by ID")
    cancel.add_argument("run_id")
    send_signal = commands.add_parser("signal", help="deliver a durable one-shot signal")
    send_signal.add_argument("run_id")
    send_signal.add_argument("name")
    send_signal.add_argument("--payload", help="JSON signal payload")
    send_signal.add_argument(
        "--payload-file", help="read JSON signal payload from a file, or stdin with -"
    )
    resume = commands.add_parser("resume", help="resume an interrupted run")
    resume.add_argument("workflow")
    resume.add_argument("run_id")
    retry = commands.add_parser(
        "retry", help="retry failed steps, preserving successful checkpoints"
    )
    retry.add_argument("workflow")
    retry.add_argument("run_id")
    retry.add_argument(
        "--task", action="append", help="failed task to retry; repeat to select several"
    )
    retry.add_argument(
        "--dry-run", action="store_true", help="print the retry plan without executing"
    )
    demo = commands.add_parser("demo", help="run a document-indexing simulation")
    demo.add_argument(
        "--crash", action="store_true", help="hard-exit during embedding; resume afterward"
    )
    runs = commands.add_parser("runs", help="list recent runs as JSON or a table")
    health = commands.add_parser("health", help="workflow failure rates and completion latency")
    health.add_argument(
        "--hours", type=float, default=24, help="creation-time lookback in hours (default: 24)"
    )
    health.add_argument(
        "--max-failure-rate", type=float, help="maximum failed/completed fraction (0–1)"
    )
    health.add_argument("--max-p95-seconds", type=float, help="maximum p95 completion elapsed time")
    health.add_argument(
        "--max-expired-leases", type=int, help="maximum expired leases per definition"
    )
    health.add_argument(
        "--min-completed",
        type=int,
        default=5,
        help="completed runs required for rate/latency checks (default: 5)",
    )
    runs.add_argument("--limit", type=int, default=100, help="maximum runs to list (default: 100)")
    runs.add_argument("--status", action="append", help="run status; repeat to match several")
    runs.add_argument("--workflow", help="exact workflow name, across versions")
    runs.add_argument("--before", metavar="RUN_ID", help="list runs older than this run")
    for command in (runs, health, queue):
        command.add_argument(
            "--format",
            choices=("json", "table"),
            default="json",
            help="output format (default: json)",
        )
    inspect = commands.add_parser("inspect", help="show run checkpoints and attempts")
    inspect.add_argument("run_id")
    inspect.add_argument(
        "--format",
        choices=("json", "table"),
        default="json",
        help="full JSON, or a table of steps without payloads (default: json)",
    )
    graph = commands.add_parser("graph", help="print a workflow or run as a Mermaid flowchart")
    graph.add_argument("workflow", nargs="?", help="MODULE:ATTRIBUTE; omit when using --run")
    graph.add_argument("--run", metavar="RUN_ID", help="draw a recorded run with step statuses")
    events = commands.add_parser(
        "events", help="export the event journal as newline-delimited JSON"
    )
    events.add_argument("run_id")
    events.add_argument("--after", type=int, default=0, help="exclusive event cursor")
    events.add_argument(
        "--follow",
        action="store_true",
        help="keep printing new events until the run succeeds, fails, or is cancelled",
    )
    events.add_argument(
        "--poll-interval", type=float, default=0.5, help="seconds between --follow checks"
    )
    trace = commands.add_parser("trace", help="export Chrome Trace JSON for Perfetto")
    trace.add_argument("run_id")
    report = commands.add_parser("report", help="export a diagnostic run report without payloads")
    report.add_argument("run_id")
    report.add_argument(
        "--include-payloads", action="store_true", help="include application data and errors"
    )
    report.add_argument(
        "--event-limit", type=int, default=1000, help="latest journal events (1–1000)"
    )
    backup = commands.add_parser("backup", help="save a checked standalone database snapshot")
    backup.add_argument("destination", help="new backup file; existing paths are never overwritten")
    backup.add_argument(
        "--timeout", type=float, default=30, help="copy timeout in seconds (default: 30)"
    )
    prune = commands.add_parser("prune", help="preview cleanup of old terminal unkeyed runs")
    prune.add_argument(
        "--older-than", type=float, required=True, metavar="DAYS", help="age in days"
    )
    prune.add_argument("--limit", type=int, default=100, help="max runs per batch (1–500)")
    prune.add_argument("--include-failed", action="store_true", help="also remove old failed runs")
    prune.add_argument(
        "--apply", action="store_true", help="delete eligible runs; default is preview"
    )
    serve = commands.add_parser("serve", help="open a read-only local dashboard")
    serve.add_argument("--port", type=int, default=7760)
    return root


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        if args.command == "serve":
            from retrace.server import serve

            serve(args.db, args.port)
            return 0
        if args.command == "graph":
            if (args.workflow is None) == (args.run is None):
                raise ValueError("graph needs either MODULE:ATTRIBUTE or --run RUN_ID")
            if args.run is None:
                from retrace.graph import mermaid

                print(mermaid(load_workflow(args.workflow).manifest))
                return 0
        readonly = (
            args.command
            in (
                "runs",
                "inspect",
                "events",
                "trace",
                "report",
                "graph",
                "backup",
                "health",
                "metrics",
            )
            or (args.command == "queue" and args.configure is None)
            or (args.command == "retry" and args.dry_run)
            or (args.command == "prune" and not args.apply)
        )
        with Store(args.db, readonly=readonly) as store:
            if args.command == "runs":
                listed = store.runs(
                    limit=args.limit,
                    statuses=args.status,
                    workflow=args.workflow,
                    before=args.before,
                )
                print(
                    _runs_table(listed, time.time())
                    if args.format == "table"
                    else json.dumps(listed, indent=2)
                )
            elif args.command == "metrics":
                from retrace.metrics import prometheus_metrics

                print(prometheus_metrics(store), end="")
            elif args.command == "health":
                from retrace.health import evaluate_health, workflow_health

                if not math.isfinite(args.hours) or args.hours <= 0:
                    raise ValueError("hours must be finite and positive")
                if args.min_completed < 1:
                    raise ValueError("min-completed must be positive")
                metrics = workflow_health(store, since=max(0, time.time() - args.hours * 3600))
                if any(
                    value is not None
                    for value in (
                        args.max_failure_rate,
                        args.max_p95_seconds,
                        args.max_expired_leases,
                    )
                ):
                    metrics["checks"] = evaluate_health(
                        metrics,
                        max_failure_rate=args.max_failure_rate,
                        max_p95_seconds=args.max_p95_seconds,
                        max_expired_leases=args.max_expired_leases,
                        min_completed=args.min_completed,
                    )
                print(
                    _health_table(metrics)
                    if args.format == "table"
                    else json.dumps(metrics, indent=2)
                )
                if "checks" in metrics:
                    return {"passed": 0, "failed": 1, "insufficient_data": 3}[
                        metrics["checks"]["status"]
                    ]
            elif args.command == "inspect" and args.format == "json":
                run = store.run(args.run_id)
                # Match report/server: never print fencing tokens or key hashes,
                # inspect output is routinely pasted into bug reports.
                run.pop("owner", None)
                run.pop("submission_key_hash", None)
                print(
                    json.dumps(
                        {
                            "run": run,
                            "tasks": store.tasks(args.run_id),
                            "attempts": store.history(args.run_id),
                            "signals": store.signals(args.run_id),
                        },
                        indent=2,
                    )
                )
            elif args.command == "graph":
                from retrace.graph import mermaid

                with store.transaction(immediate=False):
                    manifest = store.run(args.run)["manifest"]
                    tasks = store.tasks(args.run)
                print(mermaid(manifest, {name: task["status"] for name, task in tasks.items()}))
            elif args.command == "inspect" and args.format == "table":
                with store.transaction(immediate=False):
                    print(
                        _run_table(
                            store.run(args.run_id),
                            store.tasks(args.run_id),
                            store.history(args.run_id),
                            time.time(),
                        )
                    )
            elif args.command == "trace":
                from retrace.trace import export_trace

                print(json.dumps(export_trace(store, args.run_id), allow_nan=False))
            elif args.command == "report":
                from retrace.report import export_report

                print(
                    json.dumps(
                        export_report(
                            store,
                            args.run_id,
                            include_payloads=args.include_payloads,
                            event_limit=args.event_limit,
                        ),
                        indent=2,
                    )
                )
            elif args.command == "backup":
                print(
                    json.dumps(
                        asdict(store.backup(args.destination, timeout=args.timeout)), indent=2
                    )
                )
            elif args.command == "prune":
                if not math.isfinite(args.older_than) or args.older_than <= 0:
                    raise ValueError("--older-than must be a finite positive number of days")
                before = max(0, time.time() - args.older_than * 86400)
                operation = store.prune if args.apply else store.prune_plan
                plan = operation(before, limit=args.limit, include_failed=args.include_failed)
                print(json.dumps({"applied": args.apply, **asdict(plan)}, indent=2))
            elif args.command == "events":
                if not math.isfinite(args.poll_interval) or args.poll_interval <= 0:
                    raise ValueError("poll interval must be finite and positive")
                _print_events(store, args.run_id, args.after, args.follow, args.poll_interval)
            elif args.command == "queue":
                if args.configure is not None:
                    if (args.max_active is not None and args.clear_max_active) or (
                        args.max_queued is not None and args.clear_max_queued
                    ):
                        raise ValueError("cannot set and clear the same queue limit")
                    if (
                        args.max_active is None
                        and args.max_queued is None
                        and not args.clear_max_active
                        and not args.clear_max_queued
                    ):
                        raise ValueError(
                            "--configure requires a limit to set or clear, "
                            "e.g. --max-active 2 or --clear-max-active"
                        )
                    workflow = load_workflow(args.configure)
                    existing = next(
                        (
                            item
                            for item in store.queue_stats()
                            if item["fingerprint"] == workflow.fingerprint
                        ),
                        None,
                    )
                    store.configure_queue(
                        workflow,
                        max_active=None
                        if args.clear_max_active
                        else args.max_active
                        if args.max_active is not None
                        else (existing["max_active"] if existing else None),
                        max_queued=None
                        if args.clear_max_queued
                        else args.max_queued
                        if args.max_queued is not None
                        else (existing["max_queued"] if existing else None),
                    )
                elif (
                    args.max_active is not None
                    or args.max_queued is not None
                    or args.clear_max_active
                    or args.clear_max_queued
                ):
                    raise ValueError("queue limits require --configure WORKFLOW")
                queues = store.queue_stats()
                print(
                    _queue_table(queues) if args.format == "table" else json.dumps(queues, indent=2)
                )
            elif args.command == "submit":
                workflow = load_workflow(args.workflow)
                if not math.isfinite(args.delay) or args.delay < 0:
                    raise ValueError("delay must be finite and nonnegative")
                run_id = store.create(
                    workflow,
                    _json_arg(args.input, args.input_file, "input"),
                    key=args.key,
                    ready_at=time.time() + args.delay,
                )
                run = store.run(run_id)
                print(
                    json.dumps(
                        {"run_id": run_id, "status": run["status"], "ready_at": run["ready_at"]}
                    )
                )
            elif args.command == "cancel":
                changed = store.cancel(args.run_id)
                print(
                    json.dumps({"run_id": args.run_id, "status": "cancelled", "changed": changed})
                )
            elif args.command == "signal":
                payload = _json_arg(args.payload, args.payload_file, "payload")
                changed = store.signal(args.run_id, args.name, payload)
                print(json.dumps({"run_id": args.run_id, "name": args.name, "delivered": changed}))
            elif args.command == "worker":
                from retrace.worker import Worker

                workflows = tuple(load_workflow(spec) for spec in args.workflow)
                if not math.isfinite(args.drain_timeout) or args.drain_timeout < 0:
                    raise ValueError("drain timeout must be finite and nonnegative")
                dispatcher = Worker(
                    store,
                    workflows,
                    max_runs=args.max_runs,
                    concurrency=args.concurrency,
                    lease_ttl=args.lease_ttl,
                    poll_interval=args.poll_interval,
                )

                async def serve_worker():
                    loop = asyncio.get_running_loop()
                    stop = asyncio.Event()
                    previous = signal.getsignal(signal.SIGTERM)

                    def request_stop(_signum, _frame):
                        # Wake the event loop now, not at its next poll.
                        loop.call_soon_threadsafe(stop.set)

                    try:
                        signal.signal(signal.SIGTERM, request_stop)
                    except ValueError:
                        # Signal handlers require the main thread; the Python API
                        # can still stop a worker by passing stop_event directly.
                        previous = None
                    try:
                        return await dispatcher.serve(
                            once=args.once,
                            on_result=None
                            if args.once
                            else lambda result: print(json.dumps(asdict(result)), flush=True),
                            stop_event=stop,
                            drain_timeout=args.drain_timeout,
                        )
                    finally:
                        if previous is not None:
                            signal.signal(signal.SIGTERM, previous)

                results = asyncio.run(serve_worker())
                if args.once:
                    print(json.dumps([asdict(result) for result in results]))
                    # Scriptable drain: a failed run is a failing command,
                    # matching run/resume exit codes. Waiting runs are parked
                    # on a signal, not failures.
                    if any(result.status == "failed" for result in results):
                        return 1
            else:
                spec = "retrace.demo:workflow" if args.command == "demo" else args.workflow
                workflow = load_workflow(spec)
                engine = Engine(store, concurrency=args.concurrency, lease_ttl=args.lease_ttl)
                if args.command in ("resume", "retry"):
                    run_id = args.run_id
                else:
                    data = (
                        {"crash": args.crash}
                        if args.command == "demo"
                        else _json_arg(args.input, args.input_file, "input")
                    )
                    run_id = store.create(workflow, data)
                print(f"Run: {run_id}", file=sys.stderr, flush=True)
                if args.command == "demo" and args.crash:
                    print(
                        "After the lease expires, resume with:\n"
                        f"  retrace --db {shlex.quote(args.db)} "
                        f"resume retrace.demo:workflow {run_id}",
                        file=sys.stderr,
                        flush=True,
                    )
                if args.command == "retry" and args.dry_run:
                    print(
                        json.dumps(asdict(store.retry_plan(workflow, run_id, args.task)), indent=2)
                    )
                    return 0
                execution = (
                    engine.retry(workflow, run_id, tasks=args.task)
                    if args.command == "retry"
                    else engine.resume(workflow, run_id)
                )
                result = asyncio.run(execution)
                print(json.dumps(asdict(result), indent=2))
                return 0 if result.status == "succeeded" else 1
    except BrokenPipeError:
        # Output was piped into a command that exited early, e.g. `| head`.
        # Point stdout at devnull so interpreter shutdown does not re-raise.
        try:
            devnull = os.open(os.devnull, os.O_WRONLY)
            os.dup2(devnull, sys.stdout.fileno())
        except (OSError, ValueError, AttributeError):
            pass
        return 141
    except KeyboardInterrupt:
        print(
            "Interrupted. Completed checkpoints are safe; resume using the run ID.", file=sys.stderr
        )
        return 130
    except (
        ValueError,
        TypeError,
        KeyError,
        ImportError,
        AttributeError,
        OSError,
        sqlite3.Error,
        DefinitionMismatch,
        RunBusy,
        LeaseLost,
        QueueFull,
    ) as exc:
        # str(KeyError) would wrap the message in quotes.
        message = exc.args[0] if isinstance(exc, KeyError) and exc.args else exc
        print(f"retrace: {message}", file=sys.stderr)
        return 2
    return 0
