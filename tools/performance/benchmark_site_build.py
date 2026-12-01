# Copyright 2026 The Buildish Authors
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Time build and watch scenarios against a generated benchmark workspace.

Scenarios:

- ``cold-build``: ``build`` with no stage and no work directory.
- ``rebuild``: ``build`` again after removing only the stage, keeping the work
  directory, where a persisted cache would live. ``build`` refuses an existing
  stage.
- ``watch-ready``: ``watch`` from no stage until its first ``ready`` event.
- ``edit-development``: append a line to one development page and wait for
  the next watch cycle.
- ``edit-release``: the same for one page of the latest release.

Edited pages are restored afterwards. This is a local diagnostic, not a CI
assertion: absolute timings depend on the machine, so compare runs made on the
same machine.
"""

from __future__ import annotations

import argparse
import json
import resource
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict, dataclass
from pathlib import Path

_WATCH_TIMEOUT_SECONDS = 1800.0


@dataclass(frozen=True, slots=True)
class ScenarioResult:
    """Outcome of one timed scenario."""

    scenario: str
    wall_seconds: float
    cpu_seconds: float | None
    succeeded: bool


def _pipeline_command(command: str, workspace: Path, *extra: str) -> list[str]:
    return [
        sys.executable,
        "-m",
        "buildish_site_pipeline",
        command,
        "--profile",
        "local",
        "--workspace-root",
        str(workspace),
        "--catalog",
        str(workspace / "site" / "catalog.yaml"),
        *extra,
    ]


def _children_cpu_seconds() -> float:
    usage = resource.getrusage(resource.RUSAGE_CHILDREN)
    return usage.ru_utime + usage.ru_stime


def _clean_outputs(workspace: Path, *, keep_work_root: bool = False) -> None:
    names = (".stage",) if keep_work_root else (".stage", ".site-pipeline-work")
    for name in names:
        shutil.rmtree(workspace / "site" / name, ignore_errors=True)


def _timed_build(workspace: Path, scenario: str) -> ScenarioResult:
    cpu_before = _children_cpu_seconds()
    started = time.perf_counter()
    completed = subprocess.run(  # noqa: S603
        _pipeline_command("build", workspace),
        capture_output=True,
        text=True,
        check=False,
    )
    wall = time.perf_counter() - started
    if completed.returncode != 0:
        print(completed.stdout + completed.stderr)  # noqa: T201
    return ScenarioResult(
        scenario=scenario,
        wall_seconds=wall,
        cpu_seconds=_children_cpu_seconds() - cpu_before,
        succeeded=completed.returncode == 0,
    )


def _read_events(path: Path) -> list[dict[str, object]]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _wait_for_events(
    events_path: Path, process: subprocess.Popen[bytes], *, count: int, wanted: tuple[str, ...]
) -> dict[str, object] | None:
    """Wait until more than ``count`` events exist and the newest one is wanted."""

    deadline = time.monotonic() + _WATCH_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        events = _read_events(events_path)
        if len(events) > count and events[-1].get("event") in wanted:
            return events[-1]
        if process.poll() is not None:
            return None
        time.sleep(0.02)
    return None


def _edit_page(page: Path, label: str) -> str:
    original = page.read_text(encoding="utf-8")
    page.write_text(original + f"\nBenchmark edit {label}.\n", encoding="utf-8")
    return original


def _timed_watch(workspace: Path) -> list[ScenarioResult]:
    results: list[ScenarioResult] = []
    edit_targets = _edit_targets(workspace)
    originals: dict[Path, str] = {}
    with tempfile.TemporaryDirectory() as tempdir:
        events_path = Path(tempdir) / "events.jsonl"
        started = time.perf_counter()
        process = subprocess.Popen(  # noqa: S603
            _pipeline_command(
                "watch",
                workspace,
                "--unstable-events",
                "jsonl",
                "--unstable-events-output",
                str(events_path),
            ),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            ready = _wait_for_events(events_path, process, count=0, wanted=("ready",))
            results.append(
                ScenarioResult("watch-ready", time.perf_counter() - started, None, ready is not None)
            )
            if ready is None:
                return results
            for scenario, page in edit_targets:
                count = len(_read_events(events_path))
                started = time.perf_counter()
                originals.setdefault(page, _edit_page(page, scenario))
                event = _wait_for_events(
                    events_path, process, count=count, wanted=("cycle-succeeded", "cycle-failed")
                )
                results.append(
                    ScenarioResult(
                        scenario,
                        time.perf_counter() - started,
                        None,
                        event is not None and event.get("event") == "cycle-succeeded",
                    )
                )
                if event is None:
                    break
        finally:
            for page, text in originals.items():
                page.write_text(text, encoding="utf-8")
            process.terminate()
            try:
                process.wait(timeout=30)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
    return results


def _edit_targets(workspace: Path) -> list[tuple[str, Path]]:
    component = sorted((workspace / "components").iterdir())[0]
    targets = [("edit-development", component / "docs" / "section-00" / "page-0000.md")]
    releases = sorted(
        (path for path in (component / "docs" / "releases").iterdir() if path.is_dir()),
        key=lambda path: tuple(int(part) for part in path.name.split(".")),
    )
    if releases:
        targets.append(("edit-release", releases[-1] / "section-00" / "page-0000.md"))
    return targets


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--workspace", type=Path, required=True, help="Workspace from generate_benchmark_corpus.py.")
    parser.add_argument("--skip-watch", action="store_true", help="Only time the build scenarios.")
    parser.add_argument("--json", action="store_true", help="Print one JSON object per scenario.")
    return parser


def main(argv: list[str] | None = None) -> int:
    """Run all scenarios and print their timings."""

    args = _build_parser().parse_args(argv)
    workspace = args.workspace.resolve()
    _clean_outputs(workspace)
    results = [_timed_build(workspace, "cold-build")]
    _clean_outputs(workspace, keep_work_root=True)
    results.append(_timed_build(workspace, "rebuild"))
    if not args.skip_watch:
        _clean_outputs(workspace)
        results += _timed_watch(workspace)

    for result in results:
        if args.json:
            print(json.dumps(asdict(result), sort_keys=True))  # noqa: T201
        else:
            cpu = "" if result.cpu_seconds is None else f"  cpu={result.cpu_seconds:8.2f}s"
            status = "ok" if result.succeeded else "FAILED"
            print(f"{result.scenario:>16}  wall={result.wall_seconds:8.2f}s{cpu}  {status}")  # noqa: T201
    return 0 if all(result.succeeded for result in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
