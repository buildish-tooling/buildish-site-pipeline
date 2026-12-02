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

"""Implementation of the `watch` CLI command."""

from __future__ import annotations

import gc
import json
import os
import stat
import signal
import shutil
import tempfile
import threading
import time
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, replace
import logging
from pathlib import Path
from types import FrameType
from typing import TextIO

from buildish_site_pipeline.build_cache import open_build_cache
from buildish_site_pipeline.evaluation import (
    EvaluationMode,
    EvaluationRequest,
    EvaluationResult,
    run_evaluation,
)
from buildish_site_pipeline.evaluation.types import EvaluationMemo
from buildish_site_pipeline.models import (
    DocumentFormat,
    PipelineDiagnosticEntry,
    load_stage_manifest,
)
from buildish_site_pipeline.models.enums import (
    DiagnosticSeverity,
    PlanningTarget,
    StageCommand,
)
from buildish_site_pipeline.models.emitted.planning_stage_contract import (
    StageManifestV1,
    StageRunReportV1,
)
from buildish_site_pipeline.planning.errors import PlanningInputFailure
from buildish_site_pipeline.planning import evaluate_planning
from buildish_site_pipeline.staging.coordinator import run_build
from buildish_site_pipeline.staging.incremental_metadata import (
    COORDINATOR_OWNER_ID,
    RetainedStageIncrementalState,
    load_retained_stage_incremental_state,
)
from buildish_site_pipeline.staging.ownership import OwnedUnit, build_owned_units
from buildish_site_pipeline.staging.publication import (
    finalize_stage_publication,
    validate_materialized_stage_tree,
    validate_visible_stage_target_path,
)
from buildish_site_pipeline.staging.types import (
    BuildRequest,
    EffectiveBuildPlan,
    BuildMemo,
    BuildRunOutcome,
    StageDestination,
)
from buildish_site_pipeline.staging.worker_protocol import (
    UnitContributionManifestWire,
)

from ..cli.contract import (
    ApplicationExitCode,
    CommandResult,
    WatchCycleFailedEvent,
    WatchCycleSucceededEvent,
    WatchEvent,
    WatchEventFormat,
    WatchEventRequest,
    WatchInvocation,
    WatchReadyEvent,
)
from ..cli.errors import (
    InvocationError,
    RetainedStageError,
    SitePipelineCliError,
    StageIntegrityError,
)
from ..cli.logging_support import log_lifecycle, log_trace
from ..cli.reporting import (
    emit_report,
    render_text_report,
    render_text_report_summary,
    revalidate_report_request,
    revalidate_watch_event_request,
)
from buildish_site_pipeline.models.enums import ExecutionProfile
from .shared import load_workspace_inputs, load_catalog_input
from buildish_site_pipeline.source_roots import (
    resolve_catalog_source_bindings,
    resolve_repo_path,
    resolve_component_source_roots,
)
from .stage_report import build_stage_run_report
from .watch_events import (
    _WatchEventStream,
    _build_plan_input_roots,
    _build_plan_watch_roots,
    _coalesce_dirty_paths,
    _derive_watch_roots,
    _open_watch_event_stream,
    directory_listings,
)

_WATCH_FAILURE_DIAGNOSTIC_CODE = "watchCycleFailure"
_WATCH_SHUTDOWN_SIGNALS = (signal.SIGINT, signal.SIGTERM)
_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class TrustedStageState:
    """A previously published stage tree that passed manifest validation."""

    stage_root: Path
    manifest_path: Path
    manifest: StageManifestV1
    incremental_state: RetainedStageIncrementalState | None
    # The memo of the build that published this stage, when this process ran it.
    build_memo: BuildMemo | None = None
    # Shared by the evaluations of this process; see ``EvaluationMemo``.
    evaluation_memo: EvaluationMemo | None = None


@dataclass(frozen=True, slots=True)
class IncrementalBuildSelection:
    """Minimal rebuild decision derived from the trusted stage and dirty paths."""

    included_unit_ids: frozenset[str] | None = None
    seed_stage_root: Path | None = None
    seed_stage_removals: tuple[str, ...] = ()
    retained_unit_manifests: tuple[UnitContributionManifestWire, ...] = ()


@dataclass(frozen=True, slots=True)
class WatchCycleOutcome:
    """One completed watch cycle plus the next roots to watch."""

    report: StageRunReportV1
    trusted_stage: TrustedStageState | None
    watch_roots: tuple[Path, ...]
    # The files and trees the cycle read; empty when it did not build.
    input_roots: tuple[Path, ...] = ()


@dataclass(frozen=True, slots=True)
class FollowUpCycleOutcome:
    """Explicit state returned after one successful follow-up watch cycle."""

    cycle_number: int
    report: StageRunReportV1
    trusted_stage: TrustedStageState | None
    watch_roots: tuple[Path, ...]


@dataclass(slots=True)
class _WatchShutdownController:
    """Shared stop controller for graceful watch shutdown after steady state."""

    stop_event: threading.Event
    shutdown_requested: bool = False

    def request_shutdown(self) -> None:
        self.shutdown_requested = True
        self.stop_event.set()


