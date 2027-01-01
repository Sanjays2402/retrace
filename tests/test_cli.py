from __future__ import annotations

import asyncio
import contextlib
import io
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from retrace import Engine, RetryPolicy, Store, Task, Workflow
from retrace.cli import _elapsed, load_workflow, main
from retrace.graph import mermaid


class CLITests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.db = str(Path(self.directory.name, "runs.db"))

    def tearDown(self):
        self.directory.cleanup()

    def invoke(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(["--db", self.db, *args])
        return code, out.getvalue(), err.getvalue()

    def test_readonly_commands_reject_non_retrace_files_without_changing_them(self):
        path = Path(self.db)
        for kind in ("empty", "unrelated", "text"):
            path.write_bytes(b"plain text" if kind == "text" else b"")
            if kind == "unrelated":
                with contextlib.closing(sqlite3.connect(path)) as db:
                    db.executescript("CREATE TABLE runs (id INTEGER); PRAGMA user_version=42;")
            before = path.read_bytes()
            for args in (("runs",), ("inspect", "demo")):
                with self.subTest(kind=kind, args=args):
                    self.assertEqual(
                        self.invoke(*args),
                        (2, "", f"retrace: not a Retrace database: {path}\n"),
                    )
                    self.assertEqual(path.read_bytes(), before)

    def test_readonly_runs_accepts_legacy_database_without_migrating_it(self):
        from retrace.store import _SCHEMA

        with contextlib.closing(sqlite3.connect(self.db)) as db:
            db.executescript(_SCHEMA)
            db.execute("PRAGMA user_version=1")
        before = Path(self.db).read_bytes()
        self.assertEqual(self.invoke("runs"), (0, "[]\n", ""))
        self.assertEqual(Path(self.db).read_bytes(), before)

    def test_backup_uses_readonly_source_and_refuses_to_overwrite(self):
        destination = str(Path(self.directory.name, "backup.db"))
        self.assertEqual(self.invoke("backup", destination)[0], 2)
        self.assertFalse(Path(self.db).exists())
        self.assertFalse(Path(destination).exists())
        self.assertEqual(self.invoke("submit", "examples.pipeline:workflow")[0], 0)
        code, out, err = self.invoke("backup", destination, "--timeout", "10")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["runs"], 1)
        self.assertEqual(json.loads(out)["size_bytes"], Path(destination).stat().st_size)
        before = Path(destination).read_bytes()
        self.assertEqual(self.invoke("backup", destination)[0], 2)
        self.assertEqual(Path(destination).read_bytes(), before)
        self.assertEqual(self.invoke("backup", destination + ".new", "--timeout", "nan")[0], 2)
        with Store(destination, readonly=True) as restored:
            self.assertEqual(len(restored.runs()), 1)

    def test_diagnostic_report_is_readonly_and_payloads_are_opt_in(self):
        self.assertEqual(self.invoke("report", "missing")[0], 2)
        self.assertFalse(Path(self.db).exists())
        result = json.loads(
            self.invoke("run", "examples.pipeline:workflow", "--input", '{"values":[2,4]}')[1]
        )
        run_id = result["run_id"]
        code, out, err = self.invoke("report", run_id, "--event-limit", "2")
        self.assertEqual(code, 0, err)
        report = json.loads(out)
        self.assertNotIn("input", report["run"])
        self.assertNotIn("output", report["tasks"]["total"])
        self.assertEqual(len(report["journal"]["events"]), 2)
        self.assertTrue(report["journal"]["truncated"])
        full = json.loads(self.invoke("report", run_id, "--include-payloads")[1])
        self.assertEqual(full["tasks"]["total"]["output"], 6)
        self.assertEqual(self.invoke("report", run_id, "--event-limit", "1001")[0], 2)

    def test_health_is_readonly_and_validates_lookback(self):
        self.assertEqual(self.invoke("health")[0], 2)
        self.assertFalse(Path(self.db).exists())
        self.invoke("submit", "examples.pipeline:workflow")
        code, out, err = self.invoke("health", "--hours", "168")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["sampled_runs"], 1)
        self.assertIsNone(json.loads(out)["workflows"][0]["failure_rate"])
        for hours in ("0", "-1", "nan", "inf"):
            self.assertEqual(self.invoke("health", "--hours", hours)[0], 2)

    def test_health_threshold_exit_codes_and_json(self):
        self.invoke("submit", "examples.pipeline:workflow")
        code, out, _ = self.invoke("health", "--max-expired-leases", "0")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["checks"]["status"], "passed")
        code, out, _ = self.invoke("health", "--max-failure-rate", "0")
        self.assertEqual(code, 3)
        self.assertEqual(json.loads(out)["checks"]["status"], "insufficient_data")
        self.invoke("run", "examples.pipeline:workflow", "--input", '{"values":[1]}')
        code, out, _ = self.invoke("health", "--max-failure-rate", "0", "--min-completed", "1")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["checks"]["status"], "passed")
        code, out, _ = self.invoke("health", "--max-p95-seconds", "0", "--min-completed", "1")
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(out)["checks"]["status"], "failed")
        for args in (
            ("--max-failure-rate", "nan"),
            ("--max-failure-rate", "1.1"),
            ("--max-expired-leases", "-1"),
            ("--min-completed", "0"),
        ):
            self.assertEqual(self.invoke("health", *args)[0], 2)

    def test_prune_defaults_to_preview_and_requires_explicit_apply(self):
        self.assertEqual(self.invoke("prune", "--older-than", "30")[0], 2)
        self.assertFalse(Path(self.db).exists())
        self.assertEqual(self.invoke("submit", "examples.pipeline:workflow")[0], 0)
        with Store(self.db) as store:
            run_id = store.runs()[0]["id"]
            store.cancel(run_id)
            store.db.execute("UPDATE runs SET updated_at=0 WHERE id=?", (run_id,))
        code, out, err = self.invoke("prune", "--older-than", "30")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["run_ids"], [run_id])
        self.assertFalse(json.loads(out)["applied"])
        self.assertEqual(len(json.loads(self.invoke("runs")[1])), 1)
        code, out, err = self.invoke("prune", "--older-than", "30", "--apply")
        self.assertEqual(code, 0, err)
        self.assertTrue(json.loads(out)["applied"])
        self.assertEqual(json.loads(out)["run_ids"], [run_id])
        self.assertEqual(json.loads(self.invoke("runs")[1]), [])
        for days in ("0", "-1", "nan", "inf"):
            self.assertEqual(self.invoke("prune", "--older-than", days)[0], 2)
        self.assertEqual(self.invoke("prune", "--older-than", "30", "--limit", "501")[0], 2)

    def test_run_inspect_resume_list_and_events(self):
        code, out, err = self.invoke(
            "run", "examples.pipeline:workflow", "--input", '{"values":[2,4]}'
        )
        self.assertEqual(code, 0, err)
        result = json.loads(out)
        self.assertEqual(result["outputs"]["summarize"]["mean"], 3)
        run_id = result["run_id"]
        self.assertEqual(json.loads(self.invoke("runs")[1])[0]["id"], run_id)
        inspected = json.loads(self.invoke("inspect", run_id)[1])
        self.assertEqual(inspected["tasks"]["total"]["output"], 6)
        self.assertNotIn("owner", inspected["run"])
        self.assertNotIn("submission_key_hash", inspected["run"])
        self.assertEqual(self.invoke("resume", "examples.pipeline:workflow", run_id)[0], 0)
        trace = json.loads(self.invoke("trace", run_id)[1])
        self.assertEqual(len([e for e in trace["traceEvents"] if e["ph"] == "X"]), 4)
        events = [json.loads(line) for line in self.invoke("events", run_id)[1].splitlines()]
        self.assertEqual(events[-1]["kind"], "run.succeeded")
        self.assertEqual(self.invoke("events", run_id, "--after", str(events[-1]["id"]))[1], "")

    def test_empty_health_and_queue_tables_show_only_headers(self):
        with Store(self.db):
            pass
        for command, column in (("health", "FAILURE RATE"), ("queue", "OLDEST WAIT")):
            code, out, err = self.invoke(command, "--format", "table")
            self.assertEqual(code, 0, err)
            self.assertEqual(len(out.splitlines()), 1)
            self.assertIn(column, out)
            with patch("time.time", return_value=200):
                self.assertEqual(self.invoke(command), self.invoke(command, "--format", "json"))

    def test_health_table_distinguishes_definitions_and_preserves_thresholds(self):
        workflow = load_workflow("examples.pipeline:workflow")
        other = Workflow(workflow.name, workflow.tasks, version="other")
        with Store(self.db) as store:
            for status in ("failed", "succeeded", "running"):
                run_id = store.create(workflow)
                store.db.execute(
                    "UPDATE runs SET status=?, updated_at=created_at+12, lease_until=1 WHERE id=?",
                    (status, run_id),
                )
            store.create(other)

        args = ("health", "--format", "table")
        code, out, err = self.invoke(*args)
        self.assertEqual(code, 0, err)
        header, *rows = out.splitlines()
        self.assertIn("EXPIRED LEASES", header)
        observed = {row.split()[1]: row.split()[2:] for row in rows}
        self.assertEqual(observed[workflow.fingerprint[:8]], ["3", "50.0%", "12.0s", "1"])
        self.assertEqual(observed[other.fingerprint[:8]], ["1", "-", "-", "0"])
        for flag, value, expected, status in (
            ("--max-expired-leases", "1", 0, "passed"),
            ("--max-expired-leases", "0", 1, "failed"),
            ("--max-failure-rate", "0", 3, "insufficient_data"),
        ):
            code, out, err = self.invoke(*args, flag, value)
            self.assertEqual(code, expected, err)
            self.assertIn(f"Overall: {status}", out)
            self.assertIn("CHECK", out.splitlines()[0])

    def test_health_table_warns_when_only_recent_runs_are_sampled(self):
        from retrace.health import workflow_health

        workflow = load_workflow("examples.pipeline:workflow")
        with Store(self.db) as store:
            store.create(workflow)
            store.create(workflow)
        with patch(
            "retrace.health.workflow_health",
            side_effect=lambda store, since: workflow_health(store, since=since, limit=1),
        ):
            code, out, err = self.invoke("health", "--format", "table", "--max-expired-leases", "0")
        self.assertEqual(code, 3, err)
        self.assertIn("Showing the latest 1 of 2 runs.", out)
        self.assertIn("Overall: insufficient_data", out)

    def test_queue_table_shows_counts_limits_and_oldest_eligible_wait(self):
        workflow = load_workflow("examples.pipeline:workflow")
        other = Workflow("idle", workflow.tasks)
        with Store(self.db) as store, patch("time.time", return_value=100):
            store.configure_queue(workflow, max_active=2, max_queued=30)
            store.configure_queue(other, max_active=None, max_queued=None)
            store.create(workflow)
            store.create(workflow, ready_at=300)
        with patch("time.time", return_value=165):
            code, out, err = self.invoke("queue", "--format", "table")
        self.assertEqual(code, 0, err)
        header, busy, idle = out.splitlines()
        self.assertIn("MAX QUEUED", header)
        self.assertEqual(busy.split()[2:], ["1", "1", "0", "0", "0", "0", "2", "30", "1m", "5s"])
        self.assertEqual(idle.split()[2:], ["0"] * 6 + ["unlimited", "unlimited", "-"])
        self.assertNotIn("None", out)

    def test_runs_table_is_aligned_and_safe_for_terminals(self):
        workflow = load_workflow("examples.pipeline:workflow")
        with Store(self.db) as store:
            store.create(workflow, run_id="plain")
            store.create(workflow, run_id="esc\x1b[31m\nré")
            store.create(workflow, run_id="stale")
            store.claim("stale", workflow, 15)
            store.db.execute("UPDATE runs SET lease_until=1 WHERE id='stale'")
        code, out, err = self.invoke("runs", "--format", "table")
        self.assertEqual(code, 0, err)
        lines = out.splitlines()
        self.assertEqual(len(lines), 4)
        self.assertTrue(out.isascii())
        self.assertNotIn("\x1b", out)
        column = lines[0].index("WORKFLOW")
        self.assertTrue(all(line[column:].startswith(workflow.name) for line in lines[1:]))
        self.assertIn("running (lease expired)", next(x for x in lines if x.startswith("stale")))
        self.assertIn("pending", next(x for x in lines if x.startswith("plain")))
        empty = self.invoke("runs", "--format", "table", "--status", "failed")[1]
        self.assertEqual(len(empty.splitlines()), 1)

    def test_inspect_table_orders_steps_and_bounds_errors(self):
        async def boom(ctx):
            raise RuntimeError("bad\x1b[31m\n" + "x" * 300)

        async def step(ctx):
            return {"secret": "output"}

        workflow = Workflow(
            "table",
            (
                Task("after", step, needs=("zfirst",)),
                Task("zfirst", step),
                Task("broken", boom, needs=("zfirst",), retry=RetryPolicy(1)),
                Task("gate", step, needs=("zfirst",), wait_for="go"),
            ),
        )
        with Store(self.db) as store:
            run_id = asyncio.run(Engine(store).run(workflow)).run_id
        code, out, err = self.invoke("inspect", run_id, "--format", "table")
        self.assertEqual(code, 0, err)
        self.assertNotIn("secret", out)
        self.assertNotIn("\x1b", out)
        steps = out.split("\n\n")[1].splitlines()[1:]
        self.assertEqual(steps[0].split()[:3], ["zfirst", "succeeded", "1"])
        broken = next(line for line in steps if line.startswith("broken"))
        self.assertIn("RuntimeError: bad", broken)
        self.assertTrue(broken.endswith("..."))
        self.assertLess(len(broken), 160)
        gate = next(line for line in steps if line.startswith("gate"))
        self.assertIn("waiting for signal go", gate)
        self.assertEqual(self.invoke("inspect", "missing", "--format", "table")[0], 2)

    def test_graph_prints_definitions_and_runs(self):
        code, out, err = self.invoke("graph", "examples.approval:workflow")
        self.assertEqual(code, 0, err)
        self.assertTrue(out.startswith("flowchart LR"))
        self.assertIn("waits for", out)
        self.assertNotIn("classDef", out)
        self.assertFalse(Path(self.db).exists())
        run_id = json.loads(
            self.invoke("run", "examples.pipeline:workflow", "--input", '{"values":[2]}')[1]
        )["run_id"]
        code, out, err = self.invoke("graph", "--run", run_id)
        self.assertEqual(code, 0, err)
        self.assertIn("<br/>succeeded", out)
        self.assertEqual(out.count("classDef"), 1)
        self.assertEqual(self.invoke("graph")[0], 2)
        self.assertEqual(self.invoke("graph", "examples.pipeline:workflow", "--run", run_id)[0], 2)
        self.assertEqual(self.invoke("graph", "--run", "missing")[0], 2)

    def test_graph_never_uses_task_names_as_mermaid_ids(self):
        async def step(ctx):
            return None

        text = mermaid(Workflow("w", (Task("end", step), Task("x", step, ("end",)))).manifest)
        self.assertEqual(
            text.splitlines(),
            ["flowchart LR", '    t0["end"]', '    t1["x"]', "    t0 --> t1"],
        )

    def test_elapsed_time_is_readable_at_every_scale(self):
        for seconds, expected in (
            (-1, "0.0s"),
            (1.25, "1.2s"),
            (75, "1m 15s"),
            (7260, "2h 1m"),
            (180000, "2d 2h"),
        ):
            self.assertEqual(_elapsed(seconds), expected)

    def test_events_follow_streams_until_the_run_is_final(self):
        workflow = load_workflow("examples.pipeline:workflow")
        with Store(self.db) as store:
            run_id = store.create(workflow, {"values": [2, 4]})
        naps = []

        def finish_on_second_poll(seconds):
            naps.append(seconds)
            if len(naps) == 2:
                with Store(self.db) as store:
                    store.cancel(run_id)

        with patch("retrace.cli.time.sleep", finish_on_second_poll):
            code, out, err = self.invoke("events", run_id, "--follow", "--poll-interval", "0.01")
        self.assertEqual(code, 0, err)
        events = [json.loads(line) for line in out.splitlines()]
        self.assertEqual(naps, [0.01, 0.01])
        self.assertEqual(events[0]["kind"], "run.created")
        self.assertEqual(events[-1]["kind"], "run.cancelled")
        ids = [event["id"] for event in events]
        self.assertEqual(ids, sorted(set(ids)))
        # A finished run returns immediately, and a bad interval fails up front.
        with patch("retrace.cli.time.sleep", side_effect=AssertionError("must not wait")):
            self.assertEqual(self.invoke("events", run_id, "--follow")[1], out)
        for interval in ("0", "-1", "nan"):
            self.assertEqual(self.invoke("events", run_id, "--poll-interval", interval)[0], 2)

    def test_serve_rejects_invalid_port_without_traceback(self):
        self.assertEqual(self.invoke("serve", "--port", "99999")[0], 2)
        self.assertEqual(self.invoke("serve", "--port", "-1")[0], 2)

    def test_input_and_payload_files(self):
        input_path = Path(self.directory.name, "input.json")
        input_path.write_text('{"values": [3, 4]}', encoding="utf-8")
        code, out, err = self.invoke(
            "run", "examples.pipeline:workflow", "--input-file", str(input_path)
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["outputs"]["total"], 7)
        # Inline and file forms are mutually exclusive, missing files fail cleanly.
        self.assertEqual(
            self.invoke(
                "run",
                "examples.pipeline:workflow",
                "--input",
                "{}",
                "--input-file",
                str(input_path),
            )[0],
            2,
        )
        self.assertEqual(
            self.invoke(
                "run", "examples.pipeline:workflow", "--input-file", str(input_path) + ".nope"
            )[0],
            2,
        )
        input_path.write_text("not json", encoding="utf-8")
        code, _, err = self.invoke(
            "submit", "examples.pipeline:workflow", "--input-file", str(input_path)
        )
        self.assertEqual(code, 2)
        self.assertIn("invalid JSON", err)
        with patch("sys.stdin", io.StringIO('{"values": [10]}')):
            code, out, err = self.invoke("run", "examples.pipeline:workflow", "--input-file", "-")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["outputs"]["total"], 10)

    def test_json_input_bytes_survive_any_locale_and_common_encodings(self):
        expected = {"text": "é日"}
        text = json.dumps(expected, ensure_ascii=False)
        submit = ("submit", "examples.pipeline:workflow", "--input-file")
        path = Path(self.db).with_name("input.json")
        for encoding in ("utf-8", "utf-8-sig", "utf-16"):
            with self.subTest(encoding=encoding):
                stdin = io.TextIOWrapper(io.BytesIO(text.encode(encoding)), encoding="cp1252")
                with patch("sys.stdin", stdin):
                    code, out, err = self.invoke(*submit, "-")
                self.assertEqual(code, 0, err)
                path.write_bytes(text.encode(encoding))
                from_file = self.invoke(*submit, str(path))
                self.assertEqual(from_file[0], 0, from_file[2])
                with Store(self.db) as store:
                    for output in (out, from_file[1]):
                        self.assertEqual(store.run(json.loads(output)["run_id"])["input"], expected)

    def test_bad_input_and_unknown_ids_report_one_plain_line(self):
        self.assertEqual(self.invoke("submit", "examples.pipeline:workflow")[0], 0)
        path = Path(self.db).with_name("input.json")
        path.write_text("[" * 200_000 + "]" * 200_000, encoding="utf-8")
        configure = ("queue", "--configure", "examples.pipeline:workflow", "--max-active")
        for arguments, message in (
            (("inspect", "nope"), "retrace: unknown run: nope\n"),
            (("runs", "--before", "nope"), "retrace: unknown run: nope\n"),
            (("submit", "examples.pipeline:workflow", "--input-file", str(path)), "too deeply"),
            ((*configure, str(2**63)), "64-bit"),
        ):
            with self.subTest(arguments=arguments[:2]):
                code, _, err = self.invoke(*arguments)
                self.assertEqual(code, 2)
                self.assertIn(message, err)

    def test_broken_pipe_exits_quietly(self):
        self.assertEqual(self.invoke("submit", "examples.pipeline:workflow")[0], 0)

        class BrokenPipe(io.TextIOBase):
            def write(self, _text):
                raise BrokenPipeError(32, "Broken pipe")

        with contextlib.redirect_stdout(BrokenPipe()):
            code = main(["--db", self.db, "runs"])
        self.assertEqual(code, 141)

    def test_runs_limit(self):
        for values in ([1], [2], [3]):
            self.assertEqual(
                self.invoke(
                    "run", "examples.pipeline:workflow", "--input", json.dumps({"values": values})
                )[0],
                0,
            )
        limited = json.loads(self.invoke("runs", "--limit", "2")[1])
        self.assertEqual(len(limited), 2)
        full = json.loads(self.invoke("runs")[1])
        self.assertEqual(len(full), 3)
        self.assertEqual(limited, full[:2])

    def test_runs_filters_and_cursor(self):
        for _ in range(3):
            self.assertEqual(self.invoke("submit", "examples.pipeline:workflow")[0], 0)
        all_runs = json.loads(self.invoke("runs")[1])
        self.invoke("cancel", all_runs[1]["id"])
        with Store(self.db, readonly=True) as store:
            name = store.run(all_runs[0]["id"])["name"]
        code, out, err = self.invoke("runs", "--status", "pending", "--workflow", name)
        self.assertEqual(code, 0, err)
        page = json.loads(out)
        self.assertEqual([r["id"] for r in page], [all_runs[0]["id"], all_runs[2]["id"]])
        page = json.loads(
            self.invoke(
                "runs",
                "--before",
                all_runs[0]["id"],
                "--status",
                "pending",
                "--status",
                "cancelled",
            )[1]
        )
        self.assertEqual([r["id"] for r in page], [r["id"] for r in all_runs[1:]])
        for args in (("--status", "typo"), ("--before", "missing"), ("--workflow", "")):
            self.assertEqual(self.invoke("runs", *args)[0], 2)

    def test_submit_and_worker_once(self):
        code, out, err = self.invoke(
            "submit", "examples.pipeline:workflow", "--input", '{"values":[2,4]}'
        )
        self.assertEqual(code, 0, err)
        queued = json.loads(out)
        self.assertEqual(queued["status"], "pending")
        with Store(self.db) as store:
            self.assertEqual(store.run(queued["run_id"])["status"], "pending")
        code, out, err = self.invoke(
            "worker", "examples.pipeline:workflow", "--once", "--max-runs", "2"
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)[0]["run_id"], queued["run_id"])
        self.assertEqual(json.loads(out)[0]["outputs"]["summarize"]["mean"], 3)
        self.assertEqual(
            json.loads(self.invoke("worker", "examples.pipeline:workflow", "--once")[1]), []
        )
        self.assertEqual(
            self.invoke("worker", "examples.pipeline:workflow", "--max-runs", "0")[0], 2
        )
        # A drained failure makes the command fail, like run/resume.
        self.assertEqual(self.invoke("submit", "examples.pipeline:workflow", "--input", "{}")[0], 0)
        code, out, _ = self.invoke("worker", "examples.pipeline:workflow", "--once")
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(out)[0]["status"], "failed")

    def test_idempotent_delayed_submit(self):
        args = (
            "submit",
            "examples.pipeline:workflow",
            "--input",
            '{"values":[2,4]}',
            "--key",
            "daily-42",
            "--delay",
            "60",
        )
        code, out, err = self.invoke(*args)
        self.assertEqual(code, 0, err)
        first = json.loads(out)
        self.assertEqual(first["status"], "pending")
        self.assertEqual(self.invoke("worker", "examples.pipeline:workflow", "--once")[1], "[]\n")
        self.assertEqual(json.loads(self.invoke(*args)[1]), first)
        self.assertEqual(
            self.invoke("submit", "examples.pipeline:workflow", "--key", "daily-42")[0], 2
        )
        for invalid in ("-1", "nan", "inf"):
            self.assertEqual(
                self.invoke("submit", "examples.pipeline:workflow", "--delay", invalid)[0], 2
            )
        with Store(self.db) as store:
            store.db.execute("UPDATE runs SET ready_at=0 WHERE id=?", (first["run_id"],))
        code, out, err = self.invoke("worker", "examples.pipeline:workflow", "--once")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)[0]["run_id"], first["run_id"])

    def test_cancel_pending_run(self):
        run_id = json.loads(
            self.invoke("submit", "examples.pipeline:workflow", "--input", '{"values":[2,4]}')[1]
        )["run_id"]
        code, out, err = self.invoke("cancel", run_id)
        self.assertEqual(code, 0, err)
        self.assertEqual(
            json.loads(out), {"run_id": run_id, "status": "cancelled", "changed": True}
        )
        self.assertFalse(json.loads(self.invoke("cancel", run_id)[1])["changed"])
        self.assertEqual(
            json.loads(self.invoke("worker", "examples.pipeline:workflow", "--once")[1]), []
        )
        code, out, _ = self.invoke("resume", "examples.pipeline:workflow", run_id)
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(out)["status"], "cancelled")
        self.assertEqual(self.invoke("cancel", "missing")[0], 2)

    def test_invalid_input_definition_and_unknown_run(self):
        for args in (
            ("run", "bad"),
            ("run", "examples.pipeline:workflow", "--input", "{"),
            ("inspect", "missing"),
            ("events", "missing"),
            ("trace", "missing"),
            ("run", "missing_module:workflow"),
        ):
            code, _, err = self.invoke(*args)
            self.assertEqual(code, 2)
            self.assertIn("retrace:", err)
        with self.assertRaises(TypeError):
            load_workflow("retrace:Engine")

    def test_load_workflow_dotted_attribute(self):
        import sys
        import types

        from retrace import Task, Workflow

        async def step(ctx):
            return 1

        module = types.ModuleType("fake_jobs")
        module.holder = types.SimpleNamespace(nightly=Workflow("nightly", (Task("step", step),)))
        with patch.dict(sys.modules, {"fake_jobs": module}):
            self.assertEqual(load_workflow("fake_jobs:holder.nightly").name, "nightly")
            with self.assertRaises(AttributeError):
                load_workflow("fake_jobs:holder.missing")
        for spec in ("fake_jobs:", "fake_jobs:a:b", "fake_jobs:.a", ":workflow", 42):
            with self.assertRaises(ValueError):
                load_workflow(spec)

    def test_task_failure_sets_exit_code(self):
        code, out, _ = self.invoke("run", "examples.pipeline:workflow", "--input", "{}")
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(out)["status"], "failed")

    def test_demo_runs_with_recorded_retry(self):
        code, out, err = self.invoke("demo")
        self.assertEqual(code, 0, err)
        result = json.loads(out)
        self.assertEqual(result["outputs"]["report"]["vectors"], 512)
        with Store(self.db) as store:
            self.assertEqual(store.tasks(result["run_id"])["embed"]["attempts"], 2)

    def test_keyboard_interrupt_and_serve(self):
        with patch("retrace.server.serve", side_effect=KeyboardInterrupt):
            code, _, err = self.invoke("serve")
            self.assertEqual(code, 130)
            self.assertIn("Interrupted", err)
        with patch("retrace.server.serve") as serve:
            self.assertEqual(self.invoke("serve", "--port", "7761")[0], 0)
            serve.assert_called_once_with(self.db, 7761)

    def test_retry_preview_and_execution_preserve_completed_task(self):
        ready_file = Path(self.directory.name, "service.ready")
        code, out, _ = self.invoke(
            "run",
            "examples.recoverable:workflow",
            "--input",
            json.dumps({"ready_file": str(ready_file)}),
        )
        self.assertEqual(code, 1)
        run_id = json.loads(out)["run_id"]
        code, out, _ = self.invoke(
            "retry", "examples.recoverable:workflow", run_id, "--task", "publish", "--dry-run"
        )
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["preserved"], ["extract"])
        with Store(self.db) as store:
            self.assertEqual(store.run(run_id)["status"], "failed")
        ready_file.touch()
        code, out, err = self.invoke(
            "retry", "examples.recoverable:workflow", run_id, "--task", "publish"
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["outputs"]["publish"]["published"], 128)
        with Store(self.db) as store:
            self.assertEqual(store.tasks(run_id)["extract"]["attempts"], 1)
            self.assertEqual(store.tasks(run_id)["publish"]["attempts"], 3)
        self.assertEqual(self.invoke("retry", "examples.recoverable:workflow", run_id)[0], 2)

    def test_read_commands_and_dry_run_do_not_create_database(self):
        for args in (
            ("runs",),
            ("inspect", "missing"),
            ("events", "missing"),
            ("trace", "missing"),
            ("retry", "examples.recoverable:workflow", "missing", "--dry-run"),
        ):
            self.assertEqual(self.invoke(*args)[0], 2)
            self.assertFalse(Path(self.db).exists())
