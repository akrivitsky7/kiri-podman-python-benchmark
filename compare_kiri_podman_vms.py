#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""
Kiri vs. Podman: Container Lifecycle and HTTP Service Benchmark
Version 1.5.3 | JSON schema 3 | Python 3.10+
Author: Anatoly S. Krivitsky, Ph.D.

Run both engines on the same Linux VM for a controlled comparison.
The original workload semantics and timing method are retained. Test B uses
unique names for targeted timeout cleanup and forbids implicit image pulls.
A timeout triggers at most one complete Test B restart after verified cleanup;
recovery is recorded separately from latency samples. No external Python
packages are required. Internet access is needed for image pulls.
Test C starts one published HTTP service, records one descriptive readiness
observation (C1), and reuses it for C2 and the published-port baseline.
C3 reuses the Podman server or starts one unpublished Kiri routing server.
Only HTTP requests are repeated; no HTTP server restart loop is used.
Use --prepare-only to pull images in advance, and --no-pull to benchmark
preinstalled images without registry access. Default preparation is untimed.
Test C cleanup failures get bounded, exact-resource recovery outside timing.
Recovered HTTP runs are descriptive; unrecoverable Test C failures preserve
completed A/B measurements in a separate diagnostic file.
Read-only pre/post audits inspect benchmark-prefixed containers and networks
in both locally available engines; dirty or unverifiable state blocks a clean
result. Existing resources are never automatically deleted by an audit.
Use --audit-only for a standalone read-only resource audit.
Use --skip-http for the original A/B-only suite.
Black-box end-to-end measurements evaluate engines as configured.
Privilege modes and security characteristics are outside the benchmark scope.
Engine routing is isolated in child processes; Kiri uses its bundled client
and explicit socket, and Podman uses its native local mode. Use --verify-only
for a read-only preflight before benchmarking.

Copyright (c) 2026 Anatoly S. Krivitsky, Ph.D.
All rights reserved.

Permission is granted, free of charge, to use, copy, distribute, and publish
this code, provided that this copyright notice and permission notice are
preserved.
This code is provided "as is", without warranty of any kind. The user assumes
all responsibility and risk for its use. Under no circumstances shall the
author be liable for any direct, indirect, incidental, special, consequential,
exemplary, or punitive damages, lost profits, data loss, or other losses
arising from the use of, inability to use, or reliance on this code.