@dataclass(frozen=True, slots=True)
class _WatchIo:
    """Process-local watch output routing for machine and human consumers."""

    event_request: WatchEventRequest | None
    event_sink: TextIO | None

    def emit_cycle_event(self, report: StageRunReportV1) -> None:
        """Write one unstable machine-readable cycle event when enabled."""

        if self.event_request is None:
            return
        self._write_event(
            WatchCycleSucceededEvent.from_report(report)
            if report.summary.succeeded
            else WatchCycleFailedEvent.from_report(report),
        )

    def emit_ready(self, report: StageRunReportV1) -> None:
        """Write the one-time readiness event once a consumer-safe stage exists."""

        if self.event_request is None:
            return
        self._write_event(WatchReadyEvent.from_report(report))

    def emit_cycle_log(
        self,
        *,
        report: StageRunReportV1,
        dirty_paths: tuple[Path, ...],
        watch_roots: tuple[Path, ...],
    ) -> None:
        """Write optional human-facing watch progress logs."""

        log_lifecycle(
            _LOGGER,
            "watch cycle %s: %s",
            report.cycle,
            render_text_report_summary(report),
        )
        if _LOGGER.isEnabledFor(logging.INFO):
            if dirty_paths:
                _LOGGER.info("watch dirty path count: %s", len(dirty_paths))
            else:
                _LOGGER.info("watch dirty path count: <initial scan>")
            _LOGGER.info("watch root count: %s", len(watch_roots))
        if not _LOGGER.isEnabledFor(logging.DEBUG):
            return
        if dirty_paths:
            _LOGGER.debug(
                "watch debug dirty paths: %s",
                ", ".join(str(path) for path in dirty_paths),
            )
        else:
            _LOGGER.debug("watch debug dirty paths: <initial scan>")
        _LOGGER.debug(
            "watch debug roots: %s",
            ", ".join(str(path) for path in watch_roots),
        )

    def _write_event(self, payload: WatchEvent) -> None:
        if self.event_request is None or self.event_sink is None:
            raise AssertionError(
                "Watch event sink must exist when unstable events are enabled"
            )
        if self.event_request.event_format is not WatchEventFormat.JSONL:
            raise AssertionError(
                f"Unsupported watch event format: {self.event_request.event_format!r}"
            )
        self.event_sink.write(
            json.dumps(payload.to_json_payload(), separators=(",", ":")) + "\n"
        )
        self.event_sink.flush()


def run_watch(invocation: WatchInvocation, *, stdout: TextIO) -> CommandResult:
    """Run the initial watch cycle and continue rebuilding on watched changes."""

    watch_event_request = revalidate_watch_event_request(
        cwd=invocation.layout.cwd,
        request=invocation.unstable_event_request,
        forbidden_roots=(invocation.layout.stage_root, invocation.layout.work_root),
    )
    if (
        watch_event_request is not None
        and watch_event_request.output_path is not None
        and invocation.report_request.output_path is not None
        and watch_event_request.output_path == invocation.report_request.output_path
    ):
        raise InvocationError(
            "--unstable-events-output must differ from --report-output"
        )
    invocation = WatchInvocation(
        layout=invocation.layout,
        fail_on_severity=invocation.fail_on_severity,
        report_request=invocation.report_request,
        unstable_event_request=watch_event_request,
        profile=invocation.profile,
    )

    with _frozen_heap_between_cycles(), _trees_removed_after_cycles(), _open_watch_event_output(
        request=watch_event_request, stdout=stdout
    ) as event_sink:
        watch_io = _WatchIo(
            event_request=watch_event_request,
            event_sink=event_sink,
        )
        if _LOGGER.isEnabledFor(logging.INFO):
            _LOGGER.info(
                "watch report sink: %s",
                invocation.report_request.output_path
                if invocation.report_request.output_path is not None
                else "stdout",
            )
            _LOGGER.info(
                "watch event sink: %s",
                "disabled"
                if watch_event_request is None
                else watch_event_request.output_path
                if watch_event_request.output_path is not None
                else "stdout",
            )
        trusted_stage = _load_trusted_stage(invocation.layout.stage_root)
        cycle_number = 1
        # Directories holding pipeline output change with every cycle; list
        # them before cycle 1 starts so the reconcile can compare entries.
        output_parent_listings = directory_listings(
            path.parent
            for path in (
                invocation.layout.stage_root,
                invocation.layout.work_root,
                invocation.report_request.output_path,
                watch_event_request.output_path if watch_event_request is not None else None,
            )
            if path is not None
        )
        first_cycle_started_ns = time.time_ns()
        initial_watch_roots = _derive_watch_roots(
            site_root=invocation.layout.site_root,
            catalog_path=invocation.layout.catalog_path,
            provider_snapshot_path=None,
            planning_roots=(),
        )
        outcome = _run_watch_cycle(
            invocation=invocation,
            cycle_number=cycle_number,
            trusted_stage=trusted_stage,
            prior_watch_roots=initial_watch_roots,
            dirty_paths=(),
        )
        if not outcome.report.summary.stage_usable:
            _emit_watch_cycle(
                invocation=invocation,
                outcome=outcome,
                dirty_paths=(),
                stdout=stdout,
                watch_io=watch_io,
            )
            raise StageIntegrityError(
                "Initial watch cycle failed before any trustworthy stage existed"
            )

        with (
            _graceful_watch_shutdown() as shutdown_controller,
            _open_watch_event_stream(
                watch_roots=outcome.watch_roots,
                stage_root=invocation.layout.stage_root,
                work_root=invocation.layout.work_root,
                report_output=invocation.report_request.output_path,
                event_output=watch_event_request.output_path
                if watch_event_request is not None
                else None,
                stop_event=shutdown_controller.stop_event,
            ) as event_stream,
        ):
            if not event_stream.prime():
                _emit_watch_cycle(
                    invocation=invocation,
                    outcome=outcome,
                    dirty_paths=(),
                    stdout=stdout,
                    watch_io=watch_io,
                )
                return _watch_success_result(outcome.report)

            # The first result is provisional because watchfiles registration
            # happens only when its generator is advanced. After the explicit
            # prime handshake, reconcile what changed since cycle 1 started so
            # startup edits cannot be lost.
            outcome = _reconcile_initial_watch_cycle(
                invocation=invocation,
                outcome=outcome,
                event_stream=event_stream,
                first_cycle_started_ns=first_cycle_started_ns,
                output_parent_listings=output_parent_listings,
            )
            _emit_watch_cycle(
                invocation=invocation,
                outcome=outcome,
                dirty_paths=(),
                stdout=stdout,
                watch_io=watch_io,
            )
            if shutdown_controller.stop_event.is_set():
                return _watch_success_result(outcome.report)
            watch_io.emit_ready(outcome.report)
            _after_reported_cycle()
            trusted_stage = outcome.trusted_stage
            last_report = outcome.report
            current_watch_roots = outcome.watch_roots

            # Changed paths of cycles that did not publish, which the next
            # cycle builds as well.
            unpublished_dirty_paths: tuple[Path, ...] = ()
            while True:
                pending_dirty_paths = event_stream.collect_dirty_paths(
                    wait_for_first=True
                )
                if pending_dirty_paths is None:
                    return _watch_success_result(last_report)

                while True:
                    dirty_paths = (
                        _coalesce_dirty_paths((*unpublished_dirty_paths, *pending_dirty_paths))
                        if unpublished_dirty_paths
                        else pending_dirty_paths
                    )
                    follow_up = _run_follow_up_cycle(
                        invocation=invocation,
                        cycle_number=cycle_number,
                        trusted_stage=trusted_stage,
                        last_watch_roots=current_watch_roots,
                        dirty_paths=dirty_paths,
                        stdout=stdout,
                        watch_io=watch_io,
                    )
                    unpublished_dirty_paths = (
                        () if follow_up.report.summary.wrote_stage else dirty_paths
                    )
                    cycle_number = follow_up.cycle_number
                    trusted_stage = follow_up.trusted_stage
                    current_watch_roots = follow_up.watch_roots
                    last_report = follow_up.report

                    reconciled_follow_up = _reconcile_changed_watch_roots(
                        invocation=invocation,
                        follow_up=follow_up,
                        event_stream=event_stream,
                        stdout=stdout,
                        watch_io=watch_io,
                    )
                    if reconciled_follow_up is None:
                        return _watch_success_result(last_report)
                    follow_up = reconciled_follow_up
                    cycle_number = follow_up.cycle_number
                    trusted_stage = follow_up.trusted_stage
                    current_watch_roots = follow_up.watch_roots
                    last_report = follow_up.report
                    if shutdown_controller.shutdown_requested:
                        return _watch_success_result(last_report)

                    pending_dirty_paths = event_stream.collect_dirty_paths(
                        wait_for_first=False
                    )
                    if pending_dirty_paths is None:
                        return _watch_success_result(last_report)
                    if not pending_dirty_paths:
                        break


