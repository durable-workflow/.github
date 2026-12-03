from contextlib import contextmanager, nullcontext, redirect_stdout
from copy import deepcopy
from hashlib import sha256
import importlib.util
import io
import json
from pathlib import Path
from subprocess import CompletedProcess, TimeoutExpired
import tempfile
import unittest
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("failure_matrix", ROOT / "conformance/failures/pairwise/run.py")
matrix = importlib.util.module_from_spec(spec)
spec.loader.exec_module(matrix)
FIXTURE = json.loads(matrix.FIXTURE.read_text())
EXPECTED = next(case["expected"] for case in FIXTURE["application_cases"] if case["id"] == matrix.CASE)


def example():
    observation = {key: value for key, value in EXPECTED.items() if key != "details"}
    receipt = {"workflow_id": "sample", "run_id": "run", "observed": {**observation, "details_value": 7}}
    failure = {**observation, "attempt_number": 1, "exception": {"details": EXPECTED["details"]}}
    export = {
        "workflow": {"run_id": "run"},
        "history_events": [
            {"type": "ActivityStarted", "payload": {}},
            {"event_type": "ActivityFailed", "payload": failure},
            {"type": "WorkflowCompleted", "payload": {}},
        ],
    }
    return deepcopy(receipt), deepcopy(export)