Questions and comments: akrivitsky.dev@proton.me
See LICENSE for complete usage terms.
"""
import argparse
import http.client
import inspect
import json
import math
import os
import platform
import re
import shlex
import shutil
import socket
import statistics
import subprocess
import sys
import threading
import time
import uuid
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from datetime import datetime, timezone
from pathlib import Path

BENCHMARK_VERSION = "1.5.3"
SCHEMA_VERSION = 3
IMAGE = "docker.io/library/alpine:3.22"
DEFAULT_RUNS = 15
DEFAULT_WARMUPS = 3
COMMAND_TIMEOUT = 120
LIFECYCLE_MAX_RETRIES = 1
LIFECYCLE_CLEANUP_TIMEOUT = 30
AUDIT_TIMEOUT = 30
LIFECYCLE_NAME_PLACEHOLDER = "<unique-benchmark-name>"
KIRI_SOCKET = "/run/kiri/docker.sock"
KIRI_CLI_PATHS = ("/usr/libexec/kiri/docker", "/usr/lib/kiri/docker")


def warn(message):
    print(f"WARNING: {message}", file=sys.stderr)


ROUTING_ENV_KEYS = (
    "DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_API_VERSION",
    "DOCKER_TLS", "DOCKER_TLS_VERIFY", "DOCKER_CERT_PATH",
    "CONTAINER_HOST", "CONTAINER_CONNECTION",
)


def engine_environment():
    """Snapshot the child environment without changing the parent shell."""
    env = os.environ.copy()
    removed = [key for key in ROUTING_ENV_KEYS if key in env]
    for key in ROUTING_ENV_KEYS:
        env.pop(key, None)
    return env, removed


def execute(command, timeout=COMMAND_TIMEOUT, *, env):
    result = subprocess.run(
        command, capture_output=True, text=True, timeout=timeout, check=False, env=env
    )
    if result.returncode != 0:
        raise RuntimeError(
            f"Command failed: {shlex.join(command)}\n"
            f"Exit code: {result.returncode}\n"
            f"STDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}"
        )
    return result


def timed_execute(command, *, env):
    start = time.perf_counter_ns()
    execute(command, env=env)
    end = time.perf_counter_ns()
    return (end - start) / 1_000_000


def detect_engine():
    engines = [e for e in ("kiri", "podman") if shutil.which(e)]
    if len(engines) != 1:
        raise RuntimeError("Specify --engine kiri or --engine podman; "
                           f"detected: {', '.join(engines) or 'neither'}.")
    return engines[0]


def resolve_engine_command(engine, kiri_cli=None, kiri_socket=KIRI_SOCKET):
    if engine == "podman":
        executable = shutil.which("podman")
        if not executable:
            raise RuntimeError("Podman executable not found in PATH.")
        return [str(Path(executable).absolute()), "--remote=false"]
    if engine != "kiri":
        raise ValueError(f"Unknown engine: {engine}")
    if not shutil.which("kiri"):
        raise RuntimeError("Kiri executable not found in PATH.")
    if not Path(kiri_socket).is_absolute():
        raise ValueError("--kiri-socket requires an absolute filesystem path.")
    for candidate in ((kiri_cli,) if kiri_cli else KIRI_CLI_PATHS):
        path = Path(candidate).expanduser()
        if path.is_file() and os.access(path, os.X_OK):
            return [str(path.absolute()), "-H", f"unix://{kiri_socket}"]
    raise RuntimeError("Kiri's bundled Docker CLI not found or not executable. "
                       "Use --kiri-cli with the genuine bundled client.")


def parse_kiri_version(output):
    """Parse named sections; never mistake the compatibility version for Kiri."""
    if not any(line.strip().casefold() == "server: kiri"
               for line in output.splitlines()):
        raise RuntimeError("Endpoint did not identify itself as Server: Kiri.\n"
                           + output)
    fields = {"client": {}, "engine": {}, "kiri": {}}
    section = None
    for line in output.splitlines():
        line = line.strip()
        if line.casefold() == "server: kiri":
            section = None
        elif line.casefold() in ("client:", "engine:", "kiri:"):
            section = line[:-1].casefold()
        elif section and ":" in line:
            key, value = line.split(":", 1)
            fields[section][key.strip().casefold()] = value.strip()
    version = fields["kiri"].get("version")
    if not version:
        raise RuntimeError("Kiri product version missing from server response.\n"
                           + output)
    client_api = fields["client"].get("api version", "")
    downgrade = re.search(r"downgraded from\s+([^\s)]+)", client_api)
    return {
        "engine_version": version,
        "client_version": fields["client"].get("version"),
        "compatibility_engine_version": fields["engine"].get("version"),
        "api_version": client_api.split()[0] if client_api else None,
        "client_max_api_version": downgrade.group(1) if downgrade else None,
        "server_api_version": fields["engine"].get("api version"),
        "version_output": output,
    }


def get_engine_metadata(engine, prefix, *, env):
    if engine == "kiri":
        result = execute(prefix + ["version"], timeout=30, env=env)
        if "emulate docker cli using podman" in result.stderr.casefold():
            raise RuntimeError("Kiri client resolved to the Podman compatibility wrapper.")
        meta = parse_kiri_version(result.stdout)
        meta["verified_identity"] = "Kiri"
        return meta

    identity = execute(prefix + ["--version"], 30, env=env).stdout.strip()
    if not re.match(r"^podman version\s+\S+", identity, re.IGNORECASE):
        raise RuntimeError("Executable did not identify itself as Podman.\n" + identity)
    raw = execute(prefix + ["version", "--format", "json"], 30, env=env).stdout
    data = json.loads(raw)
    client = data.get("Client") or data.get("client") or {}
    server = data.get("Server") or data.get("server") or {}
    client_version = client.get("Version") or client.get("version")
    if server:
        raise RuntimeError("Podman reported a separate server despite local mode; refusing to benchmark.")
    version = client_version
    if not version:
        raise RuntimeError("Podman version missing from JSON response.\n" + raw)
    meta = {
        "engine_version": version,
        "client_version": client_version,
        "compatibility_engine_version": None,
        "api_version": (server or client).get("APIVersion"),
        "server_api_version": server.get("APIVersion"),
        "version_output": data,
        "verified_identity": "Podman",
    }
    return meta


def get_system_information():
    try:
        distro = platform.freedesktop_os_release()
    except OSError:
        distro = {}
    memory = None
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemTotal:"):
                memory = int(line.split()[1])
                break
    except (OSError, ValueError):
        pass
    return {
        "hostname": platform.node(), "kernel": platform.release(),
        "architecture": platform.machine(),
        "python_version": platform.python_version(),
        "cpu_count": os.cpu_count(), "memory_total_kib": memory,
        "distribution": distro.get("NAME"),
        "distribution_id": distro.get("ID"),
        "distribution_version": distro.get("VERSION_ID"),
        "distribution_pretty_name": distro.get("PRETTY_NAME"),
        "effective_uid": os.geteuid() if hasattr(os, "geteuid") else None,
    }


def inspect_image(prefix, *, env, image=IMAGE):
    """Collect identity outside the timed workload; unavailable fields stay null."""
    metadata = {"id": None, "repo_digests": [], "digest": None,
                "architecture": None, "os": None}
    try:
        data = json.loads(execute(prefix + ["image", "inspect", image], 30, env=env).stdout)
        item = data[0] if isinstance(data, list) else data
        metadata.update({
            "id": item.get("Id") or item.get("ID"),
            "repo_digests": item.get("RepoDigests") or [],
            "digest": item.get("Digest") or None,
            "architecture": item.get("Architecture"),
            "os": item.get("Os") or item.get("OS"),
        })
    except (RuntimeError, ValueError, OSError, IndexError,
            TypeError, AttributeError, subprocess.TimeoutExpired) as error:
        warn(f"Image inspection unavailable: {error}")
    if not (metadata["repo_digests"] or metadata["digest"]):
        warn("No repository digest reported; exact image equivalence is unverified.")
    return metadata


def default_output_filename(engine, version, system):
    safe = lambda value: re.sub(r"[^a-zA-Z0-9._-]", "_", str(value))
    distro = re.sub(r"[^a-zA-Z0-9]", "", system.get("distribution_id") or "linux")
    release = re.sub(r"[^a-zA-Z0-9]", "", system.get("distribution_version") or "")
    return f"{engine}_{safe(version)}_{distro}{release}.json"


def calculate_statistics(times):
    return {
        "count": len(times), "minimum_ms": min(times), "maximum_ms": max(times),
        "mean_ms": statistics.mean(times), "median_ms": statistics.median(times),
        "stdev_ms": statistics.stdev(times) if len(times) > 1 else 0.0,
        "samples_ms": times,
    }


def benchmark(name, command, warmups, runs, *, env, command_factory=None):
    print(f"\n{'=' * 65}\nBenchmark: {name}\nCommand: {shlex.join(command)}")
    next_command = command_factory or (lambda: command)
    for i in range(warmups):
        timed_execute(next_command(), env=env)
        print(f"  Warm-up {i + 1}/{warmups}: OK")
    samples = []
    for i in range(runs):
        elapsed = timed_execute(next_command(), env=env)
        samples.append(elapsed)
        print(f"  Run {i + 1:2d}/{runs}: {elapsed:10.3f} ms")
    stats = calculate_statistics(samples)
    for label, key in (("Minimum", "minimum_ms"), ("Maximum", "maximum_ms"),
                       ("Mean", "mean_ms"), ("Median", "median_ms"),
                       ("Std dev", "stdev_ms")):
        print(f"  {label:8s}: {stats[key]:.3f} ms")
    return stats


def cleanup_lifecycle_container(prefix, name, *, env):
    """Remove only this failed Test B invocation and verify it is absent."""
    if not re.fullmatch(r"kpbench-b-[0-9a-f]{32}", name):
        raise ValueError("Refusing cleanup of an unexpected container name")
    removal_error = None
    try:
        execute(prefix + ["rm", "-f", name], LIFECYCLE_CLEANUP_TIMEOUT, env=env)
    except RuntimeError as error:
        # --rm may already have removed the container. Verify exact absence.
        removal_error = error
    except (OSError, subprocess.TimeoutExpired) as error:
        raise RuntimeError(f"Test B cleanup could not complete for {name}; "
                           f"no retry is safe: {error}") from error
    try:
        names = execute(prefix + ["ps", "-a", "--format", "{{.Names}}"],
                        LIFECYCLE_CLEANUP_TIMEOUT, env=env).stdout.splitlines()
    except (RuntimeError, OSError, subprocess.TimeoutExpired) as error:
        raise RuntimeError(f"Cannot verify Test B cleanup for {name}; "
                           f"no retry is safe: {error}") from error
    # Podman/Docker may return comma-separated names; compare exact names.
    if name in {item.strip().lstrip("/") for line in names for item in line.split(",")}:
        raise RuntimeError(f"Test B container {name} still exists; no retry is safe."
                           + (f" Removal failed: {removal_error}" if removal_error else ""))


def benchmark_lifecycle(prefix, command, warmups, runs, *, env):
    """Repeat a whole failed attempt, never silently substitute a sample."""
    recovery = {"command_timeout_s": COMMAND_TIMEOUT,
                "max_retries": LIFECYCLE_MAX_RETRIES, "timeouts": [],
                "discarded_attempts": 0, "completed_attempt": None}
    name_index = command.index(LIFECYCLE_NAME_PLACEHOLDER)
    for attempt in range(1, LIFECYCLE_MAX_RETRIES + 2):
        active_name = None
        iteration = 0

        def make_command():
            nonlocal active_name, iteration
            active_name = "kpbench-b-" + uuid.uuid4().hex
            iteration += 1
            actual = command.copy()
            actual[name_index] = active_name
            return actual

        try:
            stats = benchmark("Container startup and execution", command, warmups, runs,
                              env=env, command_factory=make_command)
        except subprocess.TimeoutExpired as error:
            if active_name is None:
                raise
            phase = "warmup" if iteration <= warmups else "measured"
            phase_iteration = iteration if phase == "warmup" else iteration - warmups
            recovery["timeouts"].append({"attempt": attempt, "phase": phase,
                "iteration": phase_iteration, "timeout_s": error.timeout,
                "container_name": active_name})
            recovery["discarded_attempts"] += 1
            warn(f"Test B timed out after {error.timeout}s on {phase} {phase_iteration} "
                 f"(attempt {attempt}, container {active_name}). "
                 "Discarding all measurements from this Test B attempt.")
            cleanup_lifecycle_container(prefix, active_name, env=env)
            if attempt > LIFECYCLE_MAX_RETRIES:
                raise RuntimeError("Test B timed out again after verified cleanup. "
                                   "No new complete result JSON was written. "
                                   "Investigate the container engine before rerunning.") from error
            warn("Test B cleanup verified; restarting all Test B warm-ups and measured runs once.")
        except (RuntimeError, OSError, KeyboardInterrupt):
            if active_name is not None:
                cleanup_lifecycle_container(prefix, active_name, env=env)
            raise
        else:
            recovery["completed_attempt"] = attempt
            return stats, recovery
    raise AssertionError("Unreachable lifecycle recovery state")


# Test C uses a separate image so the A/B workload semantics remain independent.
HTTP_IMAGE = "docker.io/library/python:3.13-alpine"
HTTP_PORT = 8080
DEFAULT_HTTP_RUNS = 30
HTTP_TIMEOUT = 2.0
READINESS_TIMEOUT = 30.0
READINESS_INTERVAL = 0.05
HTTP_PROTOCOL_VERSION = 2

# Same small HTTP server on both engines; no files, mounts or external services.
HTTP_SERVER_CODE = r'''
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer
body = sys.argv[1].encode("ascii")
class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    def do_GET(self):
        if self.path != "/health":
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)
    def log_message(self, *args):
        pass
HTTPServer(("0.0.0.0", int(sys.argv[2])), Handler).serve_forever()
'''


def http_request(host, port, expected, *, authority=None, timeout=2.0):
    """Fresh TCP connection, no proxy, redirect or connection reuse.

    DNS/lookup, TCP connection, response headers and total are cumulative or
    component timings as named below. Body validation is outside the timer.
    """
    start = time.perf_counter_ns()
    addresses = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    resolved = time.perf_counter_ns()
    connection = http.client.HTTPConnection(host, port, timeout=timeout)
    try:
        last_error = None
        for family, kind, proto, _, address in addresses:
            sock = socket.socket(family, kind, proto)
            try:
                sock.settimeout(timeout)
                sock.connect(address)
            except OSError as error:
                sock.close()
                last_error = error
            else:
                connection.sock = sock
                break
        if connection.sock is None:
            raise OSError(f"Connection failed: {last_error}")
        connected = time.perf_counter_ns()
        connection.request("GET", "/health", headers={
            "Host": authority or f"{host}:{port}", "Connection": "close",
            "Accept-Encoding": "identity",
        })
        response = connection.getresponse()
        headers = time.perf_counter_ns()
        # Bound reads even if an unexpected service answers the endpoint.
        body = response.read(len(expected) + 1)
        end = time.perf_counter_ns()
        if response.status != 200 or body != expected or response.getheader(
                "Content-Length") != str(len(expected)):
            raise ValueError(f"Unexpected HTTP response: status={response.status}; "
                             "body or length did not match the benchmark service")
        return {"lookup_ms": (resolved - start) / 1e6,
                "tcp_connect_ms": (connected - resolved) / 1e6,
                "response_headers_ms": (headers - start) / 1e6,
                "total_ms": (end - start) / 1e6}
    finally:
        connection.close()


# Execute the identical request function inside the client container. The
# engine CLI and Python process startup are outside the measured interval.
def client_program():
    return ("import http.client, socket, time, json, sys\n" +
            inspect.getsource(http_request) + r'''
host, port, token, warmups, runs = sys.argv[1:]
args = (host, int(port), token.encode("ascii"))
for _ in range(int(warmups)):
    http_request(*args)
print(json.dumps([http_request(*args) for _ in range(int(runs))]))
''')


def http_statistics(samples, runs):
    if not isinstance(samples, list) or len(samples) != runs:
        raise ValueError("Unexpected HTTP sample count")
    keys = ("lookup_ms", "tcp_connect_ms", "response_headers_ms", "total_ms")
    for sample in samples:
        if set(sample) != set(keys) or any(
                not isinstance(v, (int, float)) or isinstance(v, bool) or
                not math.isfinite(v) or v < 0 for v in sample.values()):
            raise ValueError("Invalid HTTP timing sample")
        if not (0 < sample["total_ms"] and
                sample["lookup_ms"] + sample["tcp_connect_ms"] <=
                sample["response_headers_ms"] + 1e-9 <= sample["total_ms"] + 1e-9):
            raise ValueError("Inconsistent HTTP timing sample")
    stats = calculate_statistics([s["total_ms"] for s in samples])
    stats["phases"] = {key: calculate_statistics([s[key] for s in samples])
                       for key in keys[:-1]}
    return stats


def wait_http(host, port, expected, *, authority=None):
    deadline = time.monotonic() + READINESS_TIMEOUT
    while True:
        try:
            http_request(host, port, expected, authority=authority,
                         timeout=min(HTTP_TIMEOUT, max(0.01, deadline - time.monotonic())))
            return
        except (OSError, http.client.HTTPException, ValueError) as error:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise RuntimeError(f"HTTP readiness failed for {authority or host}:{port}: {error}") from error
            time.sleep(min(READINESS_INTERVAL, remaining))


def host_http_benchmark(host, port, expected, warmups, runs, *, authority=None):
    for _ in range(warmups):
        http_request(host, port, expected, authority=authority)
    return http_statistics([http_request(host, port, expected, authority=authority)
                            for _ in range(runs)], runs)


def published_port(prefix, name, *, env):
    output = execute(prefix + ["port", name, f"{HTTP_PORT}/tcp"], 30, env=env).stdout.strip()
    match = re.fullmatch(r"127\.0\.0\.1:(\d+)", output)
    if not match or not 1 <= int(match[1]) <= 65535:
        raise RuntimeError(f"Expected exactly one IPv4 loopback port, got {output!r}")
    return int(match[1])


@contextmanager
def reference_proxy(hostname, upstream_port):
    """Minimal, loopback-only Podman reference route; NOT a production proxy.

    Fixed upstream and path, no arbitrary forwarding, no global DNS changes.
    """
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        def setup(self):
            self.request.settimeout(HTTP_TIMEOUT)
            super().setup()
        def do_GET(self):
            if self.headers.get("Host") != f"{hostname}:{self.server.server_port}" or self.path != "/health":
                self.send_error(404)
                return
            upstream = http.client.HTTPConnection("127.0.0.1", upstream_port,
                                                  timeout=HTTP_TIMEOUT)
            try:
                upstream.request("GET", "/health", headers={"Connection": "close"})
                response = upstream.getresponse()
                body = response.read(4096)
                self.send_response(response.status)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(body)
            except (OSError, http.client.HTTPException):
                self.close_connection = True
            finally:
                upstream.close()
        def log_message(self, *args):
            pass
    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        try:
            yield server.server_port
        finally:
            server.shutdown()
            thread.join()


HTTP_CLEANUP_TIMEOUT = 30
HTTP_CLEANUP_ATTEMPTS = 2


def remove_http_resource(prefix, name, kind, run_id, events, *, env):
    """Recover a failed removal by checking exact absence and retrying once.
    All calls occur outside measurement intervals. Never remove other resources.
    """
    if not re.fullmatch(r"kpbench-[0-9a-f]{16}", run_id):
        raise ValueError("Invalid Test C resource owner")
    if kind == "container" and re.fullmatch(
            re.escape(run_id) + r"-(?:start-[0-9]+|web|client|route)", name):
        remove_args = ["rm", "-f", name]
        list_args = ["ps", "-a", "--format", "{{.Names}}"]
    elif kind == "network" and name == run_id + "-net":
        remove_args = ["network", "rm", name]
        list_args = ["network", "ls", "--format", "{{.Name}}"]
    else:
        raise ValueError("Refusing cleanup of an unexpected Test C resource")
    event = None
    for attempt in range(1, HTTP_CLEANUP_ATTEMPTS + 1):
        try:
            execute(prefix + remove_args, HTTP_CLEANUP_TIMEOUT, env=env)
            if event is None:
                return  # normal fast path; unchanged workload
        except (RuntimeError, OSError, subprocess.TimeoutExpired) as error:
            if event is None:
                event = {"kind": kind, "name": name, "attempts": [],
                         "status": "unverified"}
                events.append(event)
            event["attempts"].append({"attempt": attempt, "operation": "remove",
                                      "error": str(error)})
            warn(f"Test C cleanup interrupted for {name}: {error}. Checking resource state.")
        # After any failed removal, even a successful retry must be verified.
        try:
            listing = execute(prefix + list_args, HTTP_CLEANUP_TIMEOUT, env=env).stdout
            names = {item.strip().lstrip("/") for line in listing.splitlines()
                     for item in line.split(",")}
            if name not in names:
                event["status"] = "recovered"
                warn(f"Test C cleanup verified for {name}; continuing outside timed interval.")
                return
            event["attempts"].append({"attempt": attempt, "operation": "verify",
                                      "error": "resource still present"})
        except (RuntimeError, OSError, subprocess.TimeoutExpired) as error:
            event["attempts"].append({"attempt": attempt, "operation": "verify",
                                      "error": str(error)})
        if attempt < HTTP_CLEANUP_ATTEMPTS:
            warn(f"Retrying cleanup of exact Test C {kind} {name} once.")
    event["status"] = "failed"
    raise RuntimeError(f"Test C cleanup could not verify absence of {name} after "
                       f"{HTTP_CLEANUP_ATTEMPTS} attempts.")


def run_http_suite(engine, prefix, runs, warmups, http_runs, http_image,
                   kiri_http_port, *, env):
    print("\nTest C: HTTP service readiness and name routing")
    metadata = inspect_image(prefix, env=env, image=http_image)
    # Use the local image ID, not a mutable tag, and prohibit implicit pulls.
    local_image = metadata.get("id")
    if not isinstance(local_image, str) or not re.fullmatch(r"(?:sha256:)?[0-9a-fA-F]{64}", local_image):
        raise RuntimeError("Test C requires a valid inspected local image ID")
    run_id = "kpbench-" + uuid.uuid4().hex[:16]
    network = run_id + "-net"
    token = uuid.uuid4().hex
    expected = token.encode("ascii")
    containers = []
    network_attempted = False
    measurements = {}
    details = {"protocol_version": HTTP_PROTOCOL_VERSION, "image": http_image,
               "image_metadata": metadata, "local_image_id": local_image,
               "runs": runs, "warmups": warmups, "http_runs": http_runs,
               "startup_samples": 1, "startup_warmups": 0,
               "startup_mode": "single_descriptive",
               "server_lifecycle": "persistent_per_route",
               "readiness_poll_interval_ms": READINESS_INTERVAL * 1000,
               "readiness_timeout_s": READINESS_TIMEOUT,
               "request_timeout_s": HTTP_TIMEOUT, "response_bytes": len(expected),
               "container_port": HTTP_PORT, "connection_mode": "fresh_tcp",
               "host_lookup_mode": "explicit_ipv4_loopback_no_system_dns",
               "container_lookup_mode": "system_getaddrinfo_by_container_name",
               "network_mode": "user_defined_bridge",
               "c3_route": "kiri_native" if engine == "kiri" else "python_reference_proxy",
               "c3_status": "not_run",
               "cleanup_recovery": [],
               "http_server_python": "from_local_image",
               "c3_proxy_python_version": platform.python_version() if engine == "podman" else None}

    def start_server(name, publish, response_token=token):
        containers.append(name)  # also attempt cleanup after a partial start
        command = prefix + ["run", "-d", "--pull=never", "--name", name,
                            "--network", network, "--expose", str(HTTP_PORT)]
        if publish:
            command += ["-p", f"127.0.0.1::{HTTP_PORT}"]
        command += ["--label", f"dev.kiri.http.port={HTTP_PORT}"]
        command += [local_image, "python", "-u", "-c", HTTP_SERVER_CODE, response_token, str(HTTP_PORT)]
        execute(command, env=env)
        return published_port(prefix, name, env=env) if publish else None

    def remove(name):
        remove_http_resource(prefix, name, "container", run_id,
                             details["cleanup_recovery"], env=env)
        containers.remove(name)

    failure = None
    try:
        network_attempted = True
        execute(prefix + ["network", "create", network], 30, env=env)
        # C1: create the published service once, then reuse it for C2/baseline.
        name = run_id + "-web"
        details["active_stage"] = "C1"
        print("  C1 startup/readiness: starting service (1/1)...", flush=True)
        start = time.perf_counter_ns()
        port = start_server(name, True)
        wait_http("127.0.0.1", port, expected)
        elapsed = (time.perf_counter_ns() - start) / 1e6
        measurements["http_startup"] = calculate_statistics([elapsed])
        print(f"  C1 startup/readiness: OK — {elapsed:.3f} ms (single observation)", flush=True)

        details["active_stage"] = "C2"
        print(f"  C2 container-name HTTP: {warmups} warm-up + {http_runs} measured requests...", flush=True)
        client = run_id + "-client"
        containers.append(client)
        command = prefix + ["run", "--pull=never", "--name", client, "--network", network,
                            local_image, "python", "-c", client_program(), name,
                            str(HTTP_PORT), token, str(warmups), str(http_runs)]
        raw = execute(command, timeout=max(COMMAND_TIMEOUT, (warmups + http_runs) * 5 + 30), env=env)
        measurements["http_container_name"] = http_statistics(json.loads(raw.stdout), http_runs)
        print(f"  C2 container-name HTTP: {http_runs}/{http_runs} measured requests OK", flush=True)
        # Keep the exited client until final cleanup, so there is no removal
        # between HTTP paths. The published server stays running throughout.
        details["active_stage"] = "published-port baseline"
        print(f"  Published-port baseline: {warmups} warm-up + {http_runs} measured requests...", flush=True)
        measurements["http_published_port"] = host_http_benchmark(
            "127.0.0.1", port, expected, warmups, http_runs)
        print(f"  Published-port baseline: {http_runs}/{http_runs} measured requests OK", flush=True)

        # C3 measures Host-header routing with an explicit loopback mapping.
        # It does not pretend Podman has a built-in equivalent router.
        details["active_stage"] = "C3"
        print(f"  C3 host-name routing ({details['c3_route']}): {warmups} warm-up + {http_runs} measured requests...", flush=True)
        try:
            if engine == "kiri":
                route_name = run_id + "-route"
                route_token = uuid.uuid4().hex
                route_expected = route_token.encode("ascii")
                start_server(route_name, False, route_token)  # deliberately no port publication
                authority = route_name + ".kiri.localhost"
                if kiri_http_port != 80:
                    authority += f":{kiri_http_port}"
                details["c3_endpoint"] = f"http://{authority}/health"
                wait_http("127.0.0.1", kiri_http_port, route_expected, authority=authority)
                measurements["http_host_name"] = host_http_benchmark(
                    "127.0.0.1", kiri_http_port, route_expected, warmups, http_runs, authority=authority)
            else:
                authority = name + ".localhost"
                with reference_proxy(authority, port) as proxy_port:
                    authority += f":{proxy_port}"
                    details["c3_endpoint"] = f"http://{authority}/health"
                    wait_http("127.0.0.1", proxy_port, expected, authority=authority)
                    measurements["http_host_name"] = host_http_benchmark(
                        "127.0.0.1", proxy_port, expected, warmups, http_runs, authority=authority)
            details["c3_status"] = "ok"
            print(f"  C3 host-name routing: {http_runs}/{http_runs} measured requests OK", flush=True)
        except (RuntimeError, OSError, ValueError, http.client.HTTPException,
                subprocess.TimeoutExpired) as error:
            details["c3_status"] = "failed"
            details["c3_error"] = str(error)
            warn(f"C3 unavailable: {error}; no C3 sample recorded")
    except (RuntimeError, OSError, ValueError, http.client.HTTPException,
            subprocess.TimeoutExpired, KeyboardInterrupt) as error:
        failure = error
        raise
    finally:
        # Never prune or remove unrelated containers, networks or images.
        if failure is None:
            details["active_stage"] = "cleanup"
        print("  Test C: final resource cleanup...", flush=True)
        for name in reversed(containers[:]):
            if any(event["name"] == name and event["status"] == "failed"
                   for event in details["cleanup_recovery"]):
                details.setdefault("cleanup_errors", []).append(name)
                continue
            try:
                remove(name)
            except (RuntimeError, OSError, subprocess.TimeoutExpired) as error:
                warn(f"Cleanup failed for {name}: {error}")
                details.setdefault("cleanup_errors", []).append(name)
        if network_attempted:
            try:
                remove_http_resource(prefix, network, "network", run_id,
                                     details["cleanup_recovery"], env=env)
            except (RuntimeError, OSError, subprocess.TimeoutExpired) as error:
                warn(f"Cleanup failed for {network}: {error}")
                details.setdefault("cleanup_errors", []).append(network)
        if failure is not None:
            failure.http_diagnostics = {"configuration": details, "completed_http": measurements}
        elif details.get("cleanup_errors"):
            error = RuntimeError("Test C cleanup incomplete: " + ", ".join(details["cleanup_errors"]))
            error.http_diagnostics = {"configuration": details, "completed_http": measurements}
            raise error
    details.pop("active_stage", None)
    print(f"  C3 route: {details['c3_route']} ({details['c3_status']})")
    for key, label in (("http_container_name", "C2 container-name HTTP"),
                       ("http_published_port", "Published-port baseline"),
                       ("http_host_name", "C3 host-name routing")):
        if key in measurements:
            print(f"  {label}: {measurements[key]['median_ms']:.3f} ms median")
    return measurements, details


def preflight(engine, kiri_cli=None, kiri_socket=KIRI_SOCKET):
    prefix = resolve_engine_command(engine, kiri_cli, kiri_socket)
    env, removed = engine_environment()
    meta = get_engine_metadata(engine, prefix, env=env)
    execute(prefix + ["ps"], timeout=30, env=env)
    routing = {
        "mode": "explicit_unix_socket" if engine == "kiri" else "native_local",
        "identity_verified": True,
        "cleared_environment_variables": removed,
    }
    if engine == "kiri":
        print("Verified: Docker-compatible server is Kiri.")
    else:
        print("Verified: Podman CLI in native local mode.")
    print(f"Engine version: {meta['engine_version']}")
    print(f"CLI: {shlex.join(prefix)}")
    print(f"Ignored routing variables: {', '.join(removed) or 'none'}")
    return prefix, meta, env, routing


def audit_resources(engine=None, prefix=None, *, env, kiri_cli=None,
                    kiri_socket=KIRI_SOCKET, phase="standalone"):
    """Read-only snapshot of benchmark-named objects in both local stores.

    A prefix supplied by run_suite has already passed identity verification.
    A missing peer installation is recorded, not treated as a clean store.
    No engine services are started, stopped or reconfigured by this audit.
    """
    report = {"phase": phase, "timestamp_utc": datetime.now(timezone.utc).isoformat(),
              "engines": {}, "status": "unverified"}
    for candidate in ("kiri", "podman"):
        entry = {"status": "unverified", "containers": None, "networks": None,
                 "errors": []}
        report["engines"][candidate] = entry
        try:
            detected = bool(shutil.which(candidate))
            if candidate == "kiri":
                detected = detected or bool(kiri_cli) or any(
                    Path(path).exists() for path in KIRI_CLI_PATHS + (kiri_socket,))
            if candidate != engine and not detected:
                entry["status"] = "not_installed"
                print(f"  Audit {phase}: {candidate}: not_installed (not audited)")
                continue
            if candidate == engine and prefix is not None:
                command = prefix
            else:
                command = resolve_engine_command(candidate, kiri_cli, kiri_socket)
                get_engine_metadata(candidate, command, env=env)
            for key, args in (("containers", ["ps", "-a", "--format", "{{.Names}}"]),
                              ("networks", ["network", "ls", "--format", "{{.Name}}" ])):
                try:
                    output = execute(command + args, AUDIT_TIMEOUT, env=env).stdout
                    if not isinstance(output, str):
                        raise ValueError("Expected textual name-list output")
                    names = {item.strip().lstrip("/") for line in output.splitlines()
                             for item in line.split(",") if item.strip()}
                    if any(not name or any(ch.isspace() for ch in name) for name in names):
                        raise ValueError("Unexpected name-list output")
                    # Conservative detection, including leftovers from earlier versions.
                    entry[key] = sorted(name for name in names if name.startswith("kpbench-"))
                except (RuntimeError, OSError, ValueError, subprocess.TimeoutExpired) as error:
                    entry["errors"].append(f"{key}: {error}")
            if entry["errors"]:
                entry["status"] = "unverified"
            elif entry["containers"] or entry["networks"]:
                entry["status"] = "leftovers"
            else:
                entry["status"] = "clean"
        except (RuntimeError, OSError, ValueError, KeyError, TypeError,
                AttributeError, subprocess.TimeoutExpired) as error:
            entry["errors"].append(str(error))
        print(f"  Audit {phase}: {candidate}: {entry['status']}")
        for key in ("containers", "networks"):
            if entry[key]:
                print(f"    {key}: {', '.join(entry[key])}")
        for error in entry["errors"]:
            warn(f"{candidate} audit: {error}")
    states = [entry["status"] for entry in report["engines"].values()]
    if "unverified" in states or all(state == "not_installed" for state in states):
        report["status"] = "unverified"
    elif "leftovers" in states:
        report["status"] = "leftovers"
    else:
        report["status"] = "clean"
    return report


def require_clean_audit(report):
    if report["status"] != "clean":
        raise RuntimeError(f"{report['phase']} resource audit: {report['status']}. "
                           "No clean result can be certified. Inspect the reported resources "
                           "or engine errors; the audit never removes existing resources.")


def save_failed_run(path, stage, error, results, audits):
    diagnostic = path.with_name(path.name + ".failed-" + uuid.uuid4().hex + ".json")
    payload = {"status": "incomplete", "failed_stage": stage,
               "error": str(error), "completed_ab": results,
               "resource_audits": audits,
               "http_diagnostics": getattr(error, "http_diagnostics", None)}
    try:
        diagnostic.parent.mkdir(parents=True, exist_ok=True)
        with diagnostic.open("x", encoding="utf-8") as file:
            json.dump(payload, file, indent=2, ensure_ascii=False)
            file.write("\n")
        warn(f"Benchmark did not complete cleanly; private diagnostic saved: {diagnostic}")
    except OSError as diagnostic_error:
        warn(f"Unable to save incomplete-run diagnostic: {diagnostic_error}")


def prepare_images(prefix, *, env, include_http=True, http_image=HTTP_IMAGE, no_pull=False):
    images = list(dict.fromkeys([IMAGE, http_image] if include_http else [IMAGE]))
    if not no_pull:
        for image in images:
            print(f"Preparing image (not timed): {image}", flush=True)
            execute(prefix + ["pull", image], timeout=600, env=env)
    else:
        print("Using preinstalled images; registry pulls disabled.", flush=True)
    metadata = inspect_image(prefix, env=env)
    if no_pull or include_http:
        # No-pull mode must reject a missing image before any measured work.
        # In default mode the successful pull has already established presence.
        if no_pull and not re.fullmatch(r"(?:sha256:)?[0-9a-fA-F]{64}", str(metadata.get("id") or "")):
            raise RuntimeError(f"Required local image unavailable: {IMAGE}. Run --prepare-only first.")
        if include_http and no_pull:
            http_metadata = inspect_image(prefix, env=env, image=http_image)
            if not re.fullmatch(r"(?:sha256:)?[0-9a-fA-F]{64}", str(http_metadata.get("id") or "")):
                raise RuntimeError(f"Required local image unavailable: {http_image}. Run --prepare-only first.")
    return metadata


def run_suite(engine, runs, warmups, output=None, kiri_cli=None,
              kiri_socket=KIRI_SOCKET, overwrite=False, *, include_http=True,
              http_runs=DEFAULT_HTTP_RUNS, http_image=HTTP_IMAGE, kiri_http_port=80, no_pull=False):
    prefix, meta, env, routing = preflight(engine, kiri_cli, kiri_socket)
    system = get_system_information()
    version = meta["engine_version"]
    path = Path(output or default_output_filename(engine, version, system))
    if path.exists() and not overwrite:
        raise FileExistsError(f"Results already exist: {path}. "
                              "Choose --output or explicitly use --overwrite.")
    audits = {}
    results = {}
    stage = "pre-benchmark audit"
    def audit(phase):
        return audit_resources(engine, prefix, env=env, kiri_cli=kiri_cli,
                               kiri_socket=kiri_socket, phase=phase)
    try:
        audits["pre"] = audit("pre")
        require_clean_audit(audits["pre"])
        stage = "image preparation"
        print(f"\nKIRI vs PODMAN | Benchmark {BENCHMARK_VERSION}")
        print(f"Engine: {engine} {version}\nCLI: {shlex.join(prefix)}")
        print(f"System: {system['distribution_pretty_name']} / {system['kernel']}")
        print(f"Image: {IMAGE}\nRuns: {runs}\nWarm-ups: {warmups}")
        image_metadata = prepare_images(prefix, env=env, include_http=include_http,
                                        http_image=http_image, no_pull=no_pull)
        # Keep the workload and timing boundaries; add only timeout-safe naming
        # and explicit no-pull semantics. Store the template, not a random name.
        commands = {"ps": prefix + ["ps"],
                    "run": prefix + ["run", "--rm", "--network", "none", "--pull=never",
                                     "--name", LIFECYCLE_NAME_PLACEHOLDER, IMAGE, "/bin/true"]}
        stage = "Test A"
        ps_results = benchmark("Container listing", commands["ps"], warmups, runs, env=env)
        results = {"benchmarks": {"ps": ps_results}}
        stage = "Test B"
        run_results, lifecycle_recovery = benchmark_lifecycle(
            prefix, commands["run"], warmups, runs, env=env)
        results = {
            "schema_version": SCHEMA_VERSION, "benchmark_version": BENCHMARK_VERSION,
            "timestamp_utc": datetime.now(timezone.utc).isoformat(),
            "engine": engine, "engine_version": version, "engine_metadata": meta,
            "engine_executable": prefix[0], "engine_command_prefix": prefix,
            "engine_routing": routing,
            "kiri_socket": kiri_socket if engine == "kiri" else None,
            "image": IMAGE, "image_metadata": image_metadata,
            "runs": runs, "warmups": warmups, "system": system,
            "benchmark_commands": commands,
            "lifecycle_recovery": lifecycle_recovery,
            "benchmarks": {"ps": ps_results, "run": run_results},
        }
        if include_http:
            stage = "Test C"
            http_results, http_details = run_http_suite(
                engine, prefix, runs, warmups, http_runs, http_image, kiri_http_port, env=env)
            results["benchmarks"].update(http_results)
            results["http_test"] = http_details
        stage = "post-benchmark audit"
        audits["post"] = audit("post")
        require_clean_audit(audits["post"])
        results["resource_audits"] = audits
        stage = "result validation"
        validate_sample_counts(results)
    except (RuntimeError, OSError, ValueError, http.client.HTTPException,
            subprocess.TimeoutExpired, KeyboardInterrupt) as error:
        if audits.get("pre", {}).get("status") == "clean" and "post" not in audits:
            # Report residual state even when a measured workload fails.
            try:
                audits["post"] = audit("post")
            except (RuntimeError, OSError, ValueError, subprocess.TimeoutExpired) as audit_error:
                audits["post"] = {"status": "unverified", "error": str(audit_error)}
        save_failed_run(path, stage, error, results, audits)
        raise
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w" if overwrite else "x", encoding="utf-8") as file:
        json.dump(results, file, indent=2, ensure_ascii=False)
        file.write("\n")
    print(f"\nBENCHMARK COMPLETED\nResults: {path.resolve()}")
    print(f"  Listing median:   {ps_results['median_ms']:.3f} ms")
    print(f"  Execution median: {run_results['median_ms']:.3f} ms")


def validate_sample_counts(result):
    """Check the schema-3 sample arrays, counts and reported medians.

    Legacy schemas remain readable without imposing newer requirements.
    A failed C3 is explicitly recorded and must not contain timing samples.
    """
    if result.get("schema_version", 1) != 3:
        return

    if result.get("benchmark_version") in ("1.3.5", "1.4.0") or "resource_audits" in result:
        audits = result.get("resource_audits") or {}
        for phase in ("pre", "post"):
            report = audits.get(phase) or {}
            entries = report.get("engines") or {}
            if (report.get("status") != "clean" or report.get("phase") != phase or
                    set(entries) != {"kiri", "podman"} or
                    entries.get(result.get("engine"), {}).get("status") != "clean" or
                    any(entry.get("status") not in ("clean", "not_installed") or
                        entry.get("errors") or
                        (entry.get("status") == "clean" and
                         (entry.get("containers") != [] or entry.get("networks") != [])) or
                        (entry.get("status") == "not_installed" and
                         (entry.get("containers") is not None or entry.get("networks") is not None))
                        for entry in entries.values())):
                raise ValueError(f"Missing or invalid clean resource audit: {phase}")

    def positive_count(value, label):
        if type(value) is not int or value < 1:
            raise ValueError(f"Invalid sample count configuration: {label}")
        return value

    def check_stats(stats, expected, label, *, allow_zero=False):
        if not isinstance(stats, dict):
            raise ValueError(f"Missing statistics: {label}")
        samples = stats.get("samples_ms")
        if (not isinstance(samples, list) or len(samples) != expected or
                type(stats.get("count")) is not int or stats["count"] != expected):
            raise ValueError(f"Sample count mismatch: {label} (expected {expected})")
        for value in samples:
            if (type(value) not in (int, float) or not math.isfinite(value) or
                    value < 0 or (not allow_zero and value == 0)):
                raise ValueError(f"Invalid timing sample: {label}")
        median = stats.get("median_ms")
        if (type(median) not in (int, float) or not math.isfinite(median) or
                not math.isclose(median, statistics.median(samples), rel_tol=1e-12, abs_tol=1e-12)):
            raise ValueError(f"Median does not match samples: {label}")
        return samples

    runs = positive_count(result.get("runs"), "runs")
    benchmarks = result.get("benchmarks") or {}
    for key in ("ps", "run"):
        check_stats(benchmarks.get(key), runs, key)
    config = result.get("http_test")
    http_keys = ("http_startup", "http_container_name", "http_published_port", "http_host_name")
    if config is None:
        if any(key in benchmarks for key in http_keys):
            raise ValueError("Test C samples without configuration")
        return
    if config.get("runs") != runs or config.get("warmups") != result.get("warmups"):
        raise ValueError("Test C lifecycle iteration configuration mismatch")
    http_runs = positive_count(config.get("http_runs"), "http_runs")
    protocol = config.get("protocol_version", 1)
    if result.get("benchmark_version") == "1.4.0" and protocol != 2:
        raise ValueError("Version 1.4.0 requires HTTP protocol 2")
    if protocol == 2:
        if (type(config.get("startup_samples")) is not int or config["startup_samples"] != 1 or
                type(config.get("startup_warmups")) is not int or config["startup_warmups"] != 0 or
                config.get("startup_mode") != "single_descriptive" or
                config.get("server_lifecycle") != "persistent_per_route"):
            raise ValueError("Invalid single-start HTTP configuration")
        startup_count = 1
    elif protocol == 1:
        startup_count = runs
    else:
        raise ValueError("Unsupported HTTP protocol version")
    check_stats(benchmarks.get("http_startup"), startup_count, "http_startup")
    status = config.get("c3_status")
    if status not in ("ok", "failed"):
        raise ValueError("Invalid C3 status")
    if status == "failed" and "http_host_name" in benchmarks:
        raise ValueError("Failed C3 must not contain timing samples")
    paths = ["http_container_name", "http_published_port"]
    if status == "ok":
        paths.append("http_host_name")
    for key in paths:
        stats = benchmarks.get(key)
        totals = check_stats(stats, http_runs, key)
        phases = stats.get("phases") or {}
        lookup, connect, headers = [check_stats(phases.get(phase), http_runs,
            f"{key}.{phase}", allow_zero=True) for phase in
            ("lookup_ms", "tcp_connect_ms", "response_headers_ms")]
        for l, c, h, t in zip(lookup, connect, headers, totals):
            if l + c > h + 1e-9 or h > t + 1e-9:
                raise ValueError(f"Inconsistent HTTP phase timings: {key}")


def read_results(filename):
    try:
        data = json.loads(Path(filename).read_text(encoding="utf-8"))
    except FileNotFoundError as error:
        raise FileNotFoundError(f"Result JSON not found: {filename}. "
                                "Run that engine to successful completion before comparing.") from error
    if data.get("status") == "incomplete":
        raise ValueError(f"Incomplete benchmark diagnostic cannot be compared: {filename}")
    if data.get("schema_version", 1) not in (1, 2, 3):
        raise ValueError(f"Unsupported JSON schema: {filename}")
    validate_sample_counts(data)
    return data


def image_digests(result):
    meta = result.get("image_metadata") or {}
    return {value.rsplit("@", 1)[-1].lower()
            for value in (meta.get("repo_digests") or []) + [meta.get("digest")]
            if isinstance(value, str) and re.fullmatch(
                r"sha256:[0-9a-fA-F]{64}", value.rsplit("@", 1)[-1])}


def check_comparability(first, second):
    if first["image"] != second["image"]:
        raise RuntimeError("Benchmarks used different image references.")
    a, b = image_digests(first), image_digests(second)
    if not a or not b:
        warn("One or both image digests are missing; image identity is unverified.")
    elif not a.intersection(b):
        warn("No shared repository digest; image content may differ (index vs manifest also possible).")
    for key in ("id", "architecture", "os"):
        x = (first.get("image_metadata") or {}).get(key)
        y = (second.get("image_metadata") or {}).get(key)
        if key == "id" and isinstance(x, str) and isinstance(y, str):
            x, y = x.removeprefix("sha256:"), y.removeprefix("sha256:")
        if x is not None and y is not None and x != y:
            warn(f"Image {key} differs: {x} vs {y}.")
    for key in ("hostname", "kernel", "architecture", "cpu_count", "memory_total_kib",
                "distribution_id", "distribution_version", "python_version"):
        x, y = first["system"].get(key), second["system"].get(key)
        if x is not None and y is not None and x != y:
            warn(f"System {key} differs: {x} vs {y}.")
    for key in ("runs", "warmups", "benchmark_version"):
        if first.get(key) != second.get(key):
            warn(f"{key} differs: {first.get(key)} vs {second.get(key)}.")
    for result in (first, second):
        if (result.get("engine_routing") or {}).get("identity_verified") is not True:
            warn(f"{result['engine']}: isolated routing verification not recorded; "
                 "older results remain readable but should be rechecked if routing is uncertain.")


def compare_results(first_file, second_file):
    first, second = read_results(first_file), read_results(second_file)
    check_comparability(first, second)
    if any(not r.get("resource_audits") for r in (first, second)):
        warn("Pre/post resource audits not recorded in one or both results (legacy format).")
    labels = [f"{r['engine']} {r.get('engine_version') or 'unknown'}" for r in (first, second)]
    print("\nKIRI vs PODMAN BENCHMARK COMPARISON")
    for i, result in enumerate((first, second)):
        print(f"  {labels[i]} | {result['system']['hostname']} | {result['system']['kernel']}")
    for result in (first, second):
        recovery = result.get("lifecycle_recovery") or {}
        if recovery.get("timeouts"):
            warn(f"{result['engine']}: Test B completed after a timeout and full restart; "
                 "reported latency is conditional on a successful attempt. "
                 "Do not interpret it as reliability or timeout-inclusive performance.")
    print(f"\n{'Operation':<24}{labels[0]:>20}{labels[1]:>20}{'Difference':>15}")
    for key, label in (("ps", "Container listing"), ("run", "Container execution")):
        a, b = (float(r["benchmarks"][key]["median_ms"]) for r in (first, second))
        if not all(math.isfinite(v) and v > 0 for v in (a, b)):
            raise ValueError(f"Invalid median for {key}.")
        if key == "run":
            # Compare only like-for-like Test B command protocols. Engine prefixes
            # differ intentionally; strip the recorded prefix before comparing.
            def workload(result):
                cmd = (result.get("benchmark_commands") or {}).get("run")
                prefix = result.get("engine_command_prefix")
                return cmd[len(prefix):] if cmd and prefix and cmd[:len(prefix)] == prefix else None
            protocols = [workload(r) for r in (first, second)]
            recovered = any((r.get("lifecycle_recovery") or {}).get("timeouts")
                            for r in (first, second))
            mismatch = all(p is not None for p in protocols) and protocols[0] != protocols[1]
            if recovered or mismatch:
                print(f"{label:<24}{a:>20.3f}{b:>20.3f}{'N/A':>15}")
                print("  Descriptive only: " + ("a timeout occurred in Test B." if recovered else
                      "Test B command protocols differ; rerun both with the same version."))
                continue
        difference = (a - b) / b * 100
        print(f"{label:<24}{a:>20.3f}{b:>20.3f}{difference:>+14.1f}%")
        winner = labels[0] if a < b else labels[1] if b < a else "Tie"
        print(f"  Faster: {winner} ({max(a, b) / min(a, b):.2f}x)")
    print("\nTimes are milliseconds; difference is relative to the second result.")
    print("Black-box measurements describe engines as configured.")
    print("Tests A/B are end-to-end CLI measurements, not isolated engine timings.")
    compare_http_results(first, second, labels)


def compare_http_results(first, second, labels):
    configs = [r.get("http_test") for r in (first, second)]
    if not any(configs):
        return
    print("\nTEST C: HTTP SERVICE AND NAME ROUTING")
    if not all(configs):
        print("Test C is missing from one result; no HTTP comparison.")
        return
    a, b = configs
    compatible = True
    single_start = any(c.get("protocol_version") == 2 for c in configs)
    keys = ("protocol_version", "warmups", "http_runs", "container_port",
                "response_bytes", "connection_mode", "host_lookup_mode", "container_lookup_mode",
                "network_mode", "readiness_poll_interval_ms", "readiness_timeout_s", "request_timeout_s")
    if single_start:
        keys += ("startup_mode", "startup_samples", "startup_warmups", "server_lifecycle")
    else:
        keys += ("runs",)
    for key in keys:
        if a.get(key) != b.get(key) or a.get(key) is None:
            warn(f"Test C configuration differs or is missing: {key}")
            compatible = False
    ids = [str(c.get("local_image_id") or "").removeprefix("sha256:").lower() for c in configs]
    if not re.fullmatch(r"[0-9a-f]{64}", ids[0]) or ids[0] != ids[1]:
        warn("Test C local image IDs do not match or are missing; no relative HTTP comparison.")
        compatible = False
    for result, config in zip((first, second), configs):
        if config.get("cleanup_recovery") or config.get("cleanup_errors"):
            warn(f"{result['engine']}: Test C cleanup interruption recorded; "
                 "HTTP results are descriptive only.")
            compatible = False
        if config.get("c3_status") != "ok":
            warn(f"{result['engine']}: C3 status: {config.get('c3_status', 'unknown')}")
    print(f"{'Operation':<29}{labels[0]:>20}{labels[1]:>20}{'Difference':>15}")
    for key, label in (("http_startup", "C1 startup/readiness"),
                       ("http_container_name", "C2 container name HTTP"),
                       ("http_published_port", "Published port baseline"),
                       ("http_host_name", "C3 host name routing")):
        values = []
        for result in (first, second):
            stats = result["benchmarks"].get(key)
            if stats is None:
                values.append(None)
                continue
            value = float(stats["median_ms"])
            if not math.isfinite(value) or value <= 0:
                raise ValueError(f"Invalid median for {key}.")
            values.append(value)
        if all(v is None for v in values):
            continue
        text_values = [f"{v:.3f}" if v is not None else "N/A" for v in values]
        difference = "N/A"
        if (compatible and key != "http_host_name" and
                not (single_start and key == "http_startup") and all(v is not None for v in values)):
            difference = f"{(values[0] - values[1]) / values[1] * 100:+.1f}%"
        print(f"{label:<29}{text_values[0]:>20}{text_values[1]:>20}{difference:>15}")
    if single_start:
        print("C1 is descriptive only for protocol 2: one startup observation, no startup warm-ups or ranking.")
    print(f"C3 paths: {labels[0]} = {a.get('c3_route')}; {labels[1]} = {b.get('c3_route')}")
    print("C3 is descriptive only: native routing and a reference proxy are different architectures.")
    print("Host routing uses an explicit loopback mapping; C2 uses container name lookup.")
    print("HTTP requests use fresh connections; readiness includes CLI, port discovery and polling.")


def _core_main(argv=None):
    parser = argparse.ArgumentParser(description="Kiri vs. Podman lifecycle and HTTP service benchmark")
    parser.add_argument("--version", action="version", version=BENCHMARK_VERSION)
    parser.add_argument("--engine", choices=("kiri", "podman"))
    parser.add_argument("--kiri-cli", help="Override bundled Kiri Docker CLI path")
    parser.add_argument("--kiri-socket", default=KIRI_SOCKET)
    parser.add_argument("--runs", type=int, default=DEFAULT_RUNS)
    parser.add_argument("--warmups", type=int, default=DEFAULT_WARMUPS)
    parser.add_argument("--skip-http", action="store_true", help="Run only original Tests A/B")
    parser.add_argument("--http-runs", type=int, default=DEFAULT_HTTP_RUNS,
                        help="Measured requests per HTTP path (default: 30)")
    parser.add_argument("--http-image", default=HTTP_IMAGE,
                        help="Python Alpine image; optionally pin with @sha256:<digest>")
    parser.add_argument("--kiri-http-port", type=int, default=80,
                        help="Kiri's existing HTTP router port; does not change its configuration")
    parser.add_argument("--no-pull", action="store_true",
                        help="Require preinstalled images; do not contact the image registry")
    parser.add_argument("--output", help="Output JSON filename")
    parser.add_argument("--overwrite", action="store_true", help="Allow replacing existing results")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--compare", nargs=2, metavar=("FIRST_JSON", "SECOND_JSON"))
    mode.add_argument("--prepare-only", action="store_true",
                      help="Pull required images for the selected engine; no benchmark measurements")
    mode.add_argument("--audit-only", action="store_true",
                      help="Read-only audit of benchmark resources in both installed engines")
    mode.add_argument("--verify-only", action="store_true",
                      help="Verify engine identity and listing; no pull, timing or JSON output")
    parser.add_argument("--ignore-outliers", action="store_true",
                        help="Filter A/B outliers; retain unchanged .raw.json alongside filtered output")
    parser.add_argument("--outlier-factor", type=float, default=3.0,
                        help="Median ratio threshold (>1; default 3)")
    parser.add_argument("--max-outliers", type=int, default=2,
                        help="Maximum exclusions per A/B test (default 2)")
    parser.add_argument("--min-retained-pct", type=float, default=0,
                        help="Minimum retained percentage, 0 disables (default 0)")
    parser.add_argument("--filter-json", type=Path,
                        help="Apply outlier policy to an existing JSON file")
    args = parser.parse_args(argv)
    try:
        if args.compare:
            compare_results(*args.compare)
        elif args.prepare_only:
            if args.no_pull:
                parser.error("--prepare-only cannot be combined with --no-pull")
            prefix, _, env, _ = preflight(args.engine or detect_engine(), args.kiri_cli, args.kiri_socket)
            prepare_images(prefix, env=env, include_http=not args.skip_http, http_image=args.http_image)
            print("Image preparation completed; no benchmark measurements recorded.")
        elif args.audit_only:
            env, _ = engine_environment()
            report = audit_resources(args.engine, env=env, kiri_cli=args.kiri_cli,
                                     kiri_socket=args.kiri_socket)
            require_clean_audit(report)
            print("Resource audit completed; no benchmark-prefixed resources found in audited stores.")
        elif args.verify_only:
            preflight(args.engine or detect_engine(), args.kiri_cli, args.kiri_socket)
            print("Preflight completed; no images pulled or benchmarks run.")
        else:
            if args.runs < 1 or args.warmups < 0:
                parser.error("--runs must be positive and --warmups nonnegative")
            if args.http_runs < 1 or not 1 <= args.kiri_http_port <= 65535:
                parser.error("--http-runs must be positive and --kiri-http-port must be 1..65535")
            run_suite(args.engine or detect_engine(), args.runs, args.warmups,
                      args.output, args.kiri_cli, args.kiri_socket, args.overwrite,
                      include_http=not args.skip_http, http_runs=args.http_runs,
                      http_image=args.http_image, kiri_http_port=args.kiri_http_port, no_pull=args.no_pull)
    except (RuntimeError, OSError, ValueError, KeyError, TypeError,
            AttributeError, subprocess.TimeoutExpired, http.client.HTTPException) as error:
        print(f"\nERROR: {error}", file=sys.stderr)
        return 1
    return 0



# Integrated filtering and comparison support (previously separate companions).
import copy
import io
TESTS = ("ps", "run")
from contextlib import redirect_stdout, redirect_stderr


def _run_core_compare(raw_paths):
    """Invoke the original comparison logic directly, not via another Python script."""
    stdout, stderr = io.StringIO(), io.StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        rc = _core_main(["--compare", *raw_paths])
    return rc, stdout.getvalue(), stderr.getvalue()

def filter_samples(values, factor=3.0, max_removed=2, min_retained_pct=0.0):
    """Filter only isolated >=factor-fold deviations from the *raw median*.

    Remove at most max_removed and ensure retention >= min_retained_pct.
    If either restriction fails, flag the run as unstable and retain all samples.
    Require at least three remaining values regardless of percentage.
    The threshold is inclusive; both exceptionally slow and fast samples
    are flagged. Never alter the input sequence.
    """
    samples = [float(x) for x in values]
    if not samples or not all(math.isfinite(x) and x >= 0 for x in samples):
        raise ValueError("Samples must be nonempty, finite, nonnegative numbers")
    if factor <= 1 or not math.isfinite(factor):
        raise ValueError("Outlier factor must be finite and greater than 1")
    if isinstance(max_removed, bool) or not isinstance(max_removed, int) or max_removed < 0:
        raise ValueError("Maximum excluded samples must be a nonnegative integer")
    if (isinstance(min_retained_pct, bool) or
            not isinstance(min_retained_pct, (int, float)) or
            not math.isfinite(min_retained_pct) or
            not 0 <= min_retained_pct <= 100):
        raise ValueError("Minimum retained percentage must be between 0 and 100")
    baseline = statistics.median(samples)
    if baseline == 0.0:
        # An all-zero (or mostly-zero) distribution is unsuitable for ratios.
        return samples, [], "zero_median", baseline
    candidates = [i for i, x in enumerate(samples)
                  if x >= factor * baseline or x <= baseline / factor]
    if not candidates:
        return samples, [], "no_outliers", baseline
    if len(candidates) > max_removed:
        return samples, [], "unstable_too_many_outliers", baseline
    if len(samples) - len(candidates) < 3:
        return samples, [], "unstable_too_few_samples", baseline
    if (len(samples) - len(candidates)) * 100 < min_retained_pct * len(samples):
        return samples, [], "unstable_low_retention", baseline
    excluded = set(candidates)
    return ([x for i, x in enumerate(samples) if i not in excluded],
            [{"run": i + 1, "value_ms": samples[i]} for i in candidates],
            "filtered", baseline)


def apply_filter(document, factor, max_removed, min_retained_pct=0.0):
    output = copy.deepcopy(document)
    if not isinstance(output.get("benchmarks"), dict):
        raise ValueError("JSON does not contain a benchmarks object")
    summaries = {}
    for test in TESTS:
        stats = output["benchmarks"].get(test)
        if not isinstance(stats, dict) or not isinstance(stats.get("samples_ms"), list):
            raise ValueError(f"Missing benchmarks.{test}.samples_ms: inspect JSON schema")
        raw = stats["samples_ms"]
        retained, removed, status, raw_median = filter_samples(raw, factor, max_removed, min_retained_pct)
        # Existing keys are updated in place, preserving the core JSON schema.
        stats["samples_ms"] = retained
        stats["count"] = len(retained)
        stats["minimum_ms"] = min(retained)
        stats["maximum_ms"] = max(retained)
        stats["mean_ms"] = statistics.mean(retained)
        stats["median_ms"] = statistics.median(retained)
        stats["stdev_ms"] = statistics.stdev(retained) if len(retained) > 1 else 0.0
        summaries[test] = {
            "status": status, "raw_count": len(raw), "retained_count": len(retained),
            "raw_median_ms": raw_median, "removed": removed,
        }
    output["outlier_analysis"] = {
        "implementation_version": BENCHMARK_VERSION,
        "method": "two_sided_multiplicative_median_threshold",
        "factor": factor,
        "maximum_removed_per_test": max_removed,
        "minimum_retained_pct": float(min_retained_pct),
        "http_filtering": "disabled; HTTP data preserved without modification",
        "tests": summaries,
        "raw_samples_preserved_in": "sibling .raw.json file",
    }
    return output


def parse_wrapper_args(argv):
    p = argparse.ArgumentParser(add_help=False)
    p.add_argument("--ignore-outliers", "--inbnore-outlines", action="store_true",
                   dest="ignore_outliers")
    p.add_argument("--outlier-factor", type=float, default=3.0)
    p.add_argument("--max-outliers", type=int, default=2)
    p.add_argument("--min-retained-pct", type=float, default=0.0,
                   help="Minimum retained share (0-100); 0 disables percentage floor")
    p.add_argument("--filter-json", type=Path, default=None,
                   help="Filter an existing benchmark JSON without rerunning it")
    known, passthrough = p.parse_known_args(argv)
    return known, passthrough


def option_value(argv, name):
    hits = [i for i, arg in enumerate(argv) if arg == name or arg.startswith(name + "=")]
    if not hits:
        return None
    index = hits[-1]
    if argv[index].startswith(name + "="):
        return argv[index].split("=", 1)[1]
    if index + 1 >= len(argv):
        raise ValueError(f"Missing value for {name}")
    return argv[index + 1]


def replace_option(argv, name, value):
    result = argv[:]
    for i, arg in enumerate(result):
        if arg == name:
            if i + 1 >= len(result):
                raise ValueError(f"Missing value for {name}")
            result[i + 1] = str(value)
            return result
        if arg.startswith(name + "="):
            result[i] = f"{name}={value}"
            return result
    return result + [name, str(value)]




def _raw_sibling(path):
    """Locate the unmodified companion output without guessing other paths."""
    return path.with_name(path.stem + ".raw" + path.suffix)


def _load_verified_pair(path):
    """Require exact reproducibility of filtered A/B from sibling raw JSON.

    All other fields (including Test C and benchmark configuration) must be
    unchanged. This also verifies the filtering metadata and retained counts.
    """
    raw_path = _raw_sibling(path)
    if not raw_path.is_file():
        raise ValueError(f"Missing original measurements: {raw_path}")
    with path.open(encoding="utf-8") as fh:
        filtered = json.load(fh)
    with raw_path.open(encoding="utf-8") as fh:
        original = json.load(fh)
    meta = filtered.get("outlier_analysis")
    if not isinstance(meta, dict):
        raise ValueError(f"Missing filtering metadata: {path}")
    factor = meta.get("factor")
    max_removed = meta.get("maximum_removed_per_test")
    if (not isinstance(factor, (float, int)) or isinstance(factor, bool)
            or not math.isfinite(factor) or factor <= 1
            or not isinstance(max_removed, int) or isinstance(max_removed, bool)
            or max_removed < 0):
        raise ValueError(f"Invalid filter settings in {path}")
    min_pct = meta.get("minimum_retained_pct", 0.0)
    if (isinstance(min_pct, bool) or not isinstance(min_pct, (int, float)) or
            not math.isfinite(min_pct) or not 0 <= min_pct <= 100):
        raise ValueError(f"Invalid minimum retained percentage in {path}")
    expected = apply_filter(original, factor, max_removed, min_pct)
    # v1.5.0/v1.5.1 did not record the new, opt-in percentage setting.
    if "minimum_retained_pct" not in meta:
        expected["outlier_analysis"].pop("minimum_retained_pct")
    # Historical v1.5.0 outputs must remain valid; version in metadata is
    # inherited from the saved filtering process, not today's software.
    expected["outlier_analysis"]["implementation_version"] = meta.get("implementation_version")
    # Retrospective --filter-json may use a different provenance label.
    expected["outlier_analysis"]["raw_samples_preserved_in"] = meta.get("raw_samples_preserved_in")
    if filtered != expected:
        raise ValueError(f"Filtered JSON or outlier metadata disagrees with raw measurements: {path}")
    return filtered, raw_path


def _filtered_compare(args):
    """Use the original core to validate and report Test C on unmodified raw
    documents, and report filtered Test A/B without violating core's raw
    sample-count invariants. Neither file is modified or benchmarked again.
    """
    position = args.index("--compare")
    paths = [Path(x) for x in args[position + 1:]]
    if position or len(paths) != 2:
        raise ValueError("Filtered comparison usage: --compare FILTERED_KIRI.json FILTERED_PODMAN.json")
    documents, originals = [], []
    for path in paths:
        doc, raw_path = _load_verified_pair(path)
        documents.append(doc)
        originals.append(raw_path)
    # Both engines must use one identical filtering policy; retained counts
    # may differ naturally and are NOT a comparison constraint.
    policies = [(d["outlier_analysis"]["factor"],
                 d["outlier_analysis"]["maximum_removed_per_test"],
                 d["outlier_analysis"].get("minimum_retained_pct", 0.0))
                for d in documents]
    if policies[0] != policies[1]:
        raise ValueError("Filtering policies differ between compared results")
    # The core enforces original test setup, engine and Test C eligibility.
    returncode, raw_stdout, raw_stderr = _run_core_compare([str(x) for x in originals])
    if returncode:
        if raw_stdout:
            print(raw_stdout, end="")
        if raw_stderr:
            print(raw_stderr, end="", file=sys.stderr)
        return returncode
    anchor = "TEST C: HTTP SERVICE AND NAME ROUTING"
    if anchor not in raw_stdout:
        raise ValueError("Core comparison did not provide the expected Test C report; cannot preserve its comparability rules")
    print("KIRI vs PODMAN BENCHMARK COMPARISON — filtered A/B (v1.5.3)")
    print("The integrated comparator validated both unchanged raw documents and Test C.")
    factor, maximum, minimum = policies[0]
    print(f"Filtering: factor={factor:g}; max exclusions={maximum}; minimum retained={minimum:g}%")
    for name, doc in zip(("First", "Second"), documents):
        print(f"  {name}: {doc.get('engine', doc.get('engine_name', 'engine'))}")
    print("\nOperation                     First (ms)   Second (ms)  Difference")
    for key, label in (("ps", "Container listing"), ("run", "Container execution")):
        left, right = (doc["benchmarks"][key]["median_ms"] for doc in documents)
        if not all(isinstance(v, (int, float)) and math.isfinite(v) and v >= 0 for v in (left, right)):
            raise ValueError(f"Invalid filtered {key} median")
        percent = (left / right - 1) * 100 if right else float("nan")
        print(f"{label:<29} {left:>10.3f}   {right:>10.3f}   {percent:>+8.1f}%")
        if left != right and min(left, right) > 0:
            print(f"  Faster: {'first' if left < right else 'second'} ({max(left, right)/min(left, right):.2f}x)")
        elif left == right:
            print("  Equal medians")
        for title, doc in (("first", documents[0]), ("second", documents[1])):
            info = doc["outlier_analysis"]["tests"][key]
            print(f"  {title}: {info['retained_count']}/{info['raw_count']} retained; {info['status']}")
    print("\nTimes are milliseconds; difference is relative to the second result.")
    print("Tests A/B are end-to-end CLI measurements, not isolated engine timings.")
    print("\n" + anchor + raw_stdout.split(anchor, 1)[1], end="")
    return 0


def main(argv=None):
    opts, args = parse_wrapper_args(sys.argv[1:] if argv is None else argv)
    if "--version" in args:
        print(f"Kiri vs. Podman Benchmark {BENCHMARK_VERSION}")
        return 0
    if "--compare" in args:
        # Legacy comparison stays delegated to the original core.
        paths = [Path(x) for x in args[args.index("--compare") + 1:]]
        if len(paths) == 2 and all(p.is_file() for p in paths):
            docs = []
            for path in paths:
                with path.open(encoding="utf-8") as fh:
                    docs.append(json.load(fh))
            if all(isinstance(doc.get("outlier_analysis"), dict) for doc in docs):
                return _filtered_compare(args)
            if any("outlier_analysis" in doc for doc in docs):
                raise ValueError("Do not mix filtered and unfiltered JSON documents")
        return _core_main(args)
    if opts.outlier_factor <= 1 or not math.isfinite(opts.outlier_factor):
        raise ValueError("--outlier-factor must be finite and greater than 1")
    if opts.max_outliers < 0:
        raise ValueError("--max-outliers must be nonnegative")
    if not math.isfinite(opts.min_retained_pct) or not 0 <= opts.min_retained_pct <= 100:
        raise ValueError("--min-retained-pct must be between 0 and 100")
    if opts.filter_json is not None:
        output = option_value(args, "--output")
        if not output:
            raise ValueError("--filter-json requires --output for a NEW JSON file")
        target = Path(output)
        if target.resolve() == opts.filter_json.resolve():
            raise ValueError("Refusing to overwrite original raw measurements")
        overwrite = "--overwrite" in args
        if target.exists() and not overwrite:
            raise FileExistsError(f"Output exists: {target}")
        with opts.filter_json.open(encoding="utf-8") as stream:
            source = json.load(stream)
        processed = apply_filter(source, opts.outlier_factor, opts.max_outliers, opts.min_retained_pct)
        processed["outlier_analysis"]["raw_samples_preserved_in"] = str(opts.filter_json)
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("w" if overwrite else "x", encoding="utf-8") as stream:
            json.dump(processed, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
        print(f"Filtered JSON: {target}; original unchanged: {opts.filter_json}")
        for key, info in processed["outlier_analysis"]["tests"].items():
            print(f"  {key}: {info['status']}; removed {info['removed']}")
        return 0
    if not opts.ignore_outliers:
        return _core_main(args)
    # Nonbenchmark operations do not need postprocessing.
    if any(x in args for x in ("--audit-only", "--prepare-only", "--verify-only", "--help")):
        return _core_main(args)
    output = option_value(args, "--output")
    if not output:
        raise ValueError("With --ignore-outliers, specify --output explicitly")
    target = Path(output)
    raw = target.with_name(target.stem + ".raw" + target.suffix)
    if target.resolve() == raw.resolve():
        raise ValueError("Filtered output cannot coincide with raw output")
    overwrite = "--overwrite" in args
    if not overwrite and (target.exists() or raw.exists()):
        raise FileExistsError("Output exists; choose fresh filenames (or --overwrite).")
    modified = replace_option(args, "--output", str(raw))
    print(f"[v{BENCHMARK_VERSION}] Original measurements -> {raw}", flush=True)
    rc = _core_main(modified)
    if rc:
        print("Benchmark failed; no filtered JSON generated.", file=sys.stderr)
        return rc
    with raw.open(encoding="utf-8") as handle:
        document = json.load(handle)
    filtered = apply_filter(document, opts.outlier_factor, opts.max_outliers, opts.min_retained_pct)
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("w" if overwrite else "x", encoding="utf-8") as handle:
        json.dump(filtered, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
    print(f"\n[v{BENCHMARK_VERSION}] Filtered comparison-ready JSON -> {target}")
    print(f"[v{BENCHMARK_VERSION}] Complete, unchanged benchmark output -> {raw}")
    for test, summary in filtered["outlier_analysis"]["tests"].items():
        print(f"  {test}: {summary['status']}; "
              f"excluded {len(summary['removed'])}/{summary['raw_count']}")
        for item in summary["removed"]:
            print(f"    excluded run {item['run']}: {item['value_ms']:.3f} ms")
    return 0



if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, json.JSONDecodeError) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        sys.exit(2)