# Directory trees whose removal waits until the current cycle is reported;
# ``None`` outside ``run_watch``, where trees are removed right away.
_trees_to_remove: list[Path] | None = None


@contextmanager
def _trees_removed_after_cycles() -> Iterator[None]:
    """Defer tree removal to after each reported cycle, and remove the rest on return."""

    global _trees_to_remove
    _trees_to_remove = []
    try:
        yield
    finally:
        _remove_deferred_trees()
        _trees_to_remove = None


def _remove_tree_after_cycle(path: Path) -> None:
    """Remove a cycle's private tree once the cycle is reported.

    A replaced stage and a cycle's work directories hold as many entries
    as the stage itself, and removing them right away delayed the report.
    """

    if _trees_to_remove is None:
        shutil.rmtree(path, ignore_errors=True)
    else:
        _trees_to_remove.append(path)


def _remove_deferred_trees() -> None:
    while _trees_to_remove:
        shutil.rmtree(_trees_to_remove.pop(), ignore_errors=True)


def _after_reported_cycle() -> None:
    """Do the deferred work of a cycle whose result is already reported."""

    _remove_deferred_trees()
    _settle_heap()


@contextmanager
def _frozen_heap_between_cycles() -> Iterator[None]:
    """Leave no objects frozen by ``_settle_heap`` once watch returns."""

    try:
        yield
    finally:
        gc.unfreeze()


def _settle_heap() -> None:
    """Collect garbage after a published cycle, then freeze what survives.

    Watch keeps hundreds of megabytes of objects across cycles. Each cycle
    allocates enough to trigger full collections, which scanned all of
    them in the middle of the next rebuild. Collecting once after a cycle
    is published and freezing the survivors keeps later collections to
    the objects of the cycle that allocates them. Everything is unfrozen
    first, so garbage that was frozen earlier is still collected.
    """

    gc.unfreeze()
    gc.collect()
    gc.freeze()


def _emit_watch_cycle(
    *,
    invocation: WatchInvocation,
    outcome: WatchCycleOutcome,
    dirty_paths: tuple[Path, ...],
    stdout: TextIO,
    watch_io: _WatchIo,
) -> None:
    """Emit all human- and machine-facing output for one visible cycle."""

    _emit_cycle_report(invocation=invocation, report=outcome.report, stdout=stdout)
    watch_io.emit_cycle_event(outcome.report)
    watch_io.emit_cycle_log(
        report=outcome.report,
        dirty_paths=dirty_paths,
        watch_roots=outcome.watch_roots,
    )


def _reconcile_initial_watch_cycle(
    *,
    invocation: WatchInvocation,
    outcome: WatchCycleOutcome,
    event_stream: _WatchEventStream,
    first_cycle_started_ns: int,
    output_parent_listings: Mapping[str, frozenset[str]],
) -> WatchCycleOutcome:
    """Re-run cycle 1 for inputs changed before watcher registration and stabilize its roots.

    Cycle 1 stands when no watched path changed since it started. Otherwise
    the re-run rebuilds only what the changed paths affect.
    """

    dirty_paths = event_stream.changed_since(
        first_cycle_started_ns,
        listings_before=output_parent_listings,
        roots=outcome.input_roots,
    )
    if not dirty_paths:
        return outcome
    while True:
        outcome = _run_watch_cycle(
            invocation=invocation,
            cycle_number=1,
            trusted_stage=outcome.trusted_stage,
            prior_watch_roots=outcome.watch_roots,
            dirty_paths=dirty_paths,
        )
        if not outcome.report.summary.stage_usable:
            raise StageIntegrityError(
                "Initial watch reconciliation left no trustworthy stage to serve"
            )
        if outcome.watch_roots == event_stream.watch_roots:
            return outcome
        if not event_stream.replace_watch_roots(outcome.watch_roots):
            return outcome
        # Changes under the new roots before their registration are unknown.
        dirty_paths = ()


