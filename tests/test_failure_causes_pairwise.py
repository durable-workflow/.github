from contextlib import contextmanager, nullcontext, redirect_stdout
from copy import deepcopy
import importlib.util
import io
import json
from pathlib import Path
from subprocess import CompletedProcess
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("failure_causes", ROOT / "conformance/failures/causes/run.py")
runner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runner)
FIXTURE = runner.load_fixture()


def exception(non_retryable):
    return {"type": "ledger.limit_exceeded", "message": "The ledger limit was exceeded", "code": 0,
            "non_retryable": non_retryable, "details": dict(runner.DETAILS),
            "details_payload_codec": "avro", "causes": deepcopy(FIXTURE["causes"])}


def envelope():
    retry = {"retry_after_attempt": 1, "exception": exception(False),
             "retry_policy": {"non_retryable_error_types": ["ledger.storage_busy"]},
             "activity": {"exception": {"type": "ledger.limit_exceeded"}}}
    failure = {"attempt_number": 2, "non_retryable": True, "exception": exception(True), "activity": {}}
    return {
        "schema": runner.ENVELOPE_SCHEMA, "schema_version": 1,
        "integrity": {"checksum": "0" * 64},
        "replay_body": {"workflow": {"run_id": "run"}, "exported_at": "now", "history_events": [
            {"type": "ActivityScheduled", "payload": {}},
            {"type": "ActivityRetryScheduled", "payload": retry},
            {"event_type": "ActivityFailed", "payload": failure},
            {"type": "WorkflowCompleted", "payload": {}},
        ]},
    }


