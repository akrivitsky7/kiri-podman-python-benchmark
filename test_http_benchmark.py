"""Regression tests for lifecycle recovery and Test C; no engine or registry required."""
import contextlib
import io
import json
import socket
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import compare_kiri_podman_vms as bench


def clean_audit(engine=None, prefix=None, *, phase="standalone", **kwargs):
    return {"status": "clean", "phase": phase, "engines": {
        name: {"status": "clean", "containers": [], "networks": [], "errors": []}
        for name in ("kiri", "podman")}}


class HTTPTests(unittest.TestCase):
    def setUp(self):
        self.token = "a" * 32
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            self.port = sock.getsockname()[1]
        self.server = subprocess.Popen([sys.executable, "-c", bench.HTTP_SERVER_CODE,
                                        self.token, str(self.port)],
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(self.stop_server)
        bench.wait_http("127.0.0.1", self.port, self.token.encode())

    def stop_server(self):
        self.server.terminate()
        try:
            self.server.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.server.kill()
            self.server.wait()

    def test_request_and_phases(self):
        result = bench.host_http_benchmark("127.0.0.1", self.port, self.token.encode(), 1, 3)
        self.assertEqual(result["count"], 3)
        self.assertEqual(set(result["phases"]), {"lookup_ms", "tcp_connect_ms", "response_headers_ms"})

    def test_wrong_response_rejected(self):
        with self.assertRaises(ValueError):
            bench.http_request("127.0.0.1", self.port, b"b" * 32)

    def test_embedded_client(self):
        output = subprocess.check_output([sys.executable, "-c", bench.client_program(),
                                          "localhost", str(self.port), self.token, "1", "3"], text=True)
        self.assertEqual(bench.http_statistics(json.loads(output), 3)["count"], 3)

    def test_named_proxy_and_wrong_host(self):
        with bench.reference_proxy("test.localhost", self.port) as port:
            authority = f"test.localhost:{port}"
            result = bench.http_request("127.0.0.1", port, self.token.encode(), authority=authority)
            self.assertGreater(result["total_ms"], 0)
            with self.assertRaises(ValueError):
                bench.http_request("127.0.0.1", port, self.token.encode(), authority="other.localhost")
        with socket.socket() as sock:
            self.assertNotEqual(sock.connect_ex(("127.0.0.1", port)), 0)


class SuiteTests(unittest.TestCase):
    sample = {"lookup_ms": 0.1, "tcp_connect_ms": 0.2,
              "response_headers_ms": 0.4, "total_ms": 0.5}
    image_id = "sha256:" + "a" * 64

    def fake_suite(self, engine, failure=False, c3_failure=False, runs=1, warmups=1, cleanup_timeout=False, http_runs=2):
        prefix = [engine]
        commands = []
        def execute(command, *args, **kwargs):
            args = command[len(prefix):]
            commands.append(args)
            if args[:2] == ["image", "inspect"]:
                output = json.dumps([{"Id": self.image_id, "RepoDigests": ["x@" + self.image_id]}])
            elif args[0] == "port":
                output = "127.0.0.1:12345\n"
            elif cleanup_timeout and args[:2] == ["rm", "-f"] and args[2].endswith("-web"):
                raise subprocess.TimeoutExpired(command, 30)
            elif args[:2] == ["ps", "-a"]:
                output = "postgres-podman\n"
            elif args[0] == "run" and "-d" not in args:
                if failure:
                    raise RuntimeError("client failed")
                output = json.dumps([self.sample] * http_runs)
            else:
                output = ""
            return subprocess.CompletedProcess(command, 0, stdout=output, stderr="")
        def readiness(host, port, token, *, authority=None):
            if authority and c3_failure:
                raise RuntimeError("router unavailable")
        @contextlib.contextmanager
        def proxy(*args):
            yield 12346
        with patch.object(bench, "execute", side_effect=execute), \
                patch.object(bench, "wait_http", side_effect=readiness), \
                patch.object(bench, "host_http_benchmark", return_value=bench.http_statistics([self.sample]*http_runs, http_runs)), \
                patch.object(bench, "reference_proxy", side_effect=proxy), \
                contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()):
            if failure:
                with self.assertRaisesRegex(RuntimeError, "client failed"):
                    bench.run_http_suite(engine, prefix, runs, warmups, http_runs, bench.HTTP_IMAGE, 80, env={})
                result = None
            else:
                result = bench.run_http_suite(engine, prefix, runs, warmups, http_runs, bench.HTTP_IMAGE, 80, env={})
        self.suite_output = out.getvalue()
        return result, commands

    def test_kiri_route_without_publish_and_cleanup(self):
        (stats, config), commands = self.fake_suite("kiri")
        self.assertEqual(config["c3_status"], "ok")
        self.assertEqual(set(stats), {"http_startup", "http_container_name", "http_published_port", "http_host_name"})
        starts = [c for c in commands if c[0] == "run"]
        route = [c for c in starts if c[c.index("--name")+1].endswith("-route")][0]
        self.assertNotIn("-p", route)
        self.assertTrue(all("--pull=never" in c and self.image_id in c for c in starts))
        self.assertEqual(commands[-1][:2], ["network", "rm"])
        self.assertEqual(sum(c[:2] == ["rm", "-f"] for c in commands), len(starts))

    def test_final_cleanup_timeout_recovers_and_keeps_sample_count(self):
        (stats, config), commands = self.fake_suite("podman", runs=3, warmups=1,
                                                    cleanup_timeout=True)
        self.assertEqual(stats["http_startup"]["count"], 1)
        self.assertEqual(config["cleanup_recovery"][0]["status"], "recovered")
        self.assertEqual(len([c for c in commands if c[:2] == ["ps", "-a"]]), 1)
        self.assertEqual(config["c3_status"], "ok")

    def test_recovered_http_results_not_ranked(self):
        (stats, config), _ = self.fake_suite("podman", cleanup_timeout=True)
        (a_stats, a_cfg), _ = self.fake_suite("kiri")
        with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()):
            bench.compare_http_results({"engine": "kiri", "http_test": a_cfg, "benchmarks": a_stats},
                                       {"engine": "podman", "http_test": config, "benchmarks": stats},
                                       ["Kiri", "Podman"])
        for prefix in ("C1 startup", "C2 container", "Published port", "C3 host"):
            self.assertTrue(next(line for line in out.getvalue().splitlines()
                                 if line.startswith(prefix)).endswith("N/A"))

    def test_podman_reference_route(self):
        (stats, config), commands = self.fake_suite("podman")
        self.assertEqual(config["c3_route"], "python_reference_proxy")
        self.assertEqual(stats["http_container_name"]["count"], 2)
        self.assertFalse(any(c[0] == "run" and "-d" in c and "-p" not in c for c in commands))

    def test_c3_failure_preserves_other_measurements(self):
        (stats, config), commands = self.fake_suite("kiri", c3_failure=True)
        self.assertEqual(config["c3_status"], "failed")
        self.assertNotIn("http_host_name", stats)
        self.assertIn("http_container_name", stats)
        self.assertEqual(commands[-1][:2], ["network", "rm"])

    def test_client_failure_cleanup(self):
        _, commands = self.fake_suite("podman", failure=True)
        self.assertEqual(commands[-1][:2], ["network", "rm"])
        names = [c[c.index("--name")+1] for c in commands if c[0] == "run"]
        self.assertEqual(set(names), {c[2] for c in commands if c[:2] == ["rm", "-f"]})

    def test_comparison_no_c3_ranking(self):
        (a_stats, a_cfg), _ = self.fake_suite("kiri")
        (b_stats, b_cfg), _ = self.fake_suite("podman")
        with contextlib.redirect_stdout(io.StringIO()) as out:
            bench.compare_http_results({"engine": "kiri", "http_test": a_cfg, "benchmarks": a_stats},
                                       {"engine": "podman", "http_test": b_cfg, "benchmarks": b_stats},
                                       ["Kiri", "Podman"])
        c3 = next(line for line in out.getvalue().splitlines() if line.startswith("C3 host"))
        self.assertTrue(c3.endswith("N/A"))

    def test_old_schemas_and_missing_http(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "result.json"
            for version in (1, 2):
                path.write_text(json.dumps({"schema_version": version}))
                self.assertEqual(bench.read_results(path)["schema_version"], version)
        with contextlib.redirect_stdout(io.StringIO()) as out:
            bench.compare_http_results({}, {"http_test": {"protocol_version": 1}}, ["Kiri", "Podman"])
        self.assertIn("no HTTP comparison", out.getvalue())

    def test_c1_c2_c3_progress_and_sample_count(self):
        (stats, config), _ = self.fake_suite("kiri", runs=30, warmups=3)
        self.assertEqual(stats["http_startup"]["count"], 1)
        self.assertEqual(config["startup_warmups"], 0)
        self.assertEqual(config["startup_samples"], 1)
        lines = [line.strip() for line in self.suite_output.splitlines()]
        starts = [next(i for i, line in enumerate(lines) if line.startswith(label))
                  for label in ("C1 startup/readiness: starting", "C2 container-name HTTP: 3 warm-up",
                                "Published-port baseline: 3 warm-up", "C3 host-name routing (",
                                "Test C: final resource cleanup")]
        self.assertEqual(starts, sorted(starts))
        self.assertTrue(any(line.startswith("C1 startup/readiness: OK") for line in lines))
        self.assertIn("C2 container-name HTTP: 2/2 measured requests OK", lines)
        self.assertIn("C3 host-name routing: 2/2 measured requests OK", lines)
        self.assertFalse(any("C1 warm-up" in line for line in lines))

    def test_persistent_server_lifecycle_independent_of_runs(self):
        for engine, expected_servers in (("kiri", 2), ("podman", 1)):
            with self.subTest(engine=engine):
                (stats, config), commands = self.fake_suite(engine, runs=30, warmups=3, http_runs=100)
                launches = [c for c in commands if c[0] == "run"]
                servers = [c for c in launches if "-d" in c]
                self.assertEqual(len(servers), expected_servers)
                self.assertEqual(len(launches), expected_servers + 1)
                self.assertEqual(sum(c[:2] == ["rm", "-f"] for c in commands), len(launches))
                self.assertGreater(min(i for i, c in enumerate(commands) if c[:2] == ["rm", "-f"]),
                                   max(i for i, c in enumerate(commands) if c[0] == "run"))
                self.assertFalse(any(c[0] == "pull" for c in commands))
                self.assertEqual(stats["http_startup"]["count"], 1)
                self.assertEqual(config["server_lifecycle"], "persistent_per_route")
                for path in ("http_container_name", "http_published_port", "http_host_name"):
                    self.assertEqual(stats[path]["count"], 100)
                if engine == "kiri":
                    self.assertNotEqual(servers[0][-2], servers[1][-2])

    def test_single_start_comparison_is_descriptive_but_c2_comparable(self):
        (a_stats, a_cfg), _ = self.fake_suite("kiri")
        (b_stats, b_cfg), _ = self.fake_suite("podman")
        with contextlib.redirect_stdout(io.StringIO()) as out:
            bench.compare_http_results({"engine": "kiri", "http_test": a_cfg, "benchmarks": a_stats},
                                       {"engine": "podman", "http_test": b_cfg, "benchmarks": b_stats},
                                       ["Kiri", "Podman"])
        for label, ending in (("C1 startup", "N/A"), ("C2 container", "%"),
                              ("Published port", "%"), ("C3 host", "N/A")):
            self.assertTrue(next(line for line in out.getvalue().splitlines()
                                 if line.startswith(label)).endswith(ending))

    def test_mixed_http_protocols_not_compared(self):
        (a_stats, a_cfg), _ = self.fake_suite("kiri")
        (b_stats, b_cfg), _ = self.fake_suite("podman")
        b_cfg["protocol_version"] = 1
        with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()):
            bench.compare_http_results({"engine": "kiri", "http_test": a_cfg, "benchmarks": a_stats},
                                       {"engine": "podman", "http_test": b_cfg, "benchmarks": b_stats},
                                       ["Kiri", "Podman"])
        self.assertTrue(next(line for line in out.getvalue().splitlines()
                             if line.startswith("C2 container")).endswith("N/A"))

    def test_prepare_and_no_pull(self):
        with patch.object(bench, "execute") as execute, \
                patch.object(bench, "inspect_image", return_value={"id": self.image_id}), \
                contextlib.redirect_stdout(io.StringIO()):
            bench.prepare_images(["podman"], env={})
            self.assertEqual([call.args[0] for call in execute.call_args_list],
                             [["podman", "pull", bench.IMAGE], ["podman", "pull", bench.HTTP_IMAGE]])
            execute.reset_mock()
            bench.prepare_images(["podman"], env={}, no_pull=True)
            execute.assert_not_called()
        with patch.object(bench, "execute") as execute, \
                patch.object(bench, "inspect_image", return_value={}), \
                contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaisesRegex(RuntimeError, "Required local image unavailable"):
                bench.prepare_images(["podman"], env={}, no_pull=True)
            execute.assert_not_called()

    def sample_result(self, c3_failure=False):
        (stats, config), _ = self.fake_suite("kiri", c3_failure=c3_failure)
        stats.update({key: bench.calculate_statistics([1.0]) for key in ("ps", "run")})
        return {"schema_version": 3, "runs": 1, "warmups": 1,
                "benchmarks": stats, "http_test": config}

    def test_schema3_roundtrip_and_sample_count(self):
        result = self.sample_result()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "result.json"
            path.write_text(json.dumps(result))
            self.assertEqual(bench.read_results(path), result)
            result["benchmarks"]["http_startup"]["count"] = 2
            path.write_text(json.dumps(result))
            with self.assertRaisesRegex(ValueError, "Sample count mismatch: http_startup"):
                bench.read_results(path)

    def test_legacy_protocol1_repeated_startup_still_readable(self):
        result = self.sample_result()
        result["runs"] = result["http_test"]["runs"] = 3
        result["http_test"]["protocol_version"] = 1
        for key in ("startup_samples", "startup_warmups", "startup_mode", "server_lifecycle"):
            del result["http_test"][key]
        for key in ("ps", "run", "http_startup"):
            result["benchmarks"][key] = bench.calculate_statistics([1.0] * 3)
        bench.validate_sample_counts(result)

    def test_prepare_only_and_no_pull_cli(self):
        with patch.object(bench, "preflight", return_value=(["podman"], {}, {}, {})), \
                patch.object(bench, "prepare_images") as prepare, \
                patch.object(bench, "run_suite") as suite, \
                patch.object(sys, "argv", ["benchmark", "--engine", "podman", "--prepare-only"]), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(bench.main(), 0)
            prepare.assert_called_once()
            suite.assert_not_called()
        with patch.object(bench, "run_suite") as suite, \
                patch.object(sys, "argv", ["benchmark", "--engine", "kiri", "--no-pull"]):
            self.assertEqual(bench.main(), 0)
            self.assertTrue(suite.call_args.kwargs["no_pull"])

    def test_protocol2_startup_count_independent_of_ab_runs(self):
        result = self.sample_result()
        result["runs"] = result["http_test"]["runs"] = 30
        for key in ("ps", "run"):
            result["benchmarks"][key] = bench.calculate_statistics([1.0] * 30)
        bench.validate_sample_counts(result)
        result["http_test"]["startup_samples"] = 30
        with self.assertRaisesRegex(ValueError, "Invalid single-start HTTP configuration"):
            bench.validate_sample_counts(result)

    def test_schema3_rejects_invalid_median(self):
        result = self.sample_result()
        result["benchmarks"]["ps"]["median_ms"] = 2.0
        with self.assertRaisesRegex(ValueError, "Median does not match samples"):
            bench.validate_sample_counts(result)

    def test_schema3_rejects_missing_phase_sample(self):
        result = self.sample_result()
        result["benchmarks"]["http_container_name"]["phases"]["lookup_ms"]["samples_ms"].pop()
        with self.assertRaisesRegex(ValueError, "Sample count mismatch"):
            bench.validate_sample_counts(result)

    def test_schema3_accepts_explicit_c3_failure(self):
        result = self.sample_result(c3_failure=True)
        bench.validate_sample_counts(result)
        result["benchmarks"]["http_host_name"] = result["benchmarks"]["http_container_name"]
        with self.assertRaisesRegex(ValueError, "Failed C3"):
            bench.validate_sample_counts(result)

    def test_legacy_privilege_metadata_has_no_comparison_effect(self):
        base = {"image": bench.IMAGE, "system": {}, "image_metadata": {},
                "engine_routing": {"identity_verified": True}}
        outputs = []
        for a in ({}, {"rootless": None}, {"rootless": False}, {"rootless": True}):
            for b in ({}, {"rootless": None}, {"rootless": False}, {"rootless": True}):
                with contextlib.redirect_stdout(io.StringIO()) as out, \
                        contextlib.redirect_stderr(io.StringIO()) as err:
                    bench.check_comparability(dict(base, engine="kiri", engine_metadata=a),
                                              dict(base, engine="podman", engine_metadata=b))
                outputs.append((out.getvalue(), err.getvalue()))
        self.assertTrue(all(pair == outputs[0] for pair in outputs))
        self.assertEqual(outputs[0][0], "")
        self.assertNotIn("rootless", outputs[0][1].lower())
        self.assertNotIn("privilege", outputs[0][1].lower())

    def test_engine_identity_without_privilege_probes(self):
        cases = (
            ("kiri", ["Server: Kiri\nKiri:\n Version: 0.2.2\n"],
             [["kiri", "version"]], "0.2.2"),
            ("podman", ["podman version 6.2.1", json.dumps({"Client": {"Version": "6.2.1"}})],
             [["podman", "--version"], ["podman", "version", "--format", "json"]], "6.2.1"),
        )
        for engine, responses, expected_commands, version in cases:
            with self.subTest(engine=engine), patch.object(bench, "execute", side_effect=[
                    subprocess.CompletedProcess([], 0, stdout=response, stderr="")
                    for response in responses]) as execute:
                meta = bench.get_engine_metadata(engine, [engine], env={})
                self.assertEqual(meta["engine_version"], version)
                self.assertEqual(meta["verified_identity"].lower(), engine)
                self.assertNotIn("rootless", meta)
                self.assertEqual([call.args[0] for call in execute.call_args_list], expected_commands)

    def test_invalid_sample_rejected(self):
        with self.assertRaises(ValueError):
            bench.http_statistics([dict(self.sample, total_ms=float("nan"))], 1)

    def test_original_commands_and_verify_only(self):
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(bench, "audit_resources", side_effect=clean_audit), \
                patch.object(bench, "preflight", return_value=(["podman", "--remote=false"],
                    {"engine_version": "test", "rootless": True}, {}, {})), \
                patch.object(bench, "get_system_information", return_value={"distribution_pretty_name": "test", "kernel": "test"}), \
                patch.object(bench, "execute"), patch.object(bench, "inspect_image", return_value={}), \
                patch.object(bench, "benchmark", return_value=bench.calculate_statistics([1.0])) as measure, \
                patch.object(bench, "run_http_suite") as http, contextlib.redirect_stdout(io.StringIO()) as out:
            output = Path(directory) / "result.json"
            bench.run_suite("podman", 1, 0, str(output), include_http=False)
            self.assertEqual(measure.call_args_list[0].args[1], ["podman", "--remote=false", "ps"])
            self.assertEqual(measure.call_args_list[1].args[1], ["podman", "--remote=false", "run", "--rm", "--network", "none", "--pull=never", "--name", bench.LIFECYCLE_NAME_PLACEHOLDER, bench.IMAGE, "/bin/true"])
            self.assertEqual(json.loads(output.read_text())["lifecycle_recovery"]["completed_attempt"], 1)
            self.assertNotIn("http_test", json.loads(output.read_text()))
            self.assertNotIn("privilege", out.getvalue().lower())
            self.assertNotIn("rootless", out.getvalue().lower())
            http.assert_not_called()
            with patch.object(sys, "argv", ["benchmark", "--engine", "podman", "--verify-only"]):
                self.assertEqual(bench.main(), 0)
            http.assert_not_called()