def _reconcile_changed_watch_roots(
    *,
    invocation: WatchInvocation,
    follow_up: FollowUpCycleOutcome,
    event_stream: _WatchEventStream,
    stdout: TextIO,
    watch_io: _WatchIo,
) -> FollowUpCycleOutcome | None:
    """Adopt changed roots and run a full cycle after each watcher handoff."""

    while follow_up.watch_roots != event_stream.watch_roots:
        if not event_stream.replace_watch_roots(follow_up.watch_roots):
            return None
        follow_up = _run_follow_up_cycle(
            invocation=invocation,
            cycle_number=follow_up.cycle_number,
            trusted_stage=follow_up.trusted_stage,
            last_watch_roots=follow_up.watch_roots,
            dirty_paths=(),
            stdout=stdout,
            watch_io=watch_io,
        )
    return follow_up


def _run_follow_up_cycle(
    *,
    invocation: WatchInvocation,
    cycle_number: int,
    trusted_stage: TrustedStageState | None,
    last_watch_roots: tuple[Path, ...],
    dirty_paths: tuple[Path, ...],
    stdout: TextIO,
    watch_io: _WatchIo,
) -> FollowUpCycleOutcome:
    """Run one later watch cycle and enforce stage-integrity rules."""

    next_cycle_number = cycle_number + 1
    log_trace(_LOGGER, "watch follow-up cycle %s starting", next_cycle_number)
    outcome = _run_watch_cycle(
        invocation=invocation,
        cycle_number=next_cycle_number,
        trusted_stage=trusted_stage,
        prior_watch_roots=last_watch_roots,
        dirty_paths=dirty_paths,
        changes_reported=bool(dirty_paths),
    )
    _emit_cycle_report(invocation=invocation, report=outcome.report, stdout=stdout)
    watch_io.emit_cycle_event(outcome.report)
    watch_io.emit_cycle_log(
        report=outcome.report, dirty_paths=dirty_paths, watch_roots=outcome.watch_roots
    )
    _after_reported_cycle()

    if not outcome.report.summary.stage_usable:
        raise StageIntegrityError(
            f"Watch cycle {next_cycle_number} left no trustworthy stage to serve"
        )
    return FollowUpCycleOutcome(
        cycle_number=next_cycle_number,
        report=outcome.report,
        trusted_stage=outcome.trusted_stage,
        watch_roots=outcome.watch_roots,
    )


def _watch_success_result(report: StageRunReportV1) -> CommandResult:
    """Build the final success result for an orderly watch shutdown."""

    return CommandResult(
        exit_code=ApplicationExitCode.SUCCESS,
        report=report,
        text_output=render_text_report(report),
    )