class FailureCausesPairwiseTest(unittest.TestCase):
    def test_fixture_measures_its_encoded_bytes(self):
        self.assertEqual(runner.encoded_bytes(FIXTURE["causes"]), 173)

    def test_accepts_the_retained_retry_and_terminal_events(self):
        body = runner.check_envelope(envelope(), "run", FIXTURE)
        self.assertEqual(body["workflow"]["run_id"], "run")

    def test_absent_retry_flag_means_retryable(self):
        document = envelope()
        del document["replay_body"]["history_events"][1]["payload"]["exception"]["non_retryable"]
        runner.check_envelope(document, "run", FIXTURE)

    def test_rejects_changed_envelopes_and_events(self):
        def events(document):
            return document["replay_body"]["history_events"]

        changes = (
            (lambda d: d.update(extra=True), "four-member"),
            (lambda d: d.update(schema_version=2), "envelope revision"),
            (lambda d: d["replay_body"]["workflow"].update(run_id="other"), "run identity"),
            (lambda d: events(d).pop(1), "one ActivityRetryScheduled"),
            (lambda d: events(d).append(deepcopy(events(d)[2])), "one ActivityFailed"),
            (lambda d: events(d)[1]["payload"]["exception"]["causes"].reverse(), "ActivityRetryScheduled causes"),
            (lambda d: events(d)[2]["payload"]["exception"]["causes"].pop(), "ActivityFailed causes"),
            (lambda d: events(d)[2]["payload"]["exception"].pop("causes"), "ActivityFailed causes"),
            (lambda d: events(d)[1]["payload"]["exception"].update(non_retryable=True), "ActivityRetryScheduled flag"),
            (lambda d: events(d)[2]["payload"]["exception"].update(type="ledger.storage_busy"), "outer exception"),
            (lambda d: events(d)[2]["payload"]["exception"]["details"].update(blob="AA=="), "Avro details"),
            (lambda d: events(d)[2]["payload"].update(attempt_number=3), "terminal attempt"),
            (lambda d: events(d)[1]["payload"]["retry_policy"].update(non_retryable_error_types=[]), "retry policy"),
            (lambda d: events(d)[1]["payload"]["activity"]["exception"].update(causes=[]), "snapshot copied"),
        )
        for change, message in changes:
            with self.subTest(message=message):
                document = envelope()
                change(document)
                with self.assertRaisesRegex(RuntimeError, message):
                    runner.check_envelope(document, "run", FIXTURE)

    def test_export_bodies_compare_without_export_time(self):
        first = envelope()["replay_body"]
        second = {**deepcopy(first), "exported_at": "later"}
        self.assertEqual(runner.without_export_time(first), runner.without_export_time(second))

    def test_adapters_need_an_absolute_command_and_version(self):
        with tempfile.TemporaryDirectory() as work:
            path = Path(work) / "adapters.json"
            executable = str(Path(__file__).resolve())
            path.write_text(json.dumps({"php": {"argv": [executable], "version": "1"},
                                        "rust": {"argv": [executable], "version": "2"}}))
            self.assertEqual(set(runner.load_adapters(path)), {"php", "rust"})
            for adapters in (
                {"php": {"argv": [executable], "version": "1"}},
                {"php": {"argv": ["php"], "version": "1"}, "rust": {"argv": [executable], "version": "2"}},
                {"php": {"argv": [executable]}, "rust": {"argv": [executable], "version": "2"}},
                {"java": {"argv": [executable], "version": "1"}, "rust": {"argv": [executable], "version": "2"}},
            ):
                path.write_text(json.dumps(adapters))
                with self.assertRaises(ValueError):
                    runner.load_adapters(path)

    def test_checked_in_receipts_cover_every_direction(self):
        four = [sdk for sdk in runner.LANGUAGES if sdk != "typescript"]
        for name, sdks in (("receipt-server-1fe9cad81.json", four), ("receipt-installed-native-3.54.0.json", four),
                           ("receipt-installed-native-3.54.0-go-1.0.0.json", four),
                           ("receipt-installed-native-3.75.1.json", list(runner.LANGUAGES))):
            with self.subTest(receipt=name):
                receipt = json.loads((ROOT / "conformance/failures/causes" / name).read_text())
                runner.validate_receipt(receipt, FIXTURE)
                self.assertEqual(sorted(receipt["sdks"]), sdks)
                self.assertEqual(len(receipt["pairs"]), len(sdks) ** 2)
                self.assertEqual(receipt["runtime"]["settings"]["DW_ENV_AUDIT_STRICT"], "1")

    def test_receipt_requires_every_cell_and_the_full_replay_grid(self):
        adapters = {"php": {"version": "1"}, "rust": {"version": "2"}}
        pairs = [("php", "rust"), ("rust", "php")]
        receipt = {**runner.receipt_identity("image", "sha256:id", "abc", adapters, pairs), "pairs": {}}
        grid = ["php->php", "php->rust", "rust->php", "rust->rust"]
        for producer, consumer in pairs:
            receipt["pairs"][f"{producer}->{consumer}"] = {
                "caught": runner.expected_catch(FIXTURE), "export_replay": list(grid)}
        runner.validate_receipt(receipt, FIXTURE)
        for change, message in (
            (lambda r: r["pairs"].pop("php->rust"), "differ from the selection"),
            (lambda r: r["pairs"].update({"php->rust": {"error": "boom"}}), "php->rust failed"),
            (lambda r: r["pairs"]["rust->php"]["export_replay"].pop(), "replay grid"),
            (lambda r: r["pairs"]["rust->php"]["caught"]["causes"].pop(), "catch"),
        ):
            with self.subTest(message=message):
                changed = deepcopy(receipt)
                change(changed)
                with self.assertRaisesRegex(RuntimeError, message):
                    runner.validate_receipt(changed, FIXTURE)


