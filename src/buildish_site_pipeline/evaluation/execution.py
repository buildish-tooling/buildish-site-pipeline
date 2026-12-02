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

"""Main shared contextual evaluation entry point."""

from __future__ import annotations

from dataclasses import replace

from buildish_site_pipeline.build_cache import BuildCache
from buildish_site_pipeline.models.enums import DiagnosticSeverity

from . import diagnostic_codes
from .collector import DiagnosticCollector
from .phases import collect_evaluation_artifacts
from .summary import build_check_summary, build_run_status
from .types import (
    EvaluationMemo,
    EvaluationRequest,
    EvaluationResult,
    StageReadinessResult,
)

from buildish_site_pipeline.planning.types import PlanningEvaluation


def run_evaluation(
    *,
    request: EvaluationRequest,
    planning: PlanningEvaluation,
    build_cache: BuildCache | None = None,
    memo: EvaluationMemo | None = None,
) -> EvaluationResult:
    """Run the shared contextual validation pipeline.

    A ``build_cache`` supplies and collects per-page results; the caller saves
    it once the run is done. A ``memo`` keeps results across evaluations in
    one process.
    """

    build_plan_result = planning.build_plan_result
    collector = DiagnosticCollector()
    collector.extend(planning.diagnostics)
    if planning.watch_plan is not None:
        collector.extend(planning.watch_plan.diagnostics)
    artifacts = collect_evaluation_artifacts(
        planning=planning, collector=collector, build_cache=build_cache, memo=memo
    )
    if build_cache is not None and not artifacts.page_inventory.complete:
        build_cache.mark_partial()
    if build_plan_result.candidate is None:
        collector.add(
            severity=DiagnosticSeverity.ERROR,
            code=diagnostic_codes.BUILD_PLAN_UNAVAILABLE,
            message="Planning did not produce a usable build plan candidate",
        )

    diagnostics = collector.build()
    counts = collector.counts()
    run_status = build_run_status(counts)
    stage_readiness = StageReadinessResult.from_diagnostics(
        diagnostics=diagnostics,
        build_plan_candidate=(
            replace(
                build_plan_result.candidate,
                release_notes_texts={item.target.source_path: item.text for item in artifacts.release_notes.items},
            )
            if build_plan_result.candidate is not None
            else None
        ),
    )
    return EvaluationResult(
        request=request,
        planning=planning,
        diagnostics=diagnostics,
        counts=counts,
        run_status=run_status,
        stage_gate=stage_readiness.gate,
        build_plan=stage_readiness.build_plan,
        artifacts=artifacts,
        check_summary=build_check_summary(
            counts=counts,
            fail_on_severity=request.fail_on_severity,
        ),
    )
