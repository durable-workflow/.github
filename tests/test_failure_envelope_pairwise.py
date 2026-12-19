from contextlib import ExitStack, contextmanager, nullcontext, redirect_stderr, redirect_stdout
from copy import deepcopy
from hashlib import sha256
import importlib.util
import io
import json
from pathlib import Path
from shutil import which
import subprocess
from subprocess import CompletedProcess, TimeoutExpired
import tarfile
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("failure_matrix", ROOT / "conformance/failures/pairwise/run.py")
matrix = importlib.util.module_from_spec(spec)
spec.loader.exec_module(matrix)
probe_spec = importlib.util.spec_from_file_location("python_identity", matrix.PYTHON_IDENTITY)
python_identity = importlib.util.module_from_spec(probe_spec)
probe_spec.loader.exec_module(python_identity)
FIXTURE = json.loads(matrix.FIXTURE.read_text())
EXPECTED = next(case["expected"] for case in FIXTURE["application_cases"] if case["id"] == matrix.CASE)
RECEIPT = ROOT / "conformance/failures/pairwise/installed-native-3.53.0.json"
TYPESCRIPT_RECEIPT = ROOT / "conformance/failures/pairwise/installed-native-3.69.0-typescript.json"
FULL_TYPESCRIPT_RECEIPT = ROOT / "conformance/failures/pairwise/installed-native-3.69.0.json"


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