def _run_watch_cycle(
    *,
    invocation: WatchInvocation,
    cycle_number: int,
    trusted_stage: TrustedStageState | None,
    prior_watch_roots: tuple[Path, ...],
    dirty_paths: tuple[Path, ...],
    changes_reported: bool = False,
) -> WatchCycleOutcome:
    """Run one watch cycle.

    ``changes_reported`` says that ``dirty_paths`` are every change a file
    watcher reported below ``prior_watch_roots`` since the previous cycle.
    """

    evaluation_memo = (
        trusted_stage.evaluation_memo
        if trusted_stage is not None and trusted_stage.evaluation_memo is not None
        else EvaluationMemo()
    )
    # Recorded before anything can fail, so a later cycle's scan still sees them.
    if changes_reported:
        evaluation_memo.observe_changes(prior_watch_roots, dirty_paths)
    else:
        evaluation_memo.observe_unknown_changes(prior_watch_roots)
    try:
        loaded_inputs = load_workspace_inputs(
            invocation.layout.workspace_root, invocation.layout.catalog_path, profile=invocation.profile
        )
        planning = evaluate_planning(
            target=PlanningTarget.WATCH,
            catalog=loaded_inputs.catalog,
            provider_snapshot=loaded_inputs.provider_snapshot,
            profile=invocation.profile,
            snapshot_inputs=loaded_inputs.snapshot_inputs,
            workspace_root=invocation.layout.workspace_root,
            component_documents=loaded_inputs.component_documents,
            stage_root=invocation.layout.stage_root,
            work_root=invocation.layout.work_root,
            report_output=invocation.report_request.output_path,
        )
        build_cache = (
            evaluation_memo.build_cache.next_run()
            if evaluation_memo.build_cache is not None
            else open_build_cache(
                work_root=invocation.layout.work_root,
                profile=invocation.profile,
                use_cache=invocation.use_cache,
            )
        )
        evaluation_memo.build_cache = build_cache
        evaluation = run_evaluation(
            request=EvaluationRequest(
                mode=EvaluationMode.WATCH,
                fail_on_severity=invocation.fail_on_severity,
            ),
            planning=planning,
            build_cache=build_cache,
            memo=evaluation_memo,
        )
        build_cache.save()
    except (InvocationError, SitePipelineCliError, PlanningInputFailure) as exc:
        return _failed_cycle_outcome(
            profile=invocation.profile,
            cycle_number=cycle_number,
            trusted_stage=trusted_stage,
            prior_watch_roots=_failed_input_watch_roots(invocation, prior_watch_roots),
            diagnostics=(_build_cycle_failure_diagnostic(str(exc)),),
            workspace_root=invocation.layout.workspace_root,
            private_roots=(invocation.layout.work_root, invocation.layout.stage_root),
        )

    planning_roots = (
        planning.watch_plan.roots
        if planning.watch_plan is not None
        else prior_watch_roots
    )
    build_input_roots = (
        _build_plan_watch_roots(evaluation.build_plan)
        if evaluation.build_plan is not None
        else ()
    )
    watch_roots = _derive_watch_roots(
        site_root=invocation.layout.site_root,
        catalog_path=loaded_inputs.catalog_path,
        provider_snapshot_path=loaded_inputs.provider_snapshot_path,
        planning_roots=planning_roots + build_input_roots + _snapshot_watch_roots(loaded_inputs.provider_snapshot_paths, invocation.layout.workspace_root),
    )
    if not changes_reported:
        # The watcher is (re)registered for these roots after this cycle, and
        # watch reconciles changes made before that registration.
        evaluation_memo.expect_reports_below(watch_roots)
    if not evaluation.stage_gate.allowed or evaluation.build_plan is None:
        return WatchCycleOutcome(
            report=build_stage_run_report(
                command=StageCommand.WATCH,
                evaluation=evaluation,
                diagnostics=tuple(evaluation.diagnostics),
                succeeded=False,
                wrote_stage=False,
                stage_usable=trusted_stage is not None,
                stage_root_path=trusted_stage.stage_root
                if trusted_stage is not None
                else None,
                manifest_path=trusted_stage.manifest_path
                if trusted_stage is not None
                else None,
                cycle=cycle_number,
                workspace_root=invocation.layout.workspace_root,
                private_roots=(
                    invocation.layout.work_root,
                    invocation.layout.stage_root,
                ),
            ),
            trusted_stage=trusted_stage,
            watch_roots=watch_roots,
        )

    # A cycle's private tree has a name of its own: cycle numbers restart
    # with each watch process, and a process that was killed leaves its
    # cycle tree behind.
    watch_work_root = invocation.layout.work_root / "watch"
    watch_work_root.mkdir(parents=True, exist_ok=True)
    cycle_root = Path(tempfile.mkdtemp(prefix=f"cycle-{cycle_number:06d}-", dir=watch_work_root))
    candidate_stage_root = cycle_root / "stage"
    build_selection = _select_incremental_build(
        trusted_stage=trusted_stage,
        build_plan=evaluation.build_plan,
        dirty_paths=dirty_paths,
        workspace_root=invocation.layout.workspace_root,
        site_root=invocation.layout.site_root,
        catalog_path=loaded_inputs.catalog_path,
        provider_snapshot_path=loaded_inputs.provider_snapshot_path,
    )
    build_outcome = None
    try:
        build_outcome = run_build(
            BuildRequest(
                command=StageCommand.WATCH,
                build_plan=evaluation.build_plan,
                diagnostics=tuple(evaluation.diagnostics),
                provider_snapshot=loaded_inputs.provider_snapshot,
                destination=StageDestination(stage_root=candidate_stage_root),
                included_unit_ids=build_selection.included_unit_ids,
                seed_stage_root=build_selection.seed_stage_root,
                seed_stage_removals=build_selection.seed_stage_removals,
                retained_unit_manifests=build_selection.retained_unit_manifests,
                build_cache=build_cache,
                claims=evaluation.artifacts.destination_claims,
                reuse_staged_pages=changes_reported and _reported_changes_are_files(dirty_paths),
                previous_memo=(
                    trusted_stage.build_memo
                    if trusted_stage is not None and build_selection.seed_stage_root is not None
                    else None
                ),
            ),
        )
        # Incremental cycles stage only some units; keep the other units' entries.
        build_cache.save(complete=build_selection.included_unit_ids is None)
    except StageIntegrityError as exc:
        _remove_tree_after_cycle(cycle_root)
        return _failed_cycle_outcome(
            profile=invocation.profile,
            cycle_number=cycle_number,
            trusted_stage=trusted_stage,
            prior_watch_roots=watch_roots,
            evaluation=evaluation,
            diagnostics=tuple(evaluation.diagnostics)
            + (_build_cycle_failure_diagnostic(str(exc)),),
            workspace_root=invocation.layout.workspace_root,
            private_roots=(invocation.layout.work_root, invocation.layout.stage_root),
        )

    try:
        publication = finalize_stage_publication(
            candidate_stage_root=build_outcome.layout.next_stage_root,
            stage_root=invocation.layout.stage_root,
            allow_replace_existing=invocation.layout.stage_root.exists(),
            remove_replaced_stage=_remove_tree_after_cycle,
        )
    except (RetainedStageError, StageIntegrityError) as exc:
        return _failed_cycle_outcome(
            profile=invocation.profile,
            cycle_number=cycle_number,
            trusted_stage=trusted_stage,
            prior_watch_roots=watch_roots,
            evaluation=evaluation,
            diagnostics=tuple(evaluation.diagnostics)
            + (_build_cycle_failure_diagnostic(str(exc)),),
            workspace_root=invocation.layout.workspace_root,
            private_roots=(invocation.layout.work_root, invocation.layout.stage_root),
        )
    finally:
        # The build's work root is inside the cycle root.
        _remove_tree_after_cycle(cycle_root)

    next_trusted_stage = _published_trusted_stage(publication.stage_root, build_outcome)
    if next_trusted_stage is not None:
        next_trusted_stage = replace(next_trusted_stage, evaluation_memo=evaluation_memo)
    if next_trusted_stage is None:
        return _failed_cycle_outcome(
            profile=invocation.profile,
            cycle_number=cycle_number,
            trusted_stage=trusted_stage,
            prior_watch_roots=watch_roots,
            evaluation=evaluation,
            diagnostics=tuple(evaluation.diagnostics)
            + (
                _build_cycle_failure_diagnostic(
                    "Published watch stage did not remain incrementally trusted"
                ),
            ),
            workspace_root=invocation.layout.workspace_root,
            private_roots=(invocation.layout.work_root, invocation.layout.stage_root),
        )
    return WatchCycleOutcome(
        report=build_stage_run_report(
            command=StageCommand.WATCH,
            evaluation=evaluation,
            succeeded=True,
            wrote_stage=True,
            stage_usable=True,
            stage_root_path=next_trusted_stage.stage_root,
            manifest_path=next_trusted_stage.manifest_path,
            cycle=cycle_number,
            workspace_root=invocation.layout.workspace_root,
            private_roots=(invocation.layout.work_root, invocation.layout.stage_root),
        ),
        trusted_stage=next_trusted_stage,
        watch_roots=watch_roots,
        input_roots=_coalesce_dirty_paths(
            (
                loaded_inputs.catalog_path,
                *(
                    (loaded_inputs.provider_snapshot_path,)
                    if loaded_inputs.provider_snapshot_path is not None
                    else ()
                ),
                *_snapshot_watch_roots(loaded_inputs.provider_snapshot_paths, invocation.layout.workspace_root),
                *_build_plan_input_roots(evaluation.build_plan),
            )
        ),
    )