class LifecycleRecoveryTests(unittest.TestCase):
    prefix = ["podman", "--remote=false"]
    command = prefix + ["run", "--rm", "--network", "none", "--pull=never",
                        "--name", bench.LIFECYCLE_NAME_PLACEHOLDER, bench.IMAGE, "/bin/true"]

    def exercise(self, times, cleanup=None, warmups=1, runs=2):
        with patch.object(bench, "timed_execute", side_effect=times) as timed, \
                patch.object(bench, "cleanup_lifecycle_container", side_effect=cleanup) as remove, \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.timed, self.remove = timed, remove
            return bench.benchmark_lifecycle(self.prefix, self.command, warmups, runs, env={})

    def test_normal_run_unique_names_and_no_cleanup(self):
        stats, recovery = self.exercise([0.1, 1.0, 2.0])
        self.assertEqual(stats["samples_ms"], [1.0, 2.0])
        self.assertEqual(recovery["timeouts"], [])
        names = [c.args[0][c.args[0].index("--name") + 1] for c in self.timed.call_args_list]
        self.assertEqual(len(set(names)), 3)
        self.remove.assert_not_called()

    def test_timeout_restarts_entire_test_b(self):
        timeout = subprocess.TimeoutExpired(self.command, 120)
        stats, recovery = self.exercise([0.1, 99.0, timeout, 0.2, 2.0, 3.0])
        self.assertEqual(stats["samples_ms"], [2.0, 3.0])
        self.assertEqual(recovery["completed_attempt"], 2)
        self.assertEqual(recovery["discarded_attempts"], 1)
        event = recovery["timeouts"][0]
        self.assertEqual((event["phase"], event["iteration"]), ("measured", 2))
        self.assertEqual(event["container_name"], self.timed.call_args_list[2].args[0][self.command.index(bench.LIFECYCLE_NAME_PLACEHOLDER)])
        self.remove.assert_called_once_with(self.prefix, event["container_name"], env={})
        self.assertEqual(self.timed.call_count, 6)

    def test_repeated_timeout_aborts(self):
        timeout = subprocess.TimeoutExpired(self.command, 120)
        with self.assertRaisesRegex(RuntimeError, "timed out again"):
            self.exercise([timeout, timeout])
        self.assertEqual(self.timed.call_count, 2)
        self.assertEqual(self.remove.call_count, 2)

    def test_cleanup_failure_prevents_retry(self):
        with self.assertRaisesRegex(RuntimeError, "cleanup blocked"):
            self.exercise([subprocess.TimeoutExpired(self.command, 120)],
                          cleanup=RuntimeError("cleanup blocked"))
        self.assertEqual(self.timed.call_count, 1)

    def test_non_timeout_failure_cleans_without_retry(self):
        with self.assertRaisesRegex(RuntimeError, "engine failure"):
            self.exercise([RuntimeError("engine failure")])
        self.assertEqual(self.timed.call_count, 1)
        self.remove.assert_called_once()

    def test_cleanup_already_removed_or_unrelated_names(self):
        name = "kpbench-b-" + "a" * 32
        absent = subprocess.CompletedProcess([], 0, stdout="postgres-podman\n" + name + "-other\n", stderr="")
        with patch.object(bench, "execute", side_effect=[RuntimeError("already removed"), absent]) as execute:
            bench.cleanup_lifecycle_container(self.prefix, name, env={})
            self.assertEqual(execute.call_args_list[0].args[0], self.prefix + ["rm", "-f", name])
            self.assertEqual(execute.call_args_list[1].args[0], self.prefix + ["ps", "-a", "--format", "{{.Names}}"])
        with patch.object(bench, "execute") as execute:
            with self.assertRaises(ValueError):
                bench.cleanup_lifecycle_container(self.prefix, "postgres-podman", env={})
            execute.assert_not_called()

    def test_cleanup_still_present_or_timeout_is_not_safe(self):
        name = "kpbench-b-" + "b" * 32
        present = subprocess.CompletedProcess([], 0, stdout=name + "\n", stderr="")
        with patch.object(bench, "execute", side_effect=[None, present]):
            with self.assertRaisesRegex(RuntimeError, "still exists"):
                bench.cleanup_lifecycle_container(self.prefix, name, env={})
        with patch.object(bench, "execute", side_effect=subprocess.TimeoutExpired([], 30)):
            with self.assertRaisesRegex(RuntimeError, "no retry is safe"):
                bench.cleanup_lifecycle_container(self.prefix, name, env={})

    def test_comparison_timeout_and_mixed_protocols_are_descriptive(self):
        def result(engine, prefix, workload, recovered=False):
            return {"engine": engine, "engine_version": "test", "image": bench.IMAGE,
                    "system": {"hostname": "vm", "kernel": "kernel"},
                    "engine_command_prefix": prefix,
                    "benchmark_commands": {"run": prefix + workload},
                    "benchmarks": {key: bench.calculate_statistics([1.0]) for key in ("ps", "run")},
                    "lifecycle_recovery": {"timeouts": [{}] if recovered else []}}
        new = self.command[len(self.prefix):]
        old = ["run", "--rm", "--network", "none", bench.IMAGE, "/bin/true"]
        a = result("kiri", ["docker"], new)
        for b, expected in ((result("podman", self.prefix, new, True), "a timeout occurred"),
                            (result("podman", self.prefix, old), "command protocols differ")):
            with patch.object(bench, "read_results", side_effect=[a, b]), \
                    contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()):
                bench.compare_results("a.json", "b.json")
            line = next(line for line in out.getvalue().splitlines() if line.startswith("Container execution"))
            self.assertTrue(line.endswith("N/A"))
            self.assertIn(expected, out.getvalue())

    def test_persistent_timeout_does_not_publish_partial_json(self):
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(bench, "audit_resources", side_effect=clean_audit), \
                patch.object(bench, "preflight", return_value=(self.prefix,
                    {"engine_version": "test"}, {}, {})), \
                patch.object(bench, "get_system_information", return_value={
                    "distribution_pretty_name": "test", "kernel": "test"}), \
                patch.object(bench, "execute"), patch.object(bench, "inspect_image", return_value={}), \
                patch.object(bench, "timed_execute", side_effect=[1.0,
                    subprocess.TimeoutExpired(self.command, 120),
                    subprocess.TimeoutExpired(self.command, 120)]), \
                patch.object(bench, "cleanup_lifecycle_container"), \
                patch.object(bench, "run_http_suite") as http, \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            output = Path(directory) / "result.json"
            with self.assertRaisesRegex(RuntimeError, "timed out again"):
                bench.run_suite("podman", 1, 0, str(output))
            self.assertFalse(output.exists())
            http.assert_not_called()

    def test_missing_json_explains_prerequisite(self):
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaisesRegex(FileNotFoundError, "Run that engine to successful completion"):
                bench.read_results(Path(directory) / "missing.json")