class FailureEnvelopePairwiseTest(unittest.TestCase):
    def test_normative_failure_matches_export_and_catch(self):
        receipt, export = example()
        result = matrix.check_cell(receipt, export, EXPECTED)
        self.assertEqual(result["committed"], EXPECTED)
        self.assertEqual(result["attempts"], 1)

    def test_rejects_changed_run_retry_and_failure_fields(self):
        changes = (
            (lambda r, e: e["workflow"].update(run_id="different"), "run identity"),
            (lambda r, e: e["history_events"].pop(), "exactly one WorkflowCompleted"),
            (lambda r, e: e["history_events"].append({"type": "ActivityRetryScheduled", "payload": {}}), "scheduled a retry"),
            (lambda r, e: e["history_events"][1]["payload"].update(attempt_number=2), "terminal activity attempt"),
            (lambda r, e: e["history_events"][1]["payload"]["exception"].clear(), "committed failure envelope"),
            (lambda r, e: e["history_events"][1]["payload"].update(non_retryable=1), "committed failure envelope"),
            (lambda r, e: r["observed"].update(details_value=8), "SDK workflow catch"),
        )
        for change, message in changes:
            with self.subTest(message=message):
                receipt, export = example()
                change(receipt, export)
                with self.assertRaisesRegex(RuntimeError, message):
                    matrix.check_cell(receipt, export, EXPECTED)

    def test_reads_artifacts_and_rejects_version_commands_and_bytes(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            artifact = root / "package"
            artifact.write_bytes(b"published fixture")
            config = {"rust": {"version": "1.0.0", "artifact": str(artifact), "argv": ["fixture"]}}
            path = root / "adapters.json"
            path.write_text(json.dumps(config))
            with patch.object(matrix, "PACKAGES", {"rust": ("1.0.0", sha256(artifact.read_bytes()).hexdigest())}):
                self.assertEqual(matrix.load_adapters(path), config)
                for field, value, message in (
                    ("version", "2.0.0", "wrong package identity"),
                    ("argv", ["fixture", ""], "invalid adapter command"),
                ):
                    with self.subTest(field=field):
                        path.write_text(json.dumps({"rust": {**config["rust"], field: value}}))
                        with self.assertRaisesRegex(ValueError, message):
                            matrix.load_adapters(path)
                path.write_text(json.dumps(config))
                artifact.write_bytes(b"updated fixture")
                with self.assertRaisesRegex(ValueError, "wrong package identity"):
                    matrix.load_adapters(path)
                path.write_text("{}")
                with self.assertRaisesRegex(ValueError, "all four"):
                    matrix.load_adapters(path)

    def test_cell_uses_distinct_queues_and_exports_the_started_run(self):
        launched = []

        @contextmanager
        def start_worker(adapter, role, queue, *_):
            launched.append((adapter, role, queue))
            yield

        def invoke(adapter, _, command, *args):
            receipt, export = example()
            if command == "run":
                self.assertEqual(adapter, "receiver")
                self.assertEqual(args[:2], (launched[1][2], launched[0][2]))
                self.assertNotEqual(args[0], args[1])
                receipt["workflow_id"] = args[2]
                return receipt
            self.assertEqual((adapter, command, args), ("rust", "export", (launched[0][2].removesuffix("-activity"), "run")))
            return export

        adapters = {"go": "producer", "php": "receiver", "rust": "rust"}
        with patch.object(matrix, "worker", start_worker), patch.object(matrix, "invoke", invoke):
            self.assertEqual(matrix.run_cell("go", "php", adapters, {}, Path("."), EXPECTED)["attempts"], 1)
        self.assertEqual([(adapter, role) for adapter, role, _ in launched],
                         [("producer", "activity"), ("receiver", "workflow")])

    def test_worker_termination_and_invocation_error(self):
        with tempfile.TemporaryDirectory() as name:
            log = Path(name) / "worker.log"
            process = MagicMock()
            process.poll.return_value = None
            process.wait.side_effect = [TimeoutExpired("fixture", 30), 0]
            with patch.object(matrix.subprocess, "Popen", return_value=process):
                with matrix.worker({"argv": ["fixture"]}, "activity", "queue", {}, log):
                    self.assertTrue(log.is_file())
            process.terminate.assert_called_once()
            process.kill.assert_called_once()

        with patch.object(matrix.subprocess, "run", return_value=CompletedProcess([], 1, "")):
            with self.assertRaisesRegex(RuntimeError, "adapter run exited 1"):
                matrix.invoke({"argv": ["fixture"]}, {}, "run")
        with patch.object(matrix.subprocess, "run", return_value=CompletedProcess([], 0, "{}")):
            self.assertEqual(matrix.invoke({"argv": ["fixture"]}, {}, "run"), {})

    def test_native_checks_loopback_and_stops_the_container(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            for address in ("127.0.0.1:45678", "0.0.0.0:45678"):
                with (
                    patch.object(matrix, "execute", side_effect=[None, CompletedProcess([], 0, address)]),
                    patch.object(matrix, "urlopen", return_value=nullcontext()),
                    patch.object(matrix.subprocess, "run") as stop,
                ):
                    if address.startswith("127."):
                        with matrix.native(root, "fixture") as env:
                            self.assertEqual(env["DW_REPLAY_ENDPOINT"], f"http://{address}")
                            self.assertEqual(Path(env["DW_REPLAY_TOKEN_FILE"]).stat().st_mode & 0o777, 0o600)
                    else:
                        with self.assertRaisesRegex(RuntimeError, "did not map to loopback"):
                            with matrix.native(root, "fixture"):
                                self.fail("unexpected runtime address")
                    stop.assert_called_once()

    def test_receipt_keeps_unsupported_go_receivers_out_of_passes(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            output = root / "receipt.json"
            args = ["run.py", "config.json", "--work", str(root), "--receipt", str(output),
                    "--container-prefix", "fixture"]
            with (
                patch("sys.argv", args),
                patch.object(matrix, "load_adapters", return_value={}),
                patch.object(matrix, "native", return_value=nullcontext({})),
                patch.object(matrix, "run_cell", return_value={"attempts": 1}) as run,
                redirect_stdout(io.StringIO()),
            ):
                matrix.main()
            result = json.loads(output.read_text())
            self.assertEqual(run.call_count, 9)
            self.assertEqual(set(result["unqualified"]), {"portable_cause", "php->go", "python->go", "rust->go"})
            self.assertEqual(len(result["pairs"]), 9)