def _select_incremental_build(
    *,
    trusted_stage: TrustedStageState | None,
    build_plan: EffectiveBuildPlan,
    dirty_paths: tuple[Path, ...],
    workspace_root: Path,
    site_root: Path,
    catalog_path: Path,
    provider_snapshot_path: Path | None,
) -> IncrementalBuildSelection:
    units = build_owned_units(build_plan)
    current_unit_ids = frozenset(unit.unit_id for unit in units)
    if (
        trusted_stage is None
        or trusted_stage.incremental_state is None
        or not current_unit_ids
    ):
        return IncrementalBuildSelection()

    dirty_unit_ids = _dirty_unit_ids_for_paths(
        build_plan=build_plan,
        units=units,
        dirty_paths=dirty_paths,
        workspace_root=workspace_root,
        site_root=site_root,
        catalog_path=catalog_path,
        provider_snapshot_path=provider_snapshot_path,
    )
    retained_manifests = tuple(
        manifest
        for manifest in trusted_stage.incremental_state.unit_contributions.units
        if manifest.unit_id in current_unit_ids
        and manifest.unit_id not in dirty_unit_ids
    )
    seed_stage_removals = {
        str(claim.stage_relative_path)
        for claim in trusted_stage.incremental_state.output_ownership.claims
        if claim.owner_id == COORDINATOR_OWNER_ID
        or claim.unit_id not in current_unit_ids
        or claim.unit_id in dirty_unit_ids
    }
    seed_stage_removals.update(_unclaimed_seed_paths(trusted_stage))
    return IncrementalBuildSelection(
        included_unit_ids=dirty_unit_ids,
        seed_stage_root=trusted_stage.stage_root,
        seed_stage_removals=tuple(sorted(seed_stage_removals)),
        retained_unit_manifests=retained_manifests,
    )


def _dirty_unit_ids_for_paths(
    *,
    build_plan: EffectiveBuildPlan,
    units: tuple[OwnedUnit, ...],
    dirty_paths: tuple[Path, ...],
    workspace_root: Path,
    site_root: Path,
    catalog_path: Path,
    provider_snapshot_path: Path | None,
) -> frozenset[str]:
    current_unit_ids = frozenset(unit.unit_id for unit in units)
    if not dirty_paths:
        return current_unit_ids

    normalized_workspace_root = workspace_root.resolve(strict=False)
    normalized_site_root = site_root.resolve(strict=False)
    normalized_catalog_path = catalog_path.resolve(strict=False)
    normalized_provider_snapshot_path = (
        provider_snapshot_path.resolve(strict=False)
        if provider_snapshot_path is not None
        else None
    )
    dirty_unit_ids: set[str] = set()
    for dirty_path in dirty_paths:
        normalized_dirty_path = dirty_path.resolve(strict=False)
        if any(normalized_dirty_path == dependency or dependency.is_relative_to(normalized_dirty_path)
            for dependency in build_plan.snapshot_paths):
            return current_unit_ids
        if _is_immutable_context_change(build_plan, normalized_dirty_path):
            continue
        if normalized_dirty_path in (
            normalized_catalog_path,
            normalized_provider_snapshot_path,
        ):
            return current_unit_ids
        if (
            _matches_stage_input(normalized_dirty_path, build_plan.site.site_pages_root)
            and "site-pages" in current_unit_ids
        ):
            dirty_unit_ids.add("site-pages")
            continue
        if (
            _matches_stage_input(
                normalized_dirty_path, build_plan.site.site_assets_root
            )
            and "site-assets" in current_unit_ids
        ):
            dirty_unit_ids.add("site-assets")
            continue
        if any(
            _matches_stage_input(normalized_dirty_path, asset.source_path)
            for asset in build_plan.site.vendor_assets
        ):
            if "vendor-assets" in current_unit_ids:
                dirty_unit_ids.add("vendor-assets")
            continue
        component_unit_id = _dirty_component_unit_id(
            build_plan=build_plan, dirty_path=normalized_dirty_path
        )
        if component_unit_id is not None and component_unit_id in current_unit_ids:
            dirty_unit_ids.add(component_unit_id)
            continue
        if (
            normalized_dirty_path == normalized_site_root
            or normalized_dirty_path.is_relative_to(normalized_site_root)
        ):
            return current_unit_ids
        if (
            normalized_dirty_path == normalized_workspace_root
            or normalized_dirty_path.is_relative_to(normalized_workspace_root)
        ):
            return current_unit_ids
    return frozenset(dirty_unit_ids)


def _dirty_component_unit_id(
    *, build_plan: EffectiveBuildPlan, dirty_path: Path
) -> str | None:
    for component in build_plan.site.components:
        if any(
            _matches_stage_input(dirty_path, candidate)
            for candidate in (
                component.metadata_file,
                component.pages_root,
                component.assets_root,
                component.content_source.local_dir
                if component.content_source is not None
                else None,
            )
        ):
            return f"component:{component.slug}"
    return None


