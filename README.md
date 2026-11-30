# Kiri vs. Podman on Linux — Python Benchmark

**Version 1.4.0 · Python 3.10+ (intended minimum) · Standard library only**

A Python command-line tool for reproducible, black-box, end-to-end performance measurements of Kiri and Podman on Linux. It measures container CLI operations, container lifecycle latency, HTTP service readiness, and HTTP request latency through several networking paths.

The project provides the benchmark implementation, regression tests, methodology, and instructions for generating and comparing your own local results. The author's measured performance data, rankings, and JSON datasets are not included.

## Contents

- [Kiri vs. Podman on Linux — Python Benchmark](#kiri-vs-podman-on-linux--python-benchmark)
  - [Contents](#contents)
  - [Scope and methodology](#scope-and-methodology)
  - [Benchmark workloads](#benchmark-workloads)
    - [Tests A and B: CLI and lifecycle](#tests-a-and-b-cli-and-lifecycle)
    - [Test C: HTTP service and name routing](#test-c-http-service-and-name-routing)
  - [Requirements](#requirements)
  - [Quick start](#quick-start)
    - [1. Check the version and run regression tests](#1-check-the-version-and-run-regression-tests)
    - [2. Verify engine identities](#2-verify-engine-identities)
    - [3. Audit existing benchmark resources](#3-audit-existing-benchmark-resources)
    - [4. Prepare images outside measurement](#4-prepare-images-outside-measurement)
    - [5. Run both benchmarks](#5-run-both-benchmarks)
    - [6. Compare the local results](#6-compare-the-local-results)
    - [7. Perform a final standalone audit](#7-perform-a-final-standalone-audit)
  - [Command-line options](#command-line-options)
  - [Results and interpretation](#results-and-interpretation)
    - [Local JSON and summary statistics](#local-json-and-summary-statistics)
    - [Comparability and limitations](#comparability-and-limitations)
  - [Resource audits and error recovery](#resource-audits-and-error-recovery)
  - [Troubleshooting](#troubleshooting)
  - [Validated environments](#validated-environments)
  - [Regression tests](#regression-tests)
  - [What's new in v1.4.0](#whats-new-in-v140)
  - [License and Use](#license-and-use)
  - [Contact](#contact)

## Scope and methodology

The unit of comparison is **Kiri versus Podman within the same Linux environment**, not one Linux distribution versus another. Both engines are evaluated as configured on that system.

Use the releases available for the selected distribution. Matching engine versions across distributions is neither required nor a goal. Record the actual installed releases and system configuration for reproducibility.

For each comparison:

- Use the same Linux host or virtual machine, benchmark version, workload definitions, images, and iteration counts for both engines.
- Verify the actual engine identity and endpoint before measuring.
- Prepare container images before measurement and check their recorded identities. Matching tags alone do not guarantee matching image content.
- Run the engines sequentially, not concurrently. Either order is supported; the examples below use Kiri first. Avoid running concurrent benchmark instances because the resource audits operate across both engine stores.
- Keep the resource configuration and background workload reasonably consistent. For a more rigorous experiment, repeat paired runs in alternating order and retain each result separately.
- Keep warm-ups separate from measured samples. Do not discard valid outliers selectively or treat a recovered run as evidence of timeout-free operation.

Tests A and B measure elapsed wall-clock time around complete CLI invocations, including client startup, communication, engine work and command completion. Test C measures HTTP service readiness or HTTP request latency, as defined below. These are not isolated measurements of internal engine components.

Security, privilege models, isolation guarantees, resource consumption, and cross-distribution performance rankings are outside the scope of this benchmark. Engine routing verification is used to ensure that measurements reach the intended engine, not to assess security.

## Benchmark workloads

| Test | Workload | Measurement and interpretation |
| --- | --- | --- |
| A | Container listing (`ps`) | End-to-end CLI latency; comparative under controlled conditions. |
| B | Container startup, execution of `/bin/true`, and automatic removal | End-to-end lifecycle latency; comparative under controlled conditions without recorded timeout recovery. Networking is disabled. |
| C1 | Start an HTTP service and wait for a valid response | One descriptive readiness observation; includes CLI invocation, published-port discovery and readiness polling. No startup ranking. |
| C2 | Container-to-container HTTP using the service container's name | Request latency from a client container on the same user-defined network; comparative when the HTTP configurations and image identities match and no cleanup interruption is recorded. |
| Published-port baseline | Host-to-container HTTP via an explicitly published loopback port | Request latency through the published-port path; comparative under the same HTTP comparability conditions. |
| C3 | Host-name HTTP routing | Kiri's native router versus a host-side Python reference proxy for Podman. Descriptive only because the routing architectures differ. |

### Tests A and B: CLI and lifecycle

The commands below show the common workload after the engine-specific executable and routing arguments:

```text
ps
run --rm --network none --pull=never --name <unique-benchmark-name> docker.io/library/alpine:3.22 /bin/true
```

Each operation has its own warm-up and measured iterations. Test B uses a unique container name for each invocation to enable targeted recovery if necessary. Since networking is disabled, Test B does **not** measure container-name resolution or HTTP routing.

### Test C: HTTP service and name routing

Test C uses an embedded Python HTTP server in `docker.io/library/python:3.13-alpine`. It serves a `/health` endpoint with a run-specific response token. The client checks the HTTP status, body and content length before accepting a measurement.

Version 1.4.0 uses persistent services instead of repeatedly creating and destroying HTTP server containers:

- **C1:** Start one service with a port published on `127.0.0.1`. Record a single successful readiness observation, without startup warm-ups.
- **C2:** Reuse that service. A separate client container resolves the service by container name and performs the configured warm-up and measured requests. Client container startup is outside the request measurements.
- **Published-port baseline:** Reuse the same service and issue requests from the Linux host through its published loopback port.
- **C3 (Kiri):** Start a separate service without publishing its port. Access it through Kiri's existing native HTTP router using the generated `<container-name>.kiri.localhost` authority and an explicit loopback connection.
- **C3 (Podman):** Reuse the published service through the benchmark's host-side Python reference proxy, which routes requests by HTTP `Host` header. This is a reference implementation, not a claim that Podman has an equivalent built-in router.

Each repeated HTTP path uses fresh TCP connections, not persistent HTTP connections. The tool records lookup time, TCP connection time, elapsed time to response headers, and total elapsed time through reading the response body. Response validation and connection teardown occur outside the reported total. The time to response headers is cumulative from the beginning of the request, not an additional independent phase.

C2 exercises real container-name lookup. The host paths use explicit IPv4 loopback addresses; C3 tests host-name routing through the `Host` header rather than the host operating system's DNS configuration. The published-port baseline is a separate reference path, not a substitute for C3.

C1 is a single observation, not a startup-latency distribution. C3 is not an apples-to-apples engine speed comparison. Neither receives a relative performance ranking in the v1.4.0 HTTP protocol (version 2).

## Requirements

- A Linux host or Linux VM with Kiri and Podman installed and functional for a paired comparison.
- Python 3.10 or later is the intended minimum. No third-party Python packages are required; the minimum version has not been independently validated in the reported integration runs.
- The `kiri` and `podman` commands must be discoverable in `PATH`, with the necessary existing access to their respective local engines.
- Kiri's bundled Docker-compatible client and local Unix socket must be accessible. The default socket is `/run/kiri/docker.sock`; supported automatic client locations include `/usr/libexec/kiri/docker` and `/usr/lib/kiri/docker`.
- Test C requires working user-defined container networking, published loopback ports, and, for Kiri C3, its native HTTP router. The default router port is `80`; use `--kiri-http-port` if the existing router is configured differently.
- Registry access is required to pull the default images unless they are already available locally and `--no-pull` is used.

Default images:

| Purpose | Image |
| --- | --- |
| Tests A/B | `docker.io/library/alpine:3.22` |
| Test C | `docker.io/library/python:3.13-alpine` |

The benchmark does not install or upgrade the engines, change their privilege configuration, or reconfigure their services. Use the engines normally installed on your distribution.

## Quick start

Download or clone the repository, or extract the release archive into a new directory. Open a terminal in the directory containing `compare_kiri_podman_vms.py` and `test_http_benchmark.py`.

### 1. Check the version and run regression tests

```bash
python3 --version
python3 compare_kiri_podman_vms.py --version
python3 -m unittest -v test_http_benchmark.py
```

For this release, expect benchmark version `1.4.0` and 55 passing regression tests. Some tests deliberately simulate errors and print warnings; the final test status should be `OK`.

### 2. Verify engine identities

```bash
python3 compare_kiri_podman_vms.py --engine kiri --verify-only
python3 compare_kiri_podman_vms.py --engine podman --verify-only
```

Kiri verification checks the actual Docker-compatible server identity and Kiri product version using its bundled client and explicit Unix socket. Podman verification uses the native local CLI (`--remote=false`). Both verify listing functionality without pulling images or recording measurements.

Routing variables such as `DOCKER_HOST`, `DOCKER_CONTEXT` and `CONTAINER_HOST` are removed from the benchmark's child-process environment so that they do not redirect engine commands. The parent shell environment is not modified.

If the Kiri client is installed elsewhere, provide `--kiri-cli /path/to/bundled/docker`. If necessary, provide `--kiri-socket /absolute/path/to/socket`. Use these overrides consistently for commands that access or audit Kiri.

### 3. Audit existing benchmark resources

```bash
python3 compare_kiri_podman_vms.py --audit-only
```

For a two-engine comparison, both stores should report `clean`. If an audit reports leftovers or cannot verify a store, investigate before continuing. The audit is read-only.

### 4. Prepare images outside measurement

```bash
python3 compare_kiri_podman_vms.py --engine kiri --prepare-only
python3 compare_kiri_podman_vms.py --engine podman --prepare-only
```

Preparation pulls the required images into the selected engine's store without recording benchmark measurements. The benchmark also supports automatic, untimed preparation if `--no-pull` is omitted.

### 5. Run both benchmarks

The following commands use 30 measured iterations for each A/B operation, three warm-ups, and 100 measured HTTP requests for each repeated HTTP path. C1 remains one descriptive observation.

Run Kiri:

```bash
python3 compare_kiri_podman_vms.py --engine kiri --runs 30 --warmups 3 --http-runs 100 --no-pull --output kiri_results.json
```

After it completes, run Podman:

```bash
python3 compare_kiri_podman_vms.py --engine podman --runs 30 --warmups 3 --http-runs 100 --no-pull --output podman_results.json
```

`--no-pull` requires the images to be present locally and disables registry pulls by the benchmark. Container execution also explicitly prohibits implicit image pulls. The benchmark will not overwrite existing result files unless `--overwrite` is supplied. Prefer distinct filenames for independent repetitions.

### 6. Compare the local results

```bash
python3 compare_kiri_podman_vms.py --compare kiri_results.json podman_results.json
```

Review the comparison and any warnings. Both result files should come from the same environment and matching experimental conditions.

### 7. Perform a final standalone audit

```bash
python3 compare_kiri_podman_vms.py --audit-only
```

Automatic pre/post audits are also part of each benchmark run. The standalone audit provides an additional check after both runs and comparison.

## Command-line options

| Option | Purpose |
| --- | --- |
| `--help` | Show the complete command-line help. |
| `--version` | Print the benchmark version. |
| `--engine kiri` / `--engine podman` | Select the engine explicitly. |
| `--verify-only` | Verify engine identity and listing functionality without benchmarking. |
| `--audit-only` | Read-only audit of benchmark-prefixed containers and networks. |
| `--prepare-only` | Pull the selected engine's required images without measurements. |
| `--runs N` | Measured iterations per A/B operation; default: 15. |
| `--warmups N` | Warm-up iterations per A/B operation and repeated HTTP path; default: 3. |
| `--http-runs N` | Measured requests per repeated HTTP path; default: 30. |
| `--skip-http` | Run only Tests A and B; also limits image preparation to A/B when used with `--prepare-only`. |
| `--http-image IMAGE` | Override the HTTP image, optionally pinning it by digest. Use a compatible Python image. |
| `--kiri-cli PATH` | Override the path to Kiri's bundled Docker-compatible client. |
| `--kiri-socket PATH` | Override the absolute path to Kiri's local Unix socket. |
| `--kiri-http-port PORT` | Specify Kiri's existing HTTP router port; default: 80. Does not reconfigure the router. |
| `--no-pull` | Require local images and omit registry pulls during a run. |
| `--output FILE` | Set the output JSON filename. |
| `--overwrite` | Explicitly permit replacement of an existing output file. |
| `--compare FIRST_JSON SECOND_JSON` | Compare previously generated complete result files. |

If both engines are discoverable, explicitly select the engine for verification, preparation and benchmark execution. The comparison, preparation, standalone audit and verification modes are mutually exclusive. `--prepare-only` cannot be combined with `--no-pull`.

## Results and interpretation

### Local JSON and summary statistics

Version 1.4.0 writes JSON schema version 3 and uses HTTP measurement protocol version 2. A completed result records:

- Benchmark and engine versions, engine routing metadata, and system information (including distribution, kernel, architecture, Python version, CPU count and available system memory capacity).
- Image identity metadata where available, workload commands, iteration counts, and HTTP configuration.
- Individual measured samples, sample count, minimum, maximum, arithmetic mean, median and sample standard deviation; HTTP phase statistics where applicable.
- Lifecycle recovery information, HTTP route status, cleanup events and resource audit results.

Measurements are in milliseconds and use a monotonic, high-resolution performance counter. Warm-up samples are not included in the summary statistics. The median is the primary statistic displayed by the comparison command; retain the complete sample distribution when interpreting variability.

### Comparability and limitations

The tool reports differences in recorded system configuration, benchmark version, iteration counts, and image identity. Some differences are warnings rather than hard errors. **A displayed numerical comparison does not by itself establish that the experiment was controlled.** Resolve material mismatches before interpreting the results. Missing image identity information leaves exact equivalence unverified.

For eligible operations, relative differences are computed from the medians, with the second result as the reference. The comparison is descriptive, not a statistical significance test. A single pair of runs does not establish reproducibility across independent sessions or machines.

C1 and C3 are descriptive only in protocol version 2. Relative HTTP comparisons are also suppressed for incompatible HTTP configurations, missing or unequal local HTTP image IDs, or recorded Test C cleanup interruptions. Recovered Test B runs are reported without relative lifecycle rankings. A failed C3 route is reported explicitly rather than populated with invented samples.

Older supported result formats remain readable, but HTTP protocol version 1 (repeated startup) is not directly comparable to version 2 (persistent services). Rerun both engines with the same benchmark release for a controlled experiment.

CLI latency is not isolated engine execution time. Container-name HTTP measurements are not a pure DNS benchmark, and C3 does not measure host DNS resolution. The lightweight HTTP workload is not a throughput, concurrency or production application benchmark. Virtualization, host scheduling, background activity, storage, networking and engine configuration can influence observed latency.

Result and diagnostic JSON files are generated locally. They may contain system identifiers, raw samples and diagnostic details. Review them before sharing. No author-generated measurements or datasets are distributed with this release.

## Resource audits and error recovery

The benchmark uses uniquely named temporary resources with the `kpbench-` prefix. It does not automatically prune engine stores or remove unrelated containers, networks or images.

- **Pre/post audits:** Read-only checks inspect container and network names in both accessible local engine stores. A dirty or unverifiable audit blocks certification of a clean result. An absent engine is reported separately, not represented as an audited clean store.
- **Test B recovery:** A command timeout triggers targeted cleanup of the exact affected container. After verified cleanup, the entire Test B attempt may be restarted once, including warm-ups. The discarded attempt and timeout are recorded. A repeated timeout or unverifiable cleanup aborts the run rather than silently substituting samples.
- **Test C cleanup:** The server, client and temporary network are removed after the HTTP workloads. Cleanup errors receive bounded, exact-resource recovery and state verification outside measured intervals. If recovery succeeds, completed samples are retained, the interruption is recorded, and HTTP results are treated as descriptive only.
- **Incomplete-run diagnostics:** An unrecoverable workload, cleanup or audit failure prevents a new complete result file. Where possible, a separate `*.failed-*.json` diagnostic preserves available completed measurements and error information. Incomplete diagnostics are not valid comparison inputs.

A clean audit establishes that no benchmark-prefixed containers or networks were found in the audited stores. It does not prove the absence of all kernel-level resources, processes, or unrelated engine state. Prepared images remain available for future runs.

## Troubleshooting

If your environment reports a container shutdown warning such as `StopSignal SIGTERM failed to stop container`, review the benchmark's cleanup messages and run a final standalone resource audit after testing:

```bash
python3 compare_kiri_podman_vms.py --audit-only
```

If both engine stores report `clean`, no benchmark-prefixed containers or networks remain visible in the audited stores. The audit is read-only: it verifies cleanup but does not remove resources or repair engine errors. If the audit reports remaining resources or cannot verify their state, investigate the reported issue before starting another benchmark. Do not prune unrelated resources.

A clean audit does not override any recorded cleanup interruption or change the comparison eligibility of the existing measurements.

## Validated environments

Version 1.4.0 was functionally tested in VirtualBox Linux VMs running Fedora 45, CachyOS and Lubuntu 26.04.1 LTS, using the installed Kiri and Podman releases on each distribution. All benchmark workloads completed without distribution-specific code changes. The 55-test regression suite passed on all three distributions.

These checks demonstrate portability across the tested environments, not universal compatibility or error-free operation. Engine and system versions are recorded in locally generated results for reproducibility.

## Regression tests

Run the included suite with:

```bash
python3 -m unittest -v test_http_benchmark.py
```

The 55 tests cover real loopback HTTP interactions and mocked engine operations, including engine routing, response validation, persistent-service lifecycle and request counts, bounded recovery, cross-engine audits, image preparation, result validation, and comparison rules. They do not replace integration testing against actual installed container engines.

## What's new in v1.4.0

- Preserves the A/B workload definitions and their independent iteration counts.
- Replaces repeated HTTP service startup with persistent services and a single descriptive C1 observation.
- Reuses the published service for C2 and the published-port baseline; uses a separate unpublished service for Kiri C3 or the existing published service through Podman's reference proxy.
- Reports explicit progress for C1, C2, the published-port baseline, C3, and final cleanup.
- Introduces HTTP protocol version 2 and retains supported legacy result reading.
- Retains verified engine routing, pre/post audits, targeted cleanup, bounded recovery, and incomplete-run diagnostics.
- Supports separate image preparation and no-pull benchmark execution.
- Completes functional integration validation across Fedora, CachyOS, and Lubuntu without modifying the benchmark implementation.

## License and Use

Copyright (c) 2026 Anatoly S. Krivitsky, Ph.D.  
All rights reserved.

Permission is granted, free of charge, to use, copy, distribute, and publish this code, provided that the copyright notice and permission notice are preserved.

This code is provided "as is", without warranty of any kind. The user assumes all responsibility and risk for its use. Under no circumstances shall the author be liable for damages, lost profits, data loss, business interruption, or other losses arising from the use of, inability to use, or reliance on this code.

See `LICENSE` for complete usage terms.

## Contact

[akrivitsky.dev@proton.me](mailto:akrivitsky.dev@proton.me)
