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

"""Deterministic first-wave staging coordinator with owned-unit boundaries."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from pydantic import ValidationError

from buildish_site_pipeline.build_cache import BuildCache
from buildish_site_pipeline.cli.errors import (
    RetainedStageError,
    StageIntegrityError,
)
from buildish_site_pipeline.models import ProviderSnapshotDocumentV1
from buildish_site_pipeline.models.emitted.planning_stage_contract import (
    PipelineDiagnosticEntry,
    StageCommand,
    StageManifestV1,
)

from .file_writes import copy_file_replacing
from .manifest_builder import build_stage_manifest
from .ownership import OwnedUnit, OwnedUnitKind, build_owned_units
from .publication import (
    StagePublicationResult,
    finalize_stage_publication,
    validate_visible_stage_target_path,
)
from .spec_builder import build_worker_spec_for_unit
from .types import (
    BuildRequest,
    BuildRunOutcome,
    EffectiveBuildPlan,
    BuildMemo,
    StageDestination,
    StagedPageReuse,
    WorkRootLayout,
)
from .destination_claims import DestinationClaim, collect_destination_claims, validate_destination_claims
from .worker_entrypoint import execute_worker_spec
from .worker_protocol import (
    WorkerResultWire,
    WorkerSpecWire,
)
from .workdirs import (
    RunWorkspace,
    create_work_root_layout,
    prepare_next_stage_root,
    remove_work_root,
)


_WORKER_PROCESS_TIMEOUT_SECONDS = 120.0


def run_build(request: BuildRequest) -> BuildRunOutcome:
    """Materialize one private next-stage tree from one effective build plan."""

    claims = request.claims
    if claims is None:
        claims = collect_destination_claims(
            request.build_plan.site, request.build_plan.selected_versions, request.build_plan.snapshot_paths
        )
        validate_destination_claims(claims)
    stage_root = prepare_next_stage_root(request.destination.stage_root)
    layout = create_work_root_layout(next_stage_root=stage_root)
    try:
        if request.seed_stage_root is not None:
            _seed_next_stage_root(
                candidate_stage_root=layout.next_stage_root,
                seed_stage_root=request.seed_stage_root,
                removals=request.seed_stage_removals,
            )
        units = build_owned_units(request.build_plan)
        page_reuse: dict[str, StagedPageReuse] = {}
        worker_results, built_unit_ids = _run_owned_units(
            request=request, layout=layout, units=units, page_reuse=page_reuse
        )
        memo = BuildMemo()
        manifest = build_stage_manifest(
            layout=layout,
            command=request.command,
            build_plan=request.build_plan,
            diagnostics=request.diagnostics,
            provider_snapshot=request.provider_snapshot,
            worker_results=worker_results,
            retained_unit_manifests=request.retained_unit_manifests,
            owned_units=units,
            claims=claims,
            build_cache=request.build_cache,
            previous_memo=request.previous_memo,
            memo=memo,
            seed_stage_root=request.seed_stage_root,
            page_reuse=page_reuse,
        )
        return BuildRunOutcome(
            command=request.command,
            layout=layout,
            manifest=manifest,
            worker_count=request.operator_policy.normalized_pool_size(),
            built_unit_ids=built_unit_ids,
            memo=memo,
        )
    except Exception:
        remove_work_root(layout)
        raise


def materialize_stage_tree(
    *,
    build_plan: EffectiveBuildPlan,
    diagnostics: tuple[PipelineDiagnosticEntry, ...],
    provider_snapshot: ProviderSnapshotDocumentV1,
    stage_root: Path,
    command: StageCommand = StageCommand.BUILD,
) -> StageManifestV1:
    """Materialize one private stage tree directly into the provided stage root."""

    outcome = run_build(
        BuildRequest(
            command=command,
            build_plan=build_plan,
            diagnostics=diagnostics,
            provider_snapshot=provider_snapshot,
            destination=StageDestination(stage_root=stage_root),
        ),
    )
    cleanup_after_publication(outcome)
    return outcome.manifest


def publish_stage(
    *,
    build_plan: EffectiveBuildPlan,
    diagnostics: tuple[PipelineDiagnosticEntry, ...],
    provider_snapshot: ProviderSnapshotDocumentV1,
    stage_root: Path,
    assembly_root: Path | None = None,
    allow_replace_existing: bool = False,
    command: StageCommand = StageCommand.BUILD,
    build_cache: BuildCache | None = None,
    claims: tuple[DestinationClaim, ...] | None = None,
) -> StagePublicationResult:
    """Build one stage tree privately and then publish it atomically."""

    validate_visible_stage_target_path(stage_root)
    normalized_stage_root = stage_root.resolve(strict=False)
    parent_path = normalized_stage_root.parent
    parent_path.mkdir(parents=True, exist_ok=True)
    temp_root = (
        assembly_root.resolve(strict=False)
        if assembly_root is not None
        else Path(tempfile.mkdtemp(prefix=".stage-build.", dir=parent_path))
    )
    outcome: BuildRunOutcome | None = None
    try:
        outcome = run_build(
            BuildRequest(
                command=command,
                build_plan=build_plan,
                diagnostics=diagnostics,
                provider_snapshot=provider_snapshot,
                destination=StageDestination(stage_root=temp_root),
                build_cache=build_cache,
                claims=claims,
            ),
        )
        publication = finalize_stage_publication(
            candidate_stage_root=outcome.layout.next_stage_root,
            stage_root=normalized_stage_root,
            allow_replace_existing=allow_replace_existing,
        )
        cleanup_after_publication(outcome)
        return publication
    except Exception as error:
        if assembly_root is not None:
            raise RetainedStageError(
                f"Retained failed stage assembly root for inspection: {temp_root}"
            ) from error
        # run_build cleans up after its own failures; once it has returned,
        # removing its work root is this function's job.
        if outcome is not None:
            cleanup_after_publication(outcome)
        shutil.rmtree(temp_root, ignore_errors=True)
        raise


def _run_owned_units(
    *,
    request: BuildRequest,
    layout: WorkRootLayout,
    units: tuple[OwnedUnit, ...],
    page_reuse: dict[str, StagedPageReuse] | None = None,
) -> tuple[tuple[WorkerResultWire, ...], tuple[str, ...]]:
    """Run the selected units' workers.

    Component units run in this process record how they staged their pages
    in ``page_reuse``, by unit id, and may link unchanged ones from the seed
    stage when the request allows it.
    """

    if request.included_unit_ids is not None:
        units = tuple(
            unit for unit in units if unit.unit_id in request.included_unit_ids
        )
    run_workspace = RunWorkspace(
        workspace_root=request.build_plan.workspace_root, layout=layout
    )
    specs = tuple(
        build_worker_spec_for_unit(
            unit=unit,
            workspace_root=request.build_plan.workspace_root,
            site_components=request.build_plan.site.components,
            run_workspace=run_workspace,
            release_notes_texts=request.build_plan.release_notes_texts,
        )
        for unit in units
    )
    if not specs:
        return (), ()

    worker_count = min(request.operator_policy.normalized_pool_size(), len(specs))
    results = (
        tuple(
            execute_worker_spec(spec, _page_reuse_for(request, layout, spec, page_reuse))
            for spec in specs
        )
        if worker_count == 1
        else _run_worker_specs_in_pool(specs=specs, worker_count=worker_count)
    )
    return tuple(result.require_success() for result in results), tuple(
        spec.unit_id for spec in specs
    )


def _page_reuse_for(
    request: BuildRequest,
    layout: WorkRootLayout,
    spec: WorkerSpecWire,
    page_reuse: dict[str, StagedPageReuse] | None,
) -> StagedPageReuse | None:
    if page_reuse is None or spec.unit_kind != OwnedUnitKind.COMPONENT.value:
        return None
    previous = request.previous_memo
    reusable = (
        request.reuse_staged_pages
        and request.seed_stage_root is not None
        and previous is not None
    )
    reuse = StagedPageReuse(
        stage_root=layout.next_stage_root,
        seed_stage_root=request.seed_stage_root if reusable else None,
        previous=previous.staged_pages.get(spec.unit_id, {}) if reusable and previous is not None else {},
    )
    page_reuse[spec.unit_id] = reuse
    return reuse


class _StageFileLinker:
    """``copytree`` copy function that hard-links each seed file.

    Seeding links instead of copying: every stage write replaces a file
    instead of writing into it, so a link never changes the seed. After the
    first failed link, for example across file systems or on one without
    hard links, the remaining files are copied.
    """

    def __init__(self) -> None:
        self._link = True

    def __call__(self, source: str, destination: str) -> None:
        if self._link:
            try:
                os.link(source, destination)
                return
            except FileExistsError:
                Path(destination).unlink()
                try:
                    os.link(source, destination)
                    return
                except OSError:
                    self._link = False
            except OSError:
                self._link = False
        copy_file_replacing(Path(source), Path(destination))


def _seed_next_stage_root(
    *, candidate_stage_root: Path, seed_stage_root: Path, removals: tuple[str, ...]
) -> None:
    shutil.copytree(
        seed_stage_root, candidate_stage_root, copy_function=_StageFileLinker(), dirs_exist_ok=True
    )
    normalized_candidate_root = candidate_stage_root.resolve(strict=False)
    for stage_relative_path in removals:
        target_path = (candidate_stage_root / Path(stage_relative_path)).resolve(
            strict=False
        )
        if not target_path.is_relative_to(normalized_candidate_root):
            raise StageIntegrityError(
                f"Seed-stage removal escapes candidate root: {stage_relative_path}"
            )
        if not target_path.exists():
            continue
        if target_path.is_dir():
            shutil.rmtree(target_path)
        else:
            target_path.unlink()


def _run_worker_specs_in_pool(
    *, specs: tuple[WorkerSpecWire, ...], worker_count: int
) -> tuple[WorkerResultWire, ...]:
    ordered_results: list[WorkerResultWire | None] = [None] * len(specs)
    with ThreadPoolExecutor(max_workers=worker_count) as executor:
        future_to_index = {
            executor.submit(_run_worker_subprocess, spec): index
            for index, spec in enumerate(specs)
        }
        for future in as_completed(future_to_index):
            ordered_results[future_to_index[future]] = future.result()
    return tuple(result for result in ordered_results if result is not None)


def _run_worker_subprocess(spec: WorkerSpecWire) -> WorkerResultWire:
    completed = subprocess.run(
        [
            sys.executable,
            "-m",
            "buildish_site_pipeline.staging.worker_entrypoint",
        ],
        input=spec.model_dump_json(by_alias=True),
        capture_output=True,
        env=_worker_process_env(),
        text=True,
        timeout=_WORKER_PROCESS_TIMEOUT_SECONDS,
        check=False,
    )
    if completed.returncode != 0:
        stderr = completed.stderr.strip()
        raise StageIntegrityError(
            f"Worker {spec.unit_id!r} exited with status {completed.returncode}: {stderr or 'no stderr output'}",
        )
    try:
        return WorkerResultWire.model_validate_json(completed.stdout)
    except ValidationError as exc:
        raise StageIntegrityError(
            f"Worker {spec.unit_id!r} returned malformed JSON"
        ) from exc


def _worker_process_env() -> dict[str, str]:
    env = dict(os.environ)
    python_path = os.pathsep.join(path for path in sys.path if path)
    if python_path:
        existing = env.get("PYTHONPATH")
        env["PYTHONPATH"] = (
            python_path if not existing else f"{python_path}{os.pathsep}{existing}"
        )
    return env


def cleanup_after_publication(outcome: BuildRunOutcome) -> None:
    """Remove private work roots once callers no longer need them."""

    remove_work_root(outcome.layout)