def _matches_stage_input(path: Path, candidate_root: Path | None) -> bool:
    if candidate_root is None:
        return False
    normalized_candidate_root = candidate_root.resolve(strict=False)
    return path == normalized_candidate_root or path.is_relative_to(
        normalized_candidate_root
    )


def _reported_changes_are_files(dirty_paths: tuple[Path, ...]) -> bool:
    """Whether every reported path is a regular file or gone.

    A changed directory or symlink can change which file a page's source
    path names without changing that file, so units then stage every page.
    """

    for path in dirty_paths:
        try:
            status = path.lstat()
        except FileNotFoundError:
            continue
        except OSError:
            return False
        if not stat.S_ISREG(status.st_mode):
            return False
    return True


def _unclaimed_seed_paths(trusted_stage: TrustedStageState) -> set[str]:
    claims = (
        trusted_stage.incremental_state.output_ownership.claims
        if trusted_stage.incremental_state is not None
        else ()
    )
    claimed = {str(claim.stage_relative_path) for claim in claims}
    # A path is claimed when it is a claim, lies under one, or contains one.
    claim_ancestors = {
        ancestor for claim in claimed for ancestor in _stage_path_ancestors(claim)
    }
    stage_root = str(trusted_stage.stage_root)
    unknown_paths: set[str] = set()
    for directory, directory_names, file_names in os.walk(stage_root):
        relative_directory = os.path.relpath(directory, stage_root)
        prefix = "" if relative_directory == "." else f"{relative_directory}/"
        for name in file_names:
            if not _stage_path_is_claimed(prefix + name, claimed, claim_ancestors):
                unknown_paths.add(prefix + name)
        entered: list[str] = []
        for name in directory_names:
            stage_relative_path = prefix + name
            if not _stage_path_is_claimed(stage_relative_path, claimed, claim_ancestors):
                unknown_paths.add(stage_relative_path)
                entered.append(name)
            elif stage_relative_path in claim_ancestors and not _stage_path_is_claimed_below(
                stage_relative_path, claimed
            ):
                entered.append(name)
            # Everything below a claim is claimed, so claimed directories are
            # not entered.
        directory_names[:] = entered
    return unknown_paths


def _stage_path_is_claimed(
    stage_relative_path: str, claimed: set[str], claim_ancestors: set[str]
) -> bool:
    return (
        stage_relative_path in claimed
        or stage_relative_path in claim_ancestors
        or any(ancestor in claimed for ancestor in _stage_path_ancestors(stage_relative_path))
    )


def _stage_path_is_claimed_below(stage_relative_path: str, claimed: set[str]) -> bool:
    """Whether the path is a claim or lies under one."""

    return stage_relative_path in claimed or any(
        ancestor in claimed for ancestor in _stage_path_ancestors(stage_relative_path)
    )


def _stage_path_ancestors(stage_relative_path: str) -> Iterator[str]:
    separator = stage_relative_path.rfind("/")
    while separator > 0:
        stage_relative_path = stage_relative_path[:separator]
        yield stage_relative_path
        separator = stage_relative_path.rfind("/")


def _failed_cycle_outcome(
    *,
    cycle_number: int,
    profile: ExecutionProfile = ExecutionProfile.LOCAL,
    trusted_stage: TrustedStageState | None,
    prior_watch_roots: tuple[Path, ...],
    diagnostics: tuple[PipelineDiagnosticEntry, ...],
    evaluation: EvaluationResult | None = None,
    workspace_root: Path | None = None,
    private_roots: tuple[Path, ...] = (),
) -> WatchCycleOutcome:
    return WatchCycleOutcome(
        report=build_stage_run_report(
            command=StageCommand.WATCH,
            profile=profile,
            evaluation=evaluation,
            diagnostics=diagnostics,
            succeeded=False,
            wrote_stage=False,
            stage_usable=trusted_stage is not None,
            stage_root_path=trusted_stage.stage_root
            if trusted_stage is not None
            else None,
            manifest_path=trusted_stage.manifest_path
            if trusted_stage is not None
            else None,
            cycle=cycle_number,
            workspace_root=workspace_root,
            private_roots=private_roots,
        ),
        trusted_stage=trusted_stage,
        watch_roots=prior_watch_roots,
    )


def _emit_cycle_report(
    *, invocation: WatchInvocation, report: StageRunReportV1, stdout: TextIO
) -> None:
    if invocation.report_request.output_path is None:
        return
    request = revalidate_report_request(
        cwd=invocation.layout.cwd,
        request=invocation.report_request,
        forbidden_roots=(invocation.layout.stage_root, invocation.layout.work_root),
    )
    emit_report(
        request=request,
        report=report,
        text_output=render_text_report(report),
        stdout=stdout,
    )


@contextmanager
def _open_watch_event_output(
    *, request: WatchEventRequest | None, stdout: TextIO
) -> Iterator[TextIO | None]:
    """Open the configured watch-event sink so watch owns its machine stream directly."""

    if request is None:
        yield None
        return
    if request.writes_to_stdout:
        yield stdout
        return
    output_path = request.output_path
    if output_path is None:
        raise AssertionError("Watch event output path must exist for file-backed sinks")
    with output_path.open("w", encoding="utf-8", buffering=1) as handle:
        yield handle


@contextmanager
def _graceful_watch_shutdown() -> Iterator[_WatchShutdownController]:
    """Translate later watch shutdown signals into an orderly stop request."""

    controller = _WatchShutdownController(stop_event=threading.Event())
    previous_handlers = {
        signum: signal.getsignal(signum) for signum in _WATCH_SHUTDOWN_SIGNALS
    }

    def _handle_shutdown(signum: int, frame: FrameType | None) -> None:
        del signum, frame
        controller.request_shutdown()

    try:
        for signum in _WATCH_SHUTDOWN_SIGNALS:
            signal.signal(signum, _handle_shutdown)
        yield controller
    finally:
        for signum, previous_handler in previous_handlers.items():
            signal.signal(signum, previous_handler)