def typescript_package(root):
    """A git checkout with src/, package.json and the adapter, and a tarball packed from its commit."""
    checkout = root / "sdk-typescript"
    (checkout / "src").mkdir(parents=True)
    (checkout / "src" / "index.ts").write_text("export const value = 1;\n")
    (checkout / "package.json").write_text('{"name": "@durable-workflow/sdk", "version": "0.0.0"}\n')
    for name in matrix.TYPESCRIPT_ADAPTER_FILES:
        (checkout / name).parent.mkdir(parents=True, exist_ok=True)
        (checkout / name).write_text(f"// {name}\n")
    git = ["git", "-C", str(checkout), "-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid"]
    subprocess.run([*git, "init", "-q"], check=True)
    subprocess.run([*git, "add", "-A"], check=True)
    subprocess.run([*git, "commit", "-q", "-m", "fixture"], check=True)
    revision = subprocess.run([*git, "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()
    tarball = root / "durable-workflow-sdk.tgz"
    with tarfile.open(tarball, "w:gz") as archive:
        for name in ("src/index.ts", "package.json"):
            archive.add(checkout / name, f"package/{name}")
        built = root / "index.js"
        built.write_text("export const value = 1;\n")
        archive.add(built, "package/dist/index.js")
    installed, sources = matrix.tarball_digests(tarball)
    adapter = {"version": "0.0.0", "artifact": str(tarball), "source_revision": revision,
               "source_checkout": str(checkout), "argv": [str(built), str(checkout / matrix.TYPESCRIPT_ADAPTER)]}
    pins = {"TYPESCRIPT_REVISION": revision, "TYPESCRIPT_SOURCES": sources, "TYPESCRIPT_INSTALLED": installed,
            "TYPESCRIPT_PACKAGE": ("0.0.0", sha256(tarball.read_bytes()).hexdigest())}
    return adapter, pins


def example_cell(producer, consumer, *_):
    return {"run_id": "0" * 26, "attempts": 1, "committed": EXPECTED,
            "caught": matrix.expected_catch(EXPECTED),
            "installed": {"producer": matrix.IDENTITIES[producer], "consumer": matrix.IDENTITIES[consumer]}}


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
            config = {"rust": {"version": "1.0.0", "artifact": str(artifact), "argv": [str(artifact)]}}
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
        with (patch.object(matrix, "worker", start_worker), patch.object(matrix, "invoke", invoke),
              patch.object(matrix, "installed_identity", side_effect=lambda language, *_: matrix.IDENTITIES[language])):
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
                        manager = matrix.native(root, "fixture")
                        with ExitStack() as stack, self.assertRaisesRegex(RuntimeError, "did not map to loopback"):
                            stack.enter_context(manager)
                    stop.assert_called_once()

    def test_native_readiness_timeout_still_cleans_up(self):
        with (
            tempfile.TemporaryDirectory() as name,
            patch.object(matrix, "execute", side_effect=[None, CompletedProcess([], 0, "127.0.0.1:45678")]),
            patch.object(matrix, "urlopen", side_effect=ConnectionResetError),
            patch.object(matrix.time, "monotonic", side_effect=[0, 31]),
            patch.object(matrix.subprocess, "run") as stop,
        ):
            manager = matrix.native(Path(name), "fixture")
            with ExitStack() as stack, self.assertRaisesRegex(RuntimeError, "did not become ready"):
                stack.enter_context(manager)
            stop.assert_called_once()

    def test_go_build_identity_refuses_missing_sum_or_replacement(self):
        expected = matrix.IDENTITIES["go"]
        valid = f"\tdep\t{matrix.GO_MODULE}\t{expected['version']}\t{expected['sum']}\n"
        process = CompletedProcess([], 0, valid)
        with patch.object(matrix, "execute", return_value=process):
            self.assertEqual(matrix.installed_identity("go", {"argv": ["/fixture"]}, {}), expected)
        for output in ("", valid + "\t=>\t./local\n", f"\tdep\t{matrix.GO_MODULE}\t(devel)\n"):
            with self.subTest(output=output), patch.object(matrix, "execute", return_value=CompletedProcess([], 0, output)):
                with self.assertRaises(RuntimeError):
                    matrix.installed_identity("go", {"argv": ["/fixture"]}, {})

    def test_installed_identity_probes_the_configured_commands(self):
        for language in ("python", "php", "rust"):
            adapter = {"argv": ["/fixture"], "artifact": "/fixture-archive"}
            expected = matrix.IDENTITIES[language]
            with self.subTest(language=language), patch.object(matrix, "invoke", return_value=expected) as probe:
                self.assertEqual(matrix.installed_identity(language, adapter, {}), expected)
                if language == "python":
                    probe.assert_called_once_with({"argv": ["/fixture", "-I", str(matrix.PYTHON_IDENTITY)]}, {})
                elif language == "php":
                    probe.assert_called_once_with(adapter, {"DW_MATRIX_PACKAGE_ARCHIVE": "/fixture-archive"}, "identity")
                else:
                    probe.assert_called_once_with(adapter, {}, "identity")
            with patch.object(matrix, "invoke", return_value={**expected, "version": "0.0.0"}):
                with self.assertRaisesRegex(RuntimeError, "installed SDK identity"):
                    matrix.installed_identity(language, adapter, {})
        package = MagicMock(version="2.39.0")
        with (
            tempfile.TemporaryDirectory() as name,
            patch.object(python_identity, "distribution", return_value=package),
        ):
            root = Path(name)
            entry = root / "__init__.py"
            entry.write_text("# fixture\n")
            package.locate_file.return_value = root
            for direct_url in (None, '{"dir_info":{"editable":true}}', '{"dir_info":{}}', '{}'):
                with (self.subTest(direct_url=direct_url),
                      patch.object(python_identity, "find_spec", return_value=SimpleNamespace(origin=str(entry)))):
                    package.read_text.return_value = direct_url
                    identity = python_identity.installed_identity()
                    self.assertEqual(identity, {"version": "2.39.0", "index_install": direct_url is None,
                                                "sources_sha256": python_identity.source_digest(root)})
                    if direct_url is not None:
                        with patch.object(matrix, "invoke", return_value=identity):
                            with self.assertRaisesRegex(RuntimeError, "python installed SDK identity"):
                                matrix.installed_identity("python", {"argv": ["/fixture"]}, {})
            with patch.object(python_identity, "find_spec", return_value=SimpleNamespace(origin=str(root / "other.py"))):
                with self.assertRaisesRegex(ValueError, "outside the installed distribution"):
                    python_identity.installed_identity()

    @unittest.skipUnless(which("php"), "PHP CLI is required to exercise the Composer probe")
    def test_php_source_and_path_installs_are_refused_even_with_the_pinned_reference(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            manifest = root / "composer" / "installed.json"
            manifest.parent.mkdir()
            archive = root / "sdk.zip"
            archive.write_bytes(b"test Composer archive")
            sources = root / "sdk" / "src"
            sources.mkdir(parents=True)
            client = sources / "Client.php"
            client.write_text("<?php namespace DurableWorkflow; final class Client {}")
            autoload = root / "autoload.php"
            autoload.write_text(
                '<?php namespace Composer; final class InstalledVersions {'
                f'public static function getPrettyVersion($name) {{ return "{matrix.PACKAGES["php"][0]}"; }}'
                f'public static function getReference($name) {{ return "{matrix.PHP_REFERENCE}"; }}'
                'public static function getInstallPath($name) { return __DIR__."/sdk"; }'
                '} require __DIR__."/sdk/src/Client.php";',
            )
            fixture = ROOT / "conformance/failures/pairwise/php.php"
            adapter = {"argv": [which("php"), str(fixture), str(autoload)], "artifact": str(archive)}
            manifest_row = f"Client.php\0{sha256(client.read_bytes()).hexdigest()}\n"
            expected = {**matrix.IDENTITIES["php"], "archive_sha256": sha256(archive.read_bytes()).hexdigest(),
                        "sources_sha256": sha256(manifest_row.encode()).hexdigest()}
            for source, dist_type in (("dist", "zip"), ("dist", "path"), ("source", "zip")):
                package = {"name": "durable-workflow/sdk", "installation-source": source,
                           "dist": {"type": dist_type, "reference": matrix.PHP_REFERENCE}}
                manifest.write_text(json.dumps({"packages": [package]}))
                with self.subTest(source=source, dist_type=dist_type), patch.dict(matrix.IDENTITIES, php=expected):
                    if source == "dist" and dist_type == "zip":
                        self.assertEqual(matrix.installed_identity("php", adapter, {}), expected)
                    else:
                        with self.assertRaisesRegex(RuntimeError, "php installed SDK identity"):
                            matrix.installed_identity("php", adapter, {})
            package["installation-source"] = "dist"
            manifest.write_text(json.dumps({"packages": [package]}))
            client.write_text("<?php namespace DurableWorkflow; final class Client { public const FIXTURE = true; }")
            with patch.dict(matrix.IDENTITIES, php=expected):
                with self.assertRaisesRegex(RuntimeError, "php installed SDK identity"):
                    matrix.installed_identity("php", adapter, {})

    def test_archive_source_digest_detects_installed_edits(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            archive = root / "package.zip"
            code = root / "durable_workflow"
            code.mkdir()
            entry = code / "__init__.py"
            entry.write_text("# released fixture\n")
            cache = code / "__pycache__"
            cache.mkdir()
            (cache / "generated.pyc").write_bytes(b"generated")
            with ZipFile(archive, "w") as package:
                package.write(entry, "durable_workflow/__init__.py")
                package.write(entry, "composer-dist-sha/src/__init__.py")
                package.writestr("unrelated.txt", "archive metadata")
            source = matrix.archive_source_digest("python", archive)
            self.assertEqual(source, matrix.archive_source_digest("php", archive))
            self.assertEqual(source, python_identity.source_digest(code))
            entry.write_text("# edited fixture\n")
            self.assertNotEqual(source, python_identity.source_digest(code))
            (code / "linked.py").symlink_to(entry)
            with self.assertRaisesRegex(ValueError, "must be regular files"):
                python_identity.source_digest(code)

    def test_typescript_tarball_sources_match_the_pinned_commit(self):
        with tempfile.TemporaryDirectory() as name:
            adapter, pins = typescript_package(Path(name))
            checkout = Path(adapter["source_checkout"])
            self.assertEqual(matrix.git_source_digest(checkout, pins["TYPESCRIPT_REVISION"]), pins["TYPESCRIPT_SOURCES"])
            with ExitStack() as stack:
                for key, value in pins.items():
                    stack.enter_context(patch.object(matrix, key, value))
                matrix.load_typescript_adapter(adapter)
                changes = (
                    (lambda row: row.update(source_revision="0" * 40), "wrong package identity"),
                    (lambda row: row.update(version="0.0.1"), "wrong package identity"),
                    (lambda row: row.update(source_checkout="relative"), "absolute sdk-typescript source_checkout"),
                    (lambda row: row.update(argv=[row["argv"][0], str(Path(name) / "adapter.ts")]), "checkout's adapter"),
                    (lambda row: row.update(argv=row["argv"][:1]), "checkout's adapter"),
                )
                for change, message in changes:
                    with self.subTest(message=message):
                        altered = deepcopy(adapter)
                        change(altered)
                        with self.assertRaisesRegex(ValueError, message):
                            matrix.load_typescript_adapter(altered)
                (checkout / matrix.TYPESCRIPT_ADAPTER).write_text("// edited after the commit\n")
                with self.assertRaisesRegex(ValueError, "differs from the pinned commit"):
                    matrix.load_typescript_adapter(adapter)
                (checkout / matrix.TYPESCRIPT_ADAPTER).write_text(f"// {matrix.TYPESCRIPT_ADAPTER}\n")
                (checkout / "src" / "index.ts").write_text("export const value = 2;\n")
                subprocess.run(["git", "-C", str(checkout), "-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid",
                                "commit", "-q", "-am", "edited"], check=True)
                edited = subprocess.run(["git", "-C", str(checkout), "rev-parse", "HEAD"], check=True,
                                        capture_output=True, text=True).stdout.strip()
                with patch.object(matrix, "TYPESCRIPT_REVISION", edited):
                    with self.assertRaisesRegex(ValueError, "sources differ from the release commit"):
                        matrix.load_typescript_adapter({**adapter, "source_revision": edited})
                with patch.object(matrix, "TYPESCRIPT_REVISION", "f" * 40):
                    with self.assertRaisesRegex(ValueError, "lacks the pinned commit"):
                        matrix.load_typescript_adapter({**adapter, "source_revision": "f" * 40})
            with patch.object(matrix, "TYPESCRIPT_PACKAGE", pins["TYPESCRIPT_PACKAGE"]), \
                    patch.object(matrix, "TYPESCRIPT_REVISION", pins["TYPESCRIPT_REVISION"]):
                with self.assertRaisesRegex(ValueError, "wrong file tree"):
                    matrix.load_typescript_adapter(adapter)

    def test_typescript_tarball_refuses_entries_outside_the_package(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            entry = root / "index.js"
            entry.write_text("fixture\n")
            for member in ("other/index.js", "package/../index.js"):
                tarball = root / "bad.tgz"
                with tarfile.open(tarball, "w:gz") as archive:
                    archive.add(entry, member)
                with self.subTest(member=member), self.assertRaisesRegex(ValueError, "regular files under package/"):
                    matrix.tarball_digests(tarball)

    def test_typescript_identity_joins_the_installed_digest_to_the_tarball(self):
        with tempfile.TemporaryDirectory() as name:
            adapter, pins = typescript_package(Path(name))
            expected = {"version": "0.0.0", "source_revision": pins["TYPESCRIPT_REVISION"],
                        "tarball_sha256": pins["TYPESCRIPT_PACKAGE"][1], "installed_sha256": pins["TYPESCRIPT_INSTALLED"]}
            observed = {"version": "0.0.0", "installed_sha256": pins["TYPESCRIPT_INSTALLED"]}
            with patch.dict(matrix.IDENTITIES, typescript=expected):
                with patch.object(matrix, "invoke", return_value=observed) as probe:
                    self.assertEqual(matrix.installed_identity("typescript", adapter, {}), expected)
                    probe.assert_called_once_with(adapter, {}, "identity")
                with patch.object(matrix, "invoke", return_value={**observed, "installed_sha256": "0" * 64}):
                    with self.assertRaisesRegex(RuntimeError, "typescript installed SDK identity"):
                        matrix.installed_identity("typescript", adapter, {})

    def test_load_adapters_requires_typescript_only_on_its_runtime(self):
        with tempfile.TemporaryDirectory() as name:
            path = Path(name) / "adapters.json"
            path.write_text(json.dumps({language: {} for language in (*matrix.PACKAGES, "typescript")}))
            with self.assertRaisesRegex(ValueError, "all four installed SDK adapters$"):
                matrix.load_adapters(path)
            path.write_text(json.dumps({language: {} for language in matrix.PACKAGES}))
            with self.assertRaisesRegex(ValueError, "and typescript"):
                matrix.load_adapters(path, typescript=True)

    def test_typescript_matrix_runs_the_eight_typescript_directions_on_its_runtime(self):
        for flags, scope, count in ((["--typescript"], "typescript", 8), ([], "full", 20)):
            with tempfile.TemporaryDirectory() as name, self.subTest(scope=scope):
                root = Path(name)
                args = ["run.py", "config.json", "--work", str(root), "--container-prefix", "fixture",
                        "--native", matrix.TYPESCRIPT_NATIVE_VERSION, *flags]
                with (
                    patch("sys.argv", args),
                    patch.object(matrix, "load_adapters", return_value={}) as load,
                    patch.object(matrix, "native", return_value=nullcontext({})) as start,
                    patch.object(matrix, "run_cell", side_effect=example_cell) as run,
                    redirect_stdout(io.StringIO()),
                ):
                    matrix.main()
                load.assert_called_once_with(Path("config.json"), typescript=True)
                self.assertTrue(start.call_args.kwargs["image"].endswith(matrix.RUNTIMES[matrix.TYPESCRIPT_NATIVE_VERSION]))
                output, = root.glob("failure-matrix-*/receipt.json")
                result = json.loads(output.read_text())
                self.assertEqual(run.call_count, count)
                self.assertEqual(result["scope"], scope)
                self.assertEqual(result["runtime"]["version"], matrix.TYPESCRIPT_NATIVE_VERSION)
                self.assertEqual(result["packages"]["typescript"]["source_revision"], matrix.TYPESCRIPT_REVISION)
                if scope == "typescript":
                    self.assertEqual(set(result["pairs"]), matrix.TYPESCRIPT_PAIRS)
                    self.assertTrue(all("typescript" in pair for pair in result["pairs"]))
                matrix.validate_receipt(result)
        for flags in (["--typescript"], ["--pair", "typescript:go"]):
            with self.subTest(flags=flags), patch("sys.argv", ["run.py", "config.json", "--work", "w", "--container-prefix", "fixture", *flags]):
                with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                    matrix.main()

    def test_typescript_receipt_rejects_other_runtimes_and_selections(self):
        pairs = {pair: deepcopy(example_cell(*pair.split("->"))) for pair in matrix.TYPESCRIPT_PAIRS}
        receipt = {**matrix.receipt_identity("typescript", matrix.TYPESCRIPT_PAIRS, matrix.TYPESCRIPT_NATIVE_VERSION),
                   "pairs": pairs, "unqualified": {"portable_cause": matrix.CAUSE_GAP}}
        matrix.validate_receipt(receipt)
        changes = (
            (lambda row: row["selected_pairs"].remove("typescript->go"), "all 8 TypeScript directions"),
            (lambda row: row["runtime"].update(version=matrix.NATIVE_VERSION), "runs on the TypeScript Native"),
            (lambda row: row["runtime"].update(version="0.0.0"), "unknown Native runtime"),
            (lambda row: row["packages"]["typescript"].update(source_revision="0" * 40), "receipt metadata"),
            (lambda row: row["pairs"]["typescript->go"]["installed"]["producer"].update(installed_sha256="0" * 64), "typescript->go receipt"),
            (lambda row: row.update(selected_pairs=sorted([*row["selected_pairs"], "go->php"])), "all 8 TypeScript directions"),
        )
        for change, message in changes:
            with self.subTest(message=message):
                altered = deepcopy(receipt)
                change(altered)
                with self.assertRaisesRegex(RuntimeError, message):
                    matrix.validate_receipt(altered)

    def test_full_matrix_runs_all_directions_including_go_receivers(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            args = ["run.py", "config.json", "--work", str(root), "--container-prefix", "fixture"]
            with (
                patch("sys.argv", args),
                patch.object(matrix, "load_adapters", return_value={}),
                patch.object(matrix, "native", return_value=nullcontext({})),
                patch.object(matrix, "run_cell", side_effect=example_cell) as run,
                redirect_stdout(io.StringIO()),
            ):
                matrix.main()
            output, = root.glob("failure-matrix-*/receipt.json")
            result = json.loads(output.read_text())
            self.assertEqual(run.call_count, 12)
            self.assertEqual(result["scope"], "full")
            self.assertEqual(result["unqualified"], {"portable_cause": matrix.CAUSE_GAP})
            self.assertEqual(set(result["pairs"]), matrix.ALL_PAIRS)

    def test_partial_run_is_labeled_and_failed_cells_report_the_direction(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            args = ["run.py", "config.json", "--work", str(root), "--container-prefix", "fixture",
                    "--pair", "php:go"]
            with (
                patch("sys.argv", args),
                patch.object(matrix, "load_adapters", return_value={}),
                patch.object(matrix, "native", return_value=nullcontext({})),
                patch.object(matrix, "run_cell", side_effect=example_cell),
                redirect_stdout(io.StringIO()),
            ):
                matrix.main()
            output, = root.glob("failure-matrix-*/receipt.json")
            result = json.loads(output.read_text())
            self.assertEqual(result["scope"], "partial")
            self.assertEqual(result["selected_pairs"], ["php->go"])
            self.assertEqual(list(result["pairs"]), ["php->go"])
            with (
                patch("sys.argv", args),
                patch.object(matrix, "load_adapters", return_value={}),
                patch.object(matrix, "native", return_value=nullcontext({})),
                patch.object(matrix, "run_cell", side_effect=RuntimeError("wrong envelope")),
            ):
                with self.assertRaisesRegex(RuntimeError, "php->go: wrong envelope"):
                    matrix.main()

    def test_checked_in_typescript_receipts_pin_the_tarball_and_commit(self):
        for path, scope, count in ((TYPESCRIPT_RECEIPT, "typescript", 8), (FULL_TYPESCRIPT_RECEIPT, "full", 20)):
            with self.subTest(receipt=path.name):
                result = json.loads(path.read_text())
                matrix.validate_receipt(result)
                self.assertEqual((result["scope"], len(result["pairs"])), (scope, count))
                self.assertEqual(result["runtime"]["version"], matrix.TYPESCRIPT_NATIVE_VERSION)
                self.assertEqual(result["packages"]["typescript"]["source_revision"], matrix.TYPESCRIPT_REVISION)
                for pair, cell in result["pairs"].items():
                    producer, consumer = pair.split("->")
                    for role, language in (("producer", producer), ("consumer", consumer)):
                        if language == "typescript":
                            self.assertEqual(cell["installed"][role], matrix.IDENTITIES["typescript"])
                altered = deepcopy(result)
                altered["packages"]["typescript"]["artifact_sha256"] = "0" * 64
                with self.assertRaisesRegex(RuntimeError, "receipt metadata"):
                    matrix.validate_receipt(altered)

    def test_checked_in_receipt_is_full_and_rejects_invalid_claims(self):
        result = json.loads(RECEIPT.read_text())
        matrix.validate_receipt(result)
        changes = (
            (lambda row: row["selected_pairs"].pop(), "select all 12"),
            (lambda row: row["pairs"].pop("php->go"), "directions differ from the selection"),
            (lambda row: row["unqualified"].update({"php->go": "receiver unavailable"}), "open qualification gaps"),
            (lambda row: row["unqualified"].pop("portable_cause"), "open qualification gaps"),
            (lambda row: row["packages"]["rust"].update(version="0.0.0"), "receipt metadata"),
            (lambda row: row["pairs"]["go->rust"].update(run_id="/home/fixture"), "is not portable"),
            (lambda row: row["pairs"]["go->rust"].update(extra="field"), "go->rust receipt"),
            (lambda row: row["pairs"]["go->rust"]["installed"]["producer"].update(sum="invalid"), "go->rust receipt"),
        )
        for change, message in changes:
            with self.subTest(message=message):
                altered = deepcopy(result)
                change(altered)
                with self.assertRaisesRegex(RuntimeError, message):
                    matrix.validate_receipt(altered)
        partial = {**matrix.receipt_identity("partial", {"rust->go"}), "unqualified": {"portable_cause": matrix.CAUSE_GAP},
                   "pairs": {"rust->go": result["pairs"]["rust->go"]}}
        matrix.validate_receipt(partial, allow_partial=True)
        with self.assertRaisesRegex(RuntimeError, "full installed"):
            matrix.validate_receipt(partial)
