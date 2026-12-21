# Kiri vs. Podman: a Linux benchmarking tool

A self-contained Python tool for measuring selected **end-to-end container operations** with [Kiri](https://runkiri.com/) and [Podman](https://podman.io/) on the **same Linux system**. It runs real CLI commands, checks that each engine is the intended one, records individual observations, and produces a reproducible comparison report.

**No third-party Python packages are required.** The project includes one benchmark script and three optional regression-test modules.

## What is benchmarking, and why use it?

**Benchmarking** means running a defined workload under controlled conditions, measuring it repeatedly, and analyzing the observations. It helps replace impressions such as “engine X feels faster” with measurements that another user can reproduce.

For container tools, a benchmark can help you:

- Understand the latency of routine operations, such as listing containers or starting a short-lived container.
- Compare Kiri and Podman **within your own distribution and environment**.
- Detect changes after an engine, kernel, or distribution update by repeating the same procedure.
- Examine variability and occasional unusually slow runs, instead of relying on a single number.
- Evaluate whether a particular workload is relevant to your own development or automation.

A benchmark is **not** a universal performance ranking. Results depend on hardware, VM configuration, kernel, engine version, background activity, caching, and the precise operations being measured. This project measures **whole CLI invocations**, not isolated runtime internals. It does not assess security, functional completeness, memory usage, or every possible container workload.

## What this tool measures

| Test | Workload | How to interpret it |
| --- | --- | --- |
| **A — Container listing** | Repeated `ps` commands | End-to-end CLI listing latency; comparable between engines on the same system. |
| **B — Container execution** | Repeated Alpine `run --rm --network none --pull=never … /bin/true` | End-to-end start, execute, and remove latency; comparable on the same system. |
| **C1 — HTTP readiness** | Start a Python HTTP service and wait until it responds | **One descriptive observation**; not a statistically meaningful startup ranking. |
| **C2 — Container-name HTTP** | HTTP requests addressed by container name | Repeated request latency along the corresponding container-name path. |
| **Published-port baseline** | HTTP requests through a published host port | Repeated request latency along the host-to-container path. |
| **C3 — Hostname routing** | Kiri native hostname routing; Podman through a Python reference proxy | **Descriptive only:** the paths use different architectures and must not be ranked directly. |

For HTTP request workloads, the script performs warm-ups and uses fresh connections. The benchmark reports timing distributions and medians. Optional outlier filtering applies **only to Tests A and B**; it never alters Test C.

## Requirements

- A **Linux** machine or VM with Python **3.10 or newer**.
- Both **Kiri** and **Podman** installed and working on that Linux system, with sufficient privileges to run containers.
- Network access to pull the required images **during preparation**, unless those images are already present.
- Enough free disk space for the images and temporary containers.

Install Kiri according to the [official Linux instructions](https://docs.runkiri.com/kiri-runtime/linux/) and Podman according to the [official Podman installation instructions](https://podman.io/docs/installation). Package names and service setup vary by distribution; complete each engine's normal installation and access configuration first. In particular, the Kiri daemon/socket must be accessible to the account running the benchmark.

The benchmark has been exercised on Fedora, CachyOS, and Lubuntu, but it is not limited to those distributions. **Compare Kiri against Podman within each distribution; do not interpret numbers from different VMs or distributions as a controlled cross-distribution comparison.**

## Get the project

Clone the repository in the Linux environment where you will run the benchmark:

```bash
git clone https://github.com/akrivitsky7/kiri-podman-python-benchmark.git
cd kiri-podman-python-benchmark
```

Alternatively, download and extract the repository ZIP, then open a terminal in the directory containing `compare_kiri_podman_vms.py`.

The benchmark kit consists of these **seven files**:

```text
compare_kiri_podman_vms.py
README.md
LICENSE
.gitignore
test_outlier_filter.py
test_comparison.py
test_retention.py
```

Nothing from an earlier release is needed. **Do not create JSON files manually**: the benchmark generates them.

## Run the complete benchmark from scratch

Run the following steps **in order** on each Linux system. Commands are shown for a POSIX-style shell such as Bash; the Python invocations also work in fish.

### 1. Check Python, the benchmark, and its regression tests

```bash
python3 --version
python3 compare_kiri_podman_vms.py --version
python3 -m unittest -v \
  test_outlier_filter.py \
  test_comparison.py \
  test_retention.py
```

The three test modules should report **22 tests** and `OK`. These are offline checks of the filtering, retention, and comparison logic; they do not themselves measure Kiri or Podman. For all available CLI options, run `python3 compare_kiri_podman_vms.py --help`.

### 2. Verify that both engines are the intended engines

```bash
python3 compare_kiri_podman_vms.py --engine kiri --verify-only
python3 compare_kiri_podman_vms.py --engine podman --verify-only
```

Check the reported engine names, versions, and CLI paths. Kiri is accessed through its Docker-compatible socket; Podman is invoked in native local mode. The script isolates engine-routing environment variables such as `DOCKER_HOST` to avoid accidentally testing the wrong endpoint. A line such as `Ignored routing variables: DOCKER_HOST` is informational, not a failed check.

**Stop here if either verification fails.** Fix the relevant engine installation, service, permissions, or socket access before proceeding.

### 3. Audit for leftover benchmark resources

```bash
python3 compare_kiri_podman_vms.py --audit-only
```

Both engines should report `clean`. The audit checks for resources identified by the benchmark; it is not a general system-wide container audit. Investigate any reported leftovers before starting a new run.

### 4. Prepare images outside the timed measurements

```bash
python3 compare_kiri_podman_vms.py --engine kiri --prepare-only
python3 compare_kiri_podman_vms.py --engine podman --prepare-only
python3 compare_kiri_podman_vms.py --audit-only
```

Preparation makes these images available to **both** engines:

- `docker.io/library/alpine:3.22`
- `docker.io/library/python:3.13-alpine`

Preparing first keeps registry download times out of the benchmark. The follow-up audit should again report both engines `clean`.

### 5. Benchmark Kiri

```bash
python3 compare_kiri_podman_vms.py \
  --engine kiri \
  --runs 30 \
  --warmups 3 \
  --http-runs 100 \
  --no-pull \
  --ignore-outliers \
  --outlier-factor 3 \
  --max-outliers 5 \
  --min-retained-pct 75 \
  --output kiri_results.json

python3 compare_kiri_podman_vms.py --audit-only
```

Check for `BENCHMARK COMPLETED`, successful Test C requests, and clean audits. The script generates `kiri_results.json` **and** `kiri_results.raw.json`.

### 6. Benchmark Podman using identical settings

```bash
python3 compare_kiri_podman_vms.py \
  --engine podman \
  --runs 30 \
  --warmups 3 \
  --http-runs 100 \
  --no-pull \
  --ignore-outliers \
  --outlier-factor 3 \
  --max-outliers 5 \
  --min-retained-pct 75 \
  --output podman_results.json

python3 compare_kiri_podman_vms.py --audit-only
```

Check for `BENCHMARK COMPLETED` and clean audits. The script generates `podman_results.json` **and** `podman_results.raw.json`.

### 7. Generate the comparison

```bash
python3 compare_kiri_podman_vms.py \
  --compare kiri_results.json podman_results.json
```

The integrated comparator checks the filtered results against their **unchanged raw siblings**, validates the filtering policy and Test C data, and prints a report. It handles valid cases where filtering leaves different numbers of retained observations (for example, 30 versus 29). It compares like-for-like A/B operations within the same distribution and explains the interpretation limits for C1 and C3.

### 8. Optional: independently check all four JSON files

The comparator already parses and validates the JSON data. For an additional syntax-only check, run this Bash command:

```bash
for file in kiri_results{,.raw}.json podman_results{,.raw}.json; do
  python3 -m json.tool "$file" > /dev/null || exit 1
  echo "VALID: $file"
done
```

All four files should print `VALID`. This extra check is optional; it does not replace the stronger integrated comparison.

## Understanding the results

Four files are produced when the above filtering-enabled procedure is used:

| File | Contents |
| --- | --- |
| `kiri_results.raw.json` | Complete, original Kiri observations. |
| `kiri_results.json` | Kiri observations and A/B filtering metadata prepared for comparison. |
| `podman_results.raw.json` | Complete, original Podman observations. |
| `podman_results.json` | Podman observations and A/B filtering metadata prepared for comparison. |

**Keep each filtered JSON with its `.raw.json` sibling.** The comparator uses both; changing or deleting the raw file can invalidate the comparison.

The example run uses the following policy for **each A/B dataset**:

- `--ignore-outliers`: activate filtering.
- `--outlier-factor 3`: flag unusually high or low observations based on the raw median.
- `--max-outliers 5`: allow at most five exclusions per dataset.
- `--min-retained-pct 75`: require at least 75% of observations to remain.

Filtering is governed by safeguards, including a minimum of three retained observations. When a safeguard prevents exclusion, the script retains the observations and reports the outcome. **An excluded observation is not erased**: it remains in the raw file. The filtered median can differ from the original median.

For reliable comparisons, keep hardware/VM allocation, engine configuration, workload, run counts, and background activity as consistent as possible. Repeat an experiment if you want to assess stability over time. An occasional outlier is useful diagnostic evidence, not automatically a bug or reason to discard the run.

## Useful options and troubleshooting

- **Results already exist:** choose new output filenames for a fresh experiment. Use `--overwrite` only if you deliberately want to replace existing output.
- **Missing image with `--no-pull`:** repeat `--prepare-only` for the affected engine while registry access is available.
- **Wrong engine, permission error, or socket failure:** rerun `--verify-only` and check the installed engine and Kiri socket permissions.
- **Unexpected resource audit findings:** investigate them before running another benchmark; avoid blindly removing unrelated containers.
- **Only need A/B:** `--skip-http` disables Test C.
- **Need to override Kiri discovery:** see `--kiri-cli` and `--kiri-socket` in `--help`.
- **Want to re-filter existing results:** `--filter-json` is an advanced operation. It is *not* part of the normal from-scratch workflow.

Do not compare the C3 values as if Kiri's built-in hostname routing and Podman's Python proxy were the same implementation. Likewise, C1 is a single readiness observation and should not be treated as a repeated statistical benchmark.

## Repeating the benchmark on other Linux distributions

Install and configure **both engines on each distribution**, copy or clone the same project, then repeat Steps 1–8 locally. Use different result filenames or directories for each system, and retain the engine versions and kernel information recorded by the tool. Results from different distributions describe different environments; the intended head-to-head comparison is **Kiri vs. Podman within each environment**.

## License

Copyright (c) 2026 Anatoly S. Krivitsky, Ph.D. See [LICENSE](LICENSE).