def _load_trusted_stage(stage_root: Path) -> TrustedStageState | None:
    try:
        validate_visible_stage_target_path(stage_root)
    except StageIntegrityError:
        return None

    normalized_stage_root = stage_root.resolve(strict=False)
    try:
        if not normalized_stage_root.exists() or not normalized_stage_root.is_dir():
            return None
        validate_materialized_stage_tree(normalized_stage_root)
        manifest_path = normalized_stage_root / "manifest.json"
        if (
            not manifest_path.exists()
            or not manifest_path.is_file()
            or manifest_path.is_symlink()
        ):
            return None
        manifest = load_stage_manifest(
            manifest_path.read_text(encoding="utf-8"),
            document_format=DocumentFormat.JSON,
            source_name=str(manifest_path),
        )
    except OSError:
        return None
    except Exception:
        return None
    return TrustedStageState(
        stage_root=normalized_stage_root,
        manifest_path=manifest_path,
        manifest=manifest,
        incremental_state=load_retained_stage_incremental_state(
            stage_root=normalized_stage_root, manifest=manifest
        ),
    )


def _published_trusted_stage(stage_root: Path, build_outcome: BuildRunOutcome) -> TrustedStageState | None:
    """Return the trusted state of a stage this process just published.

    The build's own manifest and incremental metadata are what it wrote to
    the stage, and publication validated the tree before swapping it in, so
    they are used without reading the stage back. A build that recorded no
    incremental metadata falls back to loading the stage.
    """

    memo = build_outcome.memo
    if memo.incremental_state is None:
        loaded = _load_trusted_stage(stage_root)
        return _with_build_memo(loaded, memo) if loaded is not None else None
    normalized_stage_root = stage_root.resolve(strict=False)
    return TrustedStageState(
        stage_root=normalized_stage_root,
        manifest_path=normalized_stage_root / "manifest.json",
        manifest=build_outcome.manifest,
        incremental_state=memo.incremental_state,
        build_memo=memo,
    )


def _with_build_memo(trusted_stage: TrustedStageState, memo: BuildMemo) -> TrustedStageState:
    """Attach the memo of the build that published the stage.

    Unit records reloaded from the published stage that equal the build's
    normalized records are replaced by them, so one copy of each stays in
    memory.
    """

    normalized_units = memo.normalized_units
    incremental_state = trusted_stage.incremental_state
    if incremental_state is None:
        return replace(trusted_stage, build_memo=memo)
    units = tuple(
        normalized.manifest
        if (normalized := normalized_units.get(unit.unit_id)) is not None
        and normalized.manifest == unit
        else unit
        for unit in incremental_state.unit_contributions.units
    )
    return replace(
        trusted_stage,
        incremental_state=replace(
            incremental_state,
            unit_contributions=incremental_state.unit_contributions.model_copy(
                update={"units": units}
            ),
        ),
        build_memo=memo,
    )


def _build_cycle_failure_diagnostic(message: str) -> PipelineDiagnosticEntry:
    return PipelineDiagnosticEntry(
        severity=DiagnosticSeverity.ERROR,
        code=_WATCH_FAILURE_DIAGNOSTIC_CODE,
        message=message,
    )


def _snapshot_watch_roots(
    paths: tuple[Path, ...], workspace_root: Path
) -> tuple[Path, ...]:
    """Watch an existing ancestor so absent files and directories can appear."""
    roots = []
    workspace_root = workspace_root.resolve(strict=False)
    for path in paths:
        candidate = path.parent
        while not candidate.exists() and candidate != candidate.parent:
            candidate = candidate.parent
        if candidate.is_relative_to(workspace_root):
            roots.append(candidate)
    return tuple(roots)


def _is_immutable_context_change(build_plan: EffectiveBuildPlan, path: Path) -> bool:
    """Ignore cached historical page edits, while detecting context-root removal."""
    for component in build_plan.site.components:
        if component.authored.provider_snapshot is None:
            continue
        roots = {artifact.docs_root for artifact in component.artifacts}
        for root in roots:
            for storage in ("releases", "candidates"):
                cache = root / storage
                if not path.is_relative_to(cache):
                    continue
                for context in build_plan.desired_versions:
                    if context.version and path == cache / context.version:
                        return False
                return path != cache
    return False


def _failed_input_watch_roots(
    invocation: WatchInvocation, prior_roots: tuple[Path, ...]
) -> tuple[Path, ...]:
    """Retain recovery coverage when a newly configured inventory cannot load."""
    try:
        loaded = load_catalog_input(
            invocation.layout.workspace_root, invocation.layout.catalog_path
        )
        sources = resolve_catalog_source_bindings(
            catalog=loaded.catalog, workspace_root=invocation.layout.workspace_root
        )
        paths = tuple(
            resolve_repo_path(
                sources[item.provider_snapshot.source].local_dir,
                item.provider_snapshot.path,
            )
            for item in loaded.catalog.components
            if item.provider_snapshot is not None
        )
        source_paths = tuple(
            item.local_dir
            for item in resolve_component_source_roots(
                catalog=loaded.catalog, workspace_root=invocation.layout.workspace_root
            )
        )
        return _derive_watch_roots(
            site_root=invocation.layout.site_root,
            catalog_path=loaded.catalog_path,
            provider_snapshot_path=None,
            planning_roots=prior_roots
            + _snapshot_watch_roots(
                paths + source_paths, invocation.layout.workspace_root
            ),
        )
    except (SitePipelineCliError, ValueError, OSError):
        return prior_roots