class HTTPCleanupRecoveryTests(unittest.TestCase):
    prefix = ["podman", "--remote=false"]
    owner = "kpbench-" + "a" * 16
    name = owner + "-start-21"

    def output(self, value=""):
        return subprocess.CompletedProcess([], 0, stdout=value, stderr="")

    def test_timeout_then_absent(self):
        events = []
        with patch.object(bench, "execute", side_effect=[
                subprocess.TimeoutExpired([], 30), self.output("postgres-podman\n")]) as execute:
            bench.remove_http_resource(self.prefix, self.name, "container", self.owner, events, env={})
        self.assertEqual(events[0]["status"], "recovered")
        self.assertEqual(execute.call_count, 2)

    def test_timeout_present_retry_and_verify(self):
        events = []
        with patch.object(bench, "execute", side_effect=[
                subprocess.TimeoutExpired([], 30), self.output(self.name + "\n"),
                self.output(), self.output("postgres-podman\n")]) as execute:
            bench.remove_http_resource(self.prefix, self.name, "container", self.owner, events, env={})
        self.assertEqual(events[0]["status"], "recovered")
        self.assertEqual(execute.call_args_list[2].args[0], self.prefix + ["rm", "-f", self.name])

    def test_persistent_timeout_bounded(self):
        events = []
        with patch.object(bench, "execute", side_effect=subprocess.TimeoutExpired([], 30)) as execute:
            with self.assertRaisesRegex(RuntimeError, "could not verify absence"):
                bench.remove_http_resource(self.prefix, self.name, "container", self.owner, events, env={})
        self.assertEqual(events[0]["status"], "failed")
        self.assertEqual(execute.call_count, 4)

    def test_network_recovery_and_unrelated_resource_rejected(self):
        events = []
        with patch.object(bench, "execute", side_effect=[
                subprocess.TimeoutExpired([], 30), self.output("podman\n")]) as execute:
            bench.remove_http_resource(self.prefix, self.owner + "-net", "network", self.owner, events, env={})
            self.assertEqual(execute.call_args_list[1].args[0], self.prefix + ["network", "ls", "--format", "{{.Name}}"])
        self.assertEqual(events[0]["status"], "recovered")
        with patch.object(bench, "execute") as execute:
            with self.assertRaises(ValueError):
                bench.remove_http_resource(self.prefix, "postgres-podman", "container", self.owner, [], env={})
            execute.assert_not_called()

    def test_incomplete_diagnostic_preserves_ab_and_cannot_be_compared(self):
        stats = bench.calculate_statistics([1.0])
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(bench, "audit_resources", side_effect=clean_audit), \
                patch.object(bench, "preflight", return_value=(self.prefix, {"engine_version": "test"}, {}, {})), \
                patch.object(bench, "get_system_information", return_value={"distribution_pretty_name": "test", "kernel": "test"}), \
                patch.object(bench, "execute"), patch.object(bench, "inspect_image", return_value={}), \
                patch.object(bench, "benchmark", return_value=stats), \
                patch.object(bench, "run_http_suite", side_effect=RuntimeError("cleanup failed")), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            output = Path(directory) / "result.json"
            with self.assertRaisesRegex(RuntimeError, "cleanup failed"):
                bench.run_suite("podman", 1, 0, str(output))
            self.assertFalse(output.exists())
            diagnostic, = Path(directory).glob("result.json.failed-*.json")
            self.assertEqual(json.loads(diagnostic.read_text())["completed_ab"]["benchmarks"]["run"], stats)
            with self.assertRaisesRegex(ValueError, "Incomplete benchmark diagnostic"):
                bench.read_results(diagnostic)