class Response(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False


def fake_adapters(names):
    return {name: {"argv": [name], "version": f"{name}-1"} for name in names}


class FailureCausesRunnerTest(unittest.TestCase):
    def test_stale_fixture_byte_count_is_refused(self):
        with tempfile.TemporaryDirectory() as name:
            stale = Path(name) / "fixture.json"
            stale.write_text(json.dumps({**FIXTURE, "encoded_causes_bytes": 172}))
            with patch.object(runner, "FIXTURE", stale), self.assertRaisesRegex(RuntimeError, "stale"):
                runner.load_fixture()

    def test_native_requires_the_v1_descriptor_and_passes_the_settings(self):
        descriptor = {"worker_protocol": {"server_capabilities": {"activity_failure_cause_chain": {"version": 1}}}}
        for info, error in ((descriptor, None),
                            ({"worker_protocol": {"server_capabilities": {}}}, "v1 cause descriptor")):
            with (patch.object(runner.pairwise, "native", return_value=nullcontext({"env": 1})) as start,
                  patch.object(runner, "server_json", return_value=info)):
                manager = runner.native(Path("."), "fixture", "image:tag")
                if error is None:
                    with manager as env:
                        self.assertEqual(env, {"env": 1})
                else:
                    with self.assertRaisesRegex(RuntimeError, error), manager:
                        pass
            start.assert_called_once_with(Path("."), "fixture", image="image:tag",
                                          environment=runner.NATIVE_SETTINGS)
        self.assertIn("DW_ENV_AUDIT_STRICT=1", runner.NATIVE_SETTINGS)

    def test_server_json_sends_the_token_and_parses_the_body(self):
        with tempfile.TemporaryDirectory() as name:
            token = Path(name) / "token"
            token.write_text("secret\n")
            env = {"DW_REPLAY_ENDPOINT": "http://127.0.0.1:1", "DW_REPLAY_TOKEN_FILE": str(token)}
            with patch.object(runner, "urlopen", return_value=Response(b'{"ok": true}')) as fetch:
                self.assertEqual(runner.server_json(env, "/api/x"), {"ok": True})
            request = fetch.call_args.args[0]
            self.assertEqual(request.full_url, "http://127.0.0.1:1/api/x")
            self.assertEqual(request.get_header("Authorization"), "Bearer secret")

    def test_invoke_reads_the_last_json_line_and_reports_failures(self):
        adapter = {"argv": ["fixture"]}
        with patch.object(runner.subprocess, "run", return_value=CompletedProcess([], 0, 'log\n{"a": 1}\n{"b": 2}\n')):
            self.assertEqual(runner.invoke(adapter, {}, "run"), {"b": 2})
        with patch.object(runner.subprocess, "run", return_value=CompletedProcess([], 0, "nothing\n")):
            with self.assertRaisesRegex(RuntimeError, "printed no JSON"):
                runner.invoke(adapter, {}, "export")
        with patch.object(runner.subprocess, "run", return_value=CompletedProcess([], 3, "")):
            with self.assertRaisesRegex(RuntimeError, "replay exited 3"):
                runner.invoke(adapter, {}, "replay")

    def run_fake_cell(self, export_change=None, observed_change=None):
        launched = []
        document = envelope()

        @contextmanager
        def start_worker(adapter, role, queue, *_):
            launched.append((adapter["argv"][0], role, queue))
            yield

        def invoke(adapter, _, command, *args):
            if command == "run":
                return {"workflow_id": args[2], "run_id": "run", "observed": runner.expected_catch(FIXTURE)}
            if command == "export":
                exported = deepcopy(document)
                exported["replay_body"]["exported_at"] = adapter["argv"][0]
                if export_change and adapter["argv"][0] == "rust":
                    export_change(exported)
                Path(args[2]).write_text(json.dumps(exported))
                return {"ok": True}
            observed = runner.expected_catch(FIXTURE)
            if observed_change and adapter["argv"][0] == "php":
                observed_change(observed)
            return {"observed": observed}

        with (tempfile.TemporaryDirectory() as name,
              patch.object(runner.pairwise, "worker", start_worker),
              patch.object(runner, "invoke", invoke),
              patch.object(runner, "server_json", return_value=deepcopy(document))):
            cell = runner.run_cell("php", "rust", fake_adapters(["php", "rust"]), {}, Path(name), FIXTURE)
            self.assertTrue(list(Path(name).glob("*-export-native.json")))
        return cell, launched

    def test_cell_runs_both_workers_then_every_export_and_replay(self):
        cell, launched = self.run_fake_cell()
        self.assertEqual([(adapter, role) for adapter, role, _ in launched],
                         [("php", "activity"), ("rust", "workflow")])
        self.assertEqual(cell["export_replay"], ["php->php", "php->rust", "rust->php", "rust->rust"])
        self.assertEqual(cell["attempts"], 2)

    def test_cell_refuses_a_changed_export_body_or_replay(self):
        with self.assertRaisesRegex(RuntimeError, "rust export body"):
            self.run_fake_cell(export_change=lambda d: d["replay_body"].update(extra=1))
        with self.assertRaisesRegex(RuntimeError, "replayed by php"):
            self.run_fake_cell(observed_change=lambda o: o["causes"].reverse())

    def test_pair_selection(self):
        adapters = fake_adapters(["php", "python"])
        self.assertEqual(runner.selected_pairs(None, adapters),
                         [("php", "php"), ("php", "python"), ("python", "php"), ("python", "python")])
        self.assertEqual(runner.selected_pairs(["php:python", "php:python"], adapters), [("php", "python")])
        for requested in (["php:rust"], ["php"], ["php:python:go"]):
            with self.assertRaises(ValueError):
                runner.selected_pairs(requested, adapters)

    def main_with(self, root, cell, extra=()):
        args = ["run.py", "adapters.json", "--image", "native:main", "--server-commit", "abc",
                "--work", str(root), "--container-prefix", "fixture", *extra]
        with (
            patch("sys.argv", args),
            patch.object(runner, "load_adapters", return_value=fake_adapters(["php", "python"])),
            patch.object(runner.pairwise, "execute", return_value=CompletedProcess([], 0, "sha256:id\n")),
            patch.object(runner, "native", return_value=nullcontext({})),
            patch.object(runner, "run_cell", side_effect=cell),
            redirect_stdout(io.StringIO()),
        ):
            runner.main()

    def test_main_runs_every_pair_and_writes_the_receipt(self):
        def cell(producer, consumer, adapters, *_):
            grid = [f"{a}->{b}" for a in adapters for b in adapters]
            return {"run_id": "run", "caught": runner.expected_catch(FIXTURE), "export_replay": grid}

        with tempfile.TemporaryDirectory() as name:
            self.main_with(Path(name), cell)
            receipt = json.loads(next(Path(name).glob("causes-*/receipt.json")).read_text())
        self.assertEqual(len(receipt["pairs"]), 4)
        self.assertEqual(receipt["runtime"]["image_id"], "sha256:id")
        self.assertEqual(receipt["runtime"]["settings"]["DW_ACTIVITY_FAILURE_CAUSES_ENABLED"], "true")

    def test_main_records_a_failed_cell_and_then_fails(self):
        with tempfile.TemporaryDirectory() as name:
            with self.assertRaisesRegex(RuntimeError, "php->python failed: wrong causes"):
                self.main_with(Path(name), RuntimeError("wrong causes"), ["--pair", "php:python"])
            receipt = json.loads(next(Path(name).glob("causes-*/receipt.json")).read_text())
        self.assertEqual(receipt["pairs"], {"php->python": {"error": "wrong causes"}})

    def test_main_refuses_bad_prefixes_and_images(self):
        for extra in (["--container-prefix", "Bad"], ["--image", "bad image"]):
            args = ["run.py", "adapters.json", "--image", "native:main", "--server-commit", "abc",
                    "--work", ".", "--container-prefix", "fixture", *extra]
            with patch("sys.argv", args), redirect_stdout(io.StringIO()), \
                    patch("sys.stderr", io.StringIO()), self.assertRaises(SystemExit):
                runner.main()


if __name__ == "__main__":
    unittest.main()
