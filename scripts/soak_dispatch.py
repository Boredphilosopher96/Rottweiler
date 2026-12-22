"""Bound the runner queue wait of the exact-tag release soaks."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import time

ROOT = Path(__file__).resolve().parents[1]
PLATFORMS = json.loads((ROOT / "contracts/soak-platforms.json").read_text())
QUEUE_SECONDS = 15 * 60


class GitHub:
    def __init__(self, repository: str):
        if re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository) is None:
            raise ValueError("invalid repository")
        self.repository = repository
        self.deadline = time.monotonic() + 120

    def request(self, path: str, payload: dict | None = None) -> dict:
        remaining = self.deadline - time.monotonic()
        if remaining <= 0 and not path.endswith("/force-cancel"):
            raise TimeoutError("GitHub operation budget expired")
        command = ["gh", "api", f"repos/{self.repository}/{path}",
                   "-H", "X-GitHub-Api-Version: 2026-03-10"]
        if payload is not None:
            command += ["--method", "POST", "--input", "-"]
        result = subprocess.run(command, input=None if payload is None else json.dumps(payload).encode(),
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                timeout=30 if path.endswith("/force-cancel") else min(30, remaining), check=False)
        if result.returncode:
            raise RuntimeError("GitHub API request failed")
        return json.loads(result.stdout) if result.stdout.strip() else {}

    def pages(self, path: str, field: str) -> list[dict]:
        rows = []
        for page in range(1, 101):
            separator = "&" if "?" in path else "?"
            result = self.request(f"{path}{separator}per_page=100&page={page}")
            batch = result[field]
            rows.extend(batch)
            if len(batch) < 100:
                return rows
        raise ValueError("GitHub result exceeded pagination bound")


def write_report(path: Path, report: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(report, sort_keys=True) + "\n")
    temporary.replace(path)


def watch_worker(api: GitHub, child_id: int, output: Path, *, clock=time.monotonic,
                 workload_names: tuple[str, ...], sleep=time.sleep, queue_seconds=QUEUE_SECONDS) -> int:
    report = {"schema_version": 1, "worker_run_id": child_id,
              "status": "queued", "qualification": "not_exercised"}
    write_report(output, report)
    started = clock()
    api.deadline = started + queue_seconds
    observed_starts: set[str] = set()
    try:
        while clock() - started < queue_seconds:
            run = api.request(f"actions/runs/{child_id}")
            jobs = api.pages(f"actions/runs/{child_id}/jobs", "jobs")
            for name in workload_names:
                workload = [job for job in jobs if job["name"] == name]
                if len(workload) > 1:
                    raise ValueError("ambiguous worker workload")
                if workload and workload[0]["status"] == "in_progress":
                    observed_starts.add(name)
                elif workload and workload[0]["status"] == "completed" and name not in observed_starts:
                    report.update(status="workload_ended_before_observed_start", workload=name,
                                  workload_conclusion=workload[0].get("conclusion"),
                                  observed_starts=sorted(observed_starts))
                    raise ValueError("native workload ended before its start was observed")
            report["observed_starts"] = sorted(observed_starts)
            if observed_starts == set(workload_names):
                report.update(status="started", qualification="pending",
                              queue_seconds=round(clock() - started, 3))
                write_report(output, report)
                return 0
            if run["status"] == "completed":
                # Even a green workflow without an exercised workload is not qualification.
                report.update(status="worker_ended_before_observed_start", worker_conclusion=run["conclusion"])
                raise ValueError("workload did not start while queue was observed")
            report.update(queue_seconds=round(clock() - started, 3))
            write_report(output, report)
            sleep(min(10, max(0, queue_seconds - (clock() - started))))
        report["status"] = "infrastructure_unavailable"
        raise TimeoutError("runner queue deadline exceeded")
    except (Exception, KeyboardInterrupt) as error:
        report.update(error=type(error).__name__, elapsed_seconds=round(clock() - started, 3))
        if report["status"] == "queued":
            report["status"] = "infrastructure_unavailable"
        # The workflow uploads this result before cancelling itself. Cancelling
        # here would prevent even always-run artifact steps from executing.
        report["cancel_required"] = True
        write_report(output, report)
        return 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["watch-release"])
    parser.add_argument("--repository", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    api = GitHub(args.repository)

    def interrupted(_signal, _frame):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, interrupted)
    # The token belongs to this release workflow, so cancellation cannot be
    # redirected through a caller-supplied run id.
    names = tuple(f"Exact-tag eight-hour soak ({platform})" for platform in PLATFORMS)
    return watch_worker(api, int(os.environ["GITHUB_RUN_ID"]), args.output, workload_names=names)


if __name__ == "__main__":
    raise SystemExit(main())