class ResourceAuditTests(unittest.TestCase):
    prefixes = {"kiri": ["/fake/kiri/docker", "-H", "unix:///run/kiri/docker.sock"],
                "podman": ["/fake/podman", "--remote=false"]}

    def audit(self, outputs, installed=("kiri", "podman"), engine="podman"):
        with patch.object(bench.shutil, "which", side_effect=lambda name: "/fake/" + name if name in installed else None), \
                patch.object(bench.Path, "exists", return_value=False), \
                patch.object(bench, "resolve_engine_command", side_effect=lambda name, *a: self.prefixes[name]), \
                patch.object(bench, "get_engine_metadata") as identity, \
                patch.object(bench, "execute", side_effect=outputs) as execute, \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            report = bench.audit_resources(engine, self.prefixes[engine], env={})
            return report, execute, identity

    @staticmethod
    def output(value=""):
        return subprocess.CompletedProcess([], 0, stdout=value, stderr="")

    def test_both_engines_clean_and_read_only(self):
        report, execute, identity = self.audit([self.output("postgres-kiri\n"), self.output("bridge\nhost\nnone\n"),
                                                self.output("postgres-podman\n"), self.output("podman\n")])
        bench.require_clean_audit(report)
        self.assertEqual(report["engines"]["kiri"]["status"], "clean")
        identity.assert_called_once_with("kiri", self.prefixes["kiri"], env={})
        expected = []
        for prefix in self.prefixes.values():
            expected.extend([prefix + ["ps", "-a", "--format", "{{.Names}}"],
                             prefix + ["network", "ls", "--format", "{{.Name}}"]])
        self.assertEqual([call.args[0] for call in execute.call_args_list], expected)
        self.assertTrue(all(call.args[1] == bench.AUDIT_TIMEOUT for call in execute.call_args_list))

    def test_peer_leftover_blocks_selected_engine(self):
        name = "kpbench-" + "a" * 16 + "-web"
        net = "kpbench-" + "a" * 16 + "-net"
        report, execute, _ = self.audit([self.output("postgres-kiri,/" + name + "\n"), self.output(net),
                                        self.output(), self.output("podman")])
        self.assertEqual(report["engines"]["kiri"]["containers"], [name])
        self.assertEqual(report["engines"]["kiri"]["networks"], [net])
        self.assertEqual(report["status"], "leftovers")
        self.assertEqual(execute.call_count, 4)
        with self.assertRaisesRegex(RuntimeError, "leftovers"):
            bench.require_clean_audit(report)

    def test_reverse_order_detects_podman_leftover(self):
        report, _, identity = self.audit([self.output(), self.output(),
            self.output("kpbench-b-" + "b" * 32), self.output()], engine="kiri")
        self.assertEqual(report["engines"]["podman"]["status"], "leftovers")
        identity.assert_called_once_with("podman", self.prefixes["podman"], env={})

    def test_unavailable_listing_is_not_clean(self):
        report, execute, _ = self.audit([subprocess.TimeoutExpired([], 30), self.output(),
                                        self.output(), self.output()])
        self.assertEqual(report["status"], "unverified")
        self.assertIsNone(report["engines"]["kiri"]["containers"])
        self.assertEqual(execute.call_count, 4)
        with self.assertRaisesRegex(RuntimeError, "unverified"):
            bench.require_clean_audit(report)

    def test_missing_peer_recorded_not_clean(self):
        report, execute, identity = self.audit([self.output(), self.output("podman")], installed=("podman",))
        self.assertEqual(report["engines"]["kiri"]["status"], "not_installed")
        self.assertIsNone(report["engines"]["kiri"]["containers"])
        bench.require_clean_audit(report)
        self.assertEqual(execute.call_count, 2)
        identity.assert_not_called()

    def test_malformed_listing_is_not_clean(self):
        report, _, _ = self.audit([self.output("CONTAINER ID NAMES"), self.output(), self.output(), self.output()])
        self.assertEqual(report["status"], "unverified")

    def test_failed_peer_identity_does_not_query_wrong_endpoint(self):
        with patch.object(bench.shutil, "which", return_value="/fake/engine"), \
                patch.object(bench, "resolve_engine_command", return_value=self.prefixes["kiri"]), \
                patch.object(bench, "get_engine_metadata", side_effect=RuntimeError("wrong engine")), \
                patch.object(bench, "execute", return_value=self.output()) as execute, \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            report = bench.audit_resources("podman", self.prefixes["podman"], env={})
        self.assertEqual(report["status"], "unverified")
        self.assertEqual(execute.call_count, 2)
        self.assertTrue(all(call.args[0][0] == "/fake/podman" for call in execute.call_args_list))

    def run_with_audits(self, pre_status="clean", post_status="clean", fail=False):
        def audit(*args, phase, **kwargs):
            report = clean_audit(phase=phase)
            report["status"] = pre_status if phase == "pre" else post_status
            if report["status"] == "leftovers":
                report["engines"]["kiri"].update(status="leftovers", containers=["kpbench-stale"])
            return report
        events = []
        def audit_record(*args, phase, **kwargs):
            events.append(phase)
            return audit(*args, phase=phase, **kwargs)
        def measure(*args, **kwargs):
            events.append("measurement")
            if fail:
                raise RuntimeError("simulated failure")
            return bench.calculate_statistics([1.0])
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(bench, "preflight", return_value=(self.prefixes["podman"], {"engine_version": "test"}, {}, {})), \
                patch.object(bench, "audit_resources", side_effect=audit_record), \
                patch.object(bench, "get_system_information", return_value={"distribution_pretty_name": "test", "kernel": "test"}), \
                patch.object(bench, "execute", return_value=self.output()), \
                patch.object(bench, "inspect_image", return_value={}), \
                patch.object(bench, "benchmark", side_effect=measure), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            path = Path(directory) / "result.json"
            if pre_status != "clean" or post_status != "clean" or fail:
                with self.assertRaises(RuntimeError):
                    bench.run_suite("podman", 1, 0, str(path), include_http=False)
                self.assertFalse(path.exists())
                diagnostic, = Path(directory).glob("*.failed-*.json")
                payload = json.loads(diagnostic.read_text())
                with self.assertRaisesRegex(ValueError, "Incomplete benchmark diagnostic"):
                    bench.read_results(diagnostic)
            else:
                bench.run_suite("podman", 1, 0, str(path), include_http=False)
                payload = bench.read_results(path)
        return events, payload

    def test_pre_audit_blocks_workload(self):
        events, payload = self.run_with_audits(pre_status="leftovers")
        self.assertEqual(events, ["pre"])
        self.assertEqual(payload["failed_stage"], "pre-benchmark audit")

    def test_post_audit_blocks_clean_result_even_after_success(self):
        events, payload = self.run_with_audits(post_status="leftovers")
        self.assertEqual(events, ["pre", "measurement", "measurement", "post"])
        self.assertEqual(payload["failed_stage"], "post-benchmark audit")
        self.assertIn("run", payload["completed_ab"]["benchmarks"])

    def test_failure_still_triggers_post_audit(self):
        events, payload = self.run_with_audits(fail=True)
        self.assertEqual(events, ["pre", "measurement", "post"])
        self.assertEqual(payload["resource_audits"]["post"]["status"], "clean")

    def test_success_records_both_audits_and_rejects_tampering(self):
        events, payload = self.run_with_audits()
        self.assertEqual(events, ["pre", "measurement", "measurement", "post"])
        self.assertEqual(payload["resource_audits"]["pre"]["status"], "clean")
        payload["resource_audits"]["post"]["engines"]["kiri"]["containers"] = ["kpbench-stale"]
        with self.assertRaisesRegex(ValueError, "invalid clean resource audit"):
            bench.validate_sample_counts(payload)
        del payload["resource_audits"]
        with self.assertRaisesRegex(ValueError, "invalid clean resource audit"):
            bench.validate_sample_counts(payload)

    def test_standalone_audit_does_not_run_benchmark(self):
        with patch.object(sys, "argv", ["benchmark", "--audit-only"]), \
                patch.object(bench, "audit_resources", side_effect=clean_audit) as audit, \
                patch.object(bench, "run_suite") as suite, contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(bench.main(), 0)
            audit.assert_called_once()
            suite.assert_not_called()


if __name__ == "__main__":
    unittest.main()
