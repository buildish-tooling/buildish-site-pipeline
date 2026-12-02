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

"""Incremental watch equivalence tests against fresh clean builds."""

from __future__ import annotations

import io
import json
import shutil
import tempfile
import threading
import unittest
from pathlib import Path
import unittest.mock
import yaml
import frontmatter

from buildish_site_pipeline.cli import _run
from buildish_site_pipeline.cli.errors import StageIntegrityError
from buildish_site_pipeline.commands.shared import load_workspace_inputs
from buildish_site_pipeline.evaluation import (
    EvaluationMode,
    EvaluationRequest,
    run_evaluation,
)
from buildish_site_pipeline.models.enums import RecordKind
from buildish_site_pipeline.models.enums import PlanningTarget
from buildish_site_pipeline.planning import evaluate_planning
from buildish_site_pipeline.staging.coordinator import materialize_stage_tree
from tests.support.staging import (
    _expand_workspace_for_multiple_owned_units,
    _stage_snapshot,
)
from tests.support.workspace import _cwd, _fake_watch_event_stream_factory, _workspace


class WatchIncrementalTests(unittest.TestCase):
    def test_partial_selection_removal_and_restoration_match_clean_build(self):
        from tests.staging.test_component_publication import configure_inherited_selection

        for restore in (False, True):
            with self.subTest(restore=restore), _workspace(with_content_file=True) as root:
                configure_inherited_selection(root)
                catalog_path = root / "site/catalog.yaml"

                def suppress(catalog_path=catalog_path):
                    catalog = yaml.safe_load(catalog_path.read_text())
                    catalog["components"][0]["artifacts"][0]["publicationSelection"] = {
                        "development": False, "releases": {"mode": "none"}, "namedRefs": [],
                    }
                    catalog_path.write_text(yaml.safe_dump(catalog, sort_keys=False))
                    return (catalog_path,)

                def inherit(catalog_path=catalog_path):
                    catalog = yaml.safe_load(catalog_path.read_text())
                    catalog["components"][0]["artifacts"][0]["publicationSelection"] = None
                    catalog_path.write_text(yaml.safe_dump(catalog, sort_keys=False))
                    return (catalog_path,)

                responses = [(True, suppress)]
                if restore:
                    responses.extend([(False, ()), (True, inherit)])
                watched = _run_watch_then_snapshot(workspace_root=root, responses=[*responses, (False, None)])
                code, clean = _run_clean_build_snapshot(root)
                self.assertEqual(code, 0)
                self.assertEqual(watched, clean)
                stage = root / "site/.stage/content/spark"
                self.assertEqual((stage / "development/index.md").exists(), restore)
                self.assertEqual((stage / "releases/1.0/index.md").exists(), restore)
                self.assertIn("line head body", (stage / "development/4.0/index.md").read_text())


    def test_retained_component_source_is_recomputed_after_another_component_edit(self):
        from buildish_site_pipeline.cli.main import parse_invocation
        from buildish_site_pipeline.commands.watch import (
            _load_trusted_stage, _run_watch_cycle, _select_incremental_build,
        )

        with _workspace(with_content_file=True, topology="grouped_large") as root:
            (root / "components/operator/docs/alias.md").symlink_to("index.md")
            with _cwd(root):
                invocation = parse_invocation(["watch"])
            first = _run_watch_cycle(invocation=invocation, cycle_number=1, trusted_stage=None, prior_watch_roots=(), dirty_paths=())
            self.assertTrue(first.report.summary.succeeded, first.report)
            metadata = root / "site/.stage/data/_pipeline/unit-contributions.json"
            cached = json.loads(metadata.read_text())
            retained = next(unit for unit in cached["units"] if unit["unitId"] == "component:spark-operator")
            alias = next(page for page in retained["pages"] if page["stageRelativePath"].endswith("/alias.md"))
            self.assertEqual(alias["sourcePath"], "components/operator/docs/alias.md")
            self.assertEqual(alias["source"]["path"], "docs/alias.md")
            for page in retained["pages"]:
                page["source"] = {"key": "stale", "path": "wrong.md", "repository": "https://forge.example/stale", "viewRef": "wrong"}
            metadata.write_text(json.dumps(cached))
            trusted = _load_trusted_stage(root / "site/.stage")
            self.assertIsNotNone(trusted)
            dirty = root / "components/spark/docs/index.md"
            dirty.write_text("updated development docs\n")
            loaded = load_workspace_inputs(root)
            planning = evaluate_planning(
                target=PlanningTarget.WATCH, workspace_root=root, catalog=loaded.catalog,
                provider_snapshot=loaded.provider_snapshot, component_documents=loaded.component_documents,
            )
            selection = _select_incremental_build(
                trusted_stage=trusted, build_plan=planning.build_plan_result.candidate,
                dirty_paths=(dirty,), workspace_root=root, site_root=root / "site",
                catalog_path=root / "site/catalog.yaml", provider_snapshot_path=loaded.provider_snapshot_path,
            )
            self.assertEqual(selection.included_unit_ids, frozenset({"component:spark"}))
            self.assertEqual([unit.unit_id for unit in selection.retained_unit_manifests], ["component:spark-operator"])
            second = _run_watch_cycle(invocation=invocation, cycle_number=2, trusted_stage=trusted, prior_watch_roots=first.watch_roots, dirty_paths=(dirty,))
            self.assertTrue(second.report.summary.succeeded, second.report)
            code, clean = _run_clean_build_snapshot(root)
            self.assertEqual(code, 0)
            watched = _stage_snapshot_without_manifest(root / "site/.stage")
            # Existing retained-page finalization adds separator blank lines.
            # Compare all metadata and parsed body text without those separators.
            for snapshot in (watched, clean):
                snapshot["data/_pipeline/unit-contributions.json"]["units"].sort(key=lambda unit: unit["unitId"])
                snapshot["data/content-index.json"]["items"].sort(key=lambda item: item["id"])
                for name, value in snapshot.items():
                    if name.endswith(".md"):
                        post = frontmatter.loads(value.decode())
                        snapshot[name] = (post.metadata, post.content.lstrip("\n"))
            self.assertEqual(watched, clean)

    def test_provenance_configuration_changes_match_clean_build(self):
        for change in ("defaultBranch", "developmentRef", "authoredRoot", "bindingRoot"):
            with self.subTest(change=change), _workspace(with_content_file=True) as root:
                (root / "components/runtime/docs/guide.md").write_text("guide\n")

                def mutate(change=change):
                    catalog_path = root / "site/catalog.yaml"
                    metadata_path = root / "components/runtime/site/component.yaml"
                    catalog = yaml.safe_load(catalog_path.read_text())
                    metadata = yaml.safe_load(metadata_path.read_text())
                    if change == "defaultBranch":
                        catalog["sources"]["runtime"]["defaultBranch"] = "new-default"
                    elif change == "developmentRef":
                        metadata["artifacts"][0]["versioning"]["developmentRef"] = "refs/heads/topic/docs"
                    else:
                        (root / "components/runtime/docs").rename(root / "components/runtime/manual")
                        if change == "authoredRoot":
                            metadata["artifacts"][0]["docsRoot"] = "manual"
                        else:
                            catalog["components"][0]["artifacts"][0]["docsRoot"] = "manual"
                    if change in ("developmentRef", "authoredRoot"):
                        metadata_path.write_text(yaml.safe_dump(metadata, sort_keys=False))
                        return (metadata_path,)
                    catalog_path.write_text(yaml.safe_dump(catalog, sort_keys=False))
                    return (catalog_path,)

                watched = _run_watch_then_snapshot(workspace_root=root, responses=[(True, mutate), (False, None)])
                code, clean = _run_clean_build_snapshot(root)
                self.assertEqual(code, 0)
                self.assertEqual(watched, clean)

    def test_component_edit_matches_fresh_clean_build(self) -> None:
        with _workspace(with_content_file=True) as workspace_root:
            _expand_workspace_for_multiple_owned_units(workspace_root)
            watched_file = workspace_root / "components/runtime/docs/releases/4.0.0/index.md"

            def _mutate_component_page():
                watched_file.write_text("hello from incremental watch\n", encoding="utf-8")
                return (watched_file,)

            watch_snapshot = _run_watch_then_snapshot(
                workspace_root=workspace_root,
                responses=[(True, _mutate_component_page), (False, None)],
            )
            build_exit_code, build_snapshot = _run_clean_build_snapshot(workspace_root)

        self.assertEqual(build_exit_code, 0)
        self.assertEqual(watch_snapshot, build_snapshot)

    def test_edit_cycles_normalize_and_finalize_only_rebuilt_units(self) -> None:
        from buildish_site_pipeline.staging import aggregates

        normalized_unit_ids: list[list[str]] = []
        original_normalize = aggregates._normalize_unit_manifest  # noqa: SLF001

        def _recording_normalize(**kwargs):
            normalized_unit_ids[-1].append(kwargs["manifest"].unit_id)
            return original_normalize(**kwargs)

        original_load = aggregates._load_unit_contribution_manifests  # noqa: SLF001

        def _recording_load(**kwargs):
            normalized_unit_ids.append([])
            finalized_components.append([])
            indexed_components.append(set())
            serialized_units.append([])
            return original_load(**kwargs)

        indexed_components: list[set[str]] = []
        original_index = aggregates._iter_content_index_entries  # noqa: SLF001

        def _recording_index(build_plan, pages):
            indexed_components[-1].update(page.component_slug for page in pages)
            return original_index(build_plan, pages)

        serialized_units: list[list[str]] = []
        original_serialize = aggregates._serialize_item  # noqa: SLF001

        def _recording_serialize(item, *, indent):
            if hasattr(item, "unit_id") and hasattr(item, "pages"):
                serialized_units[-1].append(item.unit_id)
            return original_serialize(item, indent=indent)

        finalized_components: list[list[str]] = []
        original_finalize = aggregates.finalize_staged_page

        def _recording_finalize(**kwargs):
            finalized_components[-1].append(kwargs["cache_partition"])
            return original_finalize(**kwargs)

        with _workspace(with_content_file=True, topology="grouped_large") as workspace_root:
            watched_file = workspace_root / "components/operator/docs/index.md"

            # Before each edit, every published stage file is linked aside. The
            # next cycle seeds by hard links, so a write into a seeded file
            # instead of replacing it would show up here.
            published_files: dict[Path, bytes] = {}
            holding = tempfile.TemporaryDirectory(dir=workspace_root.parent)
            self.addCleanup(holding.cleanup)
            holding_root = Path(holding.name)

            def _edit(text):
                def _mutate():
                    stage_root = workspace_root / "site/.stage"
                    for path in stage_root.rglob("*"):
                        if path.is_file():
                            held = holding_root / str(len(published_files))
                            held.parent.mkdir(exist_ok=True)
                            held.hardlink_to(path)
                            published_files[held] = path.read_bytes()
                    watched_file.write_text(text, encoding="utf-8")
                    return (watched_file,)

                return _mutate

            with (
                unittest.mock.patch.object(aggregates, "_normalize_unit_manifest", side_effect=_recording_normalize),
                unittest.mock.patch.object(aggregates, "_load_unit_contribution_manifests", side_effect=_recording_load),
                unittest.mock.patch.object(aggregates, "finalize_staged_page", side_effect=_recording_finalize),
                unittest.mock.patch.object(aggregates, "_iter_content_index_entries", side_effect=_recording_index),
                unittest.mock.patch.object(aggregates, "_serialize_item", side_effect=_recording_serialize),
            ):
                watch_snapshot = _run_watch_then_snapshot(
                    workspace_root=workspace_root,
                    responses=[
                        (True, _edit("first edit\n")),
                        (False, ()),
                        (True, _edit("second edit\n")),
                        (False, None),
                    ],
                )
            build_exit_code, build_snapshot = _run_clean_build_snapshot(workspace_root)

            changed_published = [held for held, content in published_files.items() if held.read_bytes() != content]

        self.assertEqual(build_exit_code, 0)
        self.assertEqual(watch_snapshot, build_snapshot)
        self.assertTrue(published_files)
        self.assertEqual(changed_published, [])
        # Cycle 1 normalizes every unit; a startup re-run may follow, since
        # the workspace was written just before watch started.
        self.assertEqual(
            sorted(normalized_unit_ids[0]), ["component:spark", "component:spark-operator"]
        )
        self.assertIn(len(normalized_unit_ids), (3, 4))
        self.assertEqual(
            normalized_unit_ids[-2:], [["component:spark-operator"], ["component:spark-operator"]]
        )
        self.assertIn("spark", finalized_components[0])
        for finalized in finalized_components[-2:]:
            self.assertTrue(finalized)
            self.assertEqual(set(finalized), {"spark-operator"})
        self.assertEqual(indexed_components[0], {"spark", "spark-operator"})
        self.assertEqual(indexed_components[-2:], [{"spark-operator"}, {"spark-operator"}])
        self.assertEqual(sorted(serialized_units[0]), ["component:spark", "component:spark-operator"])
        self.assertEqual(serialized_units[-2:], [["component:spark-operator"], ["component:spark-operator"]])

    def test_published_state_kept_in_memory_equals_the_state_loaded_from_the_stage(self) -> None:
        from buildish_site_pipeline.commands import watch

        compared: list[str] = []
        original = watch._published_trusted_stage  # noqa: SLF001

        def _comparing(stage_root, build_outcome):
            kept = original(stage_root, build_outcome)
            loaded = watch._load_trusted_stage(stage_root)  # noqa: SLF001
            self.assertIsNotNone(kept)
            self.assertIsNotNone(loaded)
            self.assertIsNotNone(build_outcome.memo.incremental_state)
            self.assertEqual(kept.stage_root, loaded.stage_root)
            self.assertEqual(kept.manifest_path, loaded.manifest_path)
            self.assertEqual(kept.manifest, loaded.manifest)
            self.assertEqual(kept.incremental_state, loaded.incremental_state)
            compared.append(str(stage_root))
            return kept

        with _workspace(with_content_file=True, topology="grouped_large") as workspace_root:
            watched_file = workspace_root / "components/operator/docs/index.md"

            def _edit(text):
                def _mutate():
                    watched_file.write_text(text, encoding="utf-8")
                    return (watched_file,)

                return _mutate

            with unittest.mock.patch.object(watch, "_published_trusted_stage", side_effect=_comparing):
                _run_watch_then_snapshot(
                    workspace_root=workspace_root,
                    responses=[
                        (True, _edit("first edit\n")),
                        (False, ()),
                        (True, _edit("second edit\n")),
                        (False, None),
                    ],
                )

        self.assertGreaterEqual(len(compared), 3)

    def test_watch_removes_replaced_stages_and_cycle_trees_after_reporting(self) -> None:
        from buildish_site_pipeline.commands import watch

        pending_when_reported: list[int] = []
        original_after = watch._after_reported_cycle  # noqa: SLF001

        def _recording_after():
            pending_when_reported.append(len(watch._trees_to_remove or ()))  # noqa: SLF001
            original_after()
            self.assertEqual(watch._trees_to_remove, [])  # noqa: SLF001

        with _workspace(with_content_file=True) as workspace_root:
            watched_file = workspace_root / "components/runtime/docs/index.md"

            def _edit():
                watched_file.write_text("edited\n", encoding="utf-8")
                return (watched_file,)

            with unittest.mock.patch.object(watch, "_after_reported_cycle", side_effect=_recording_after):
                _run_watch_then_snapshot(
                    workspace_root=workspace_root,
                    responses=[(True, _edit), (False, None)],
                )
            leftovers = sorted(
                path.name
                for path in (workspace_root / "site").iterdir()
                if path.name.startswith(".stage.")
            )
            watch_work_root = workspace_root / "site/.site-pipeline-work/watch"
            self.assertTrue(watch_work_root.is_dir())
            cycle_trees = sorted(path.name for path in watch_work_root.glob("cycle-*"))

        # Each reported cycle left its cycle tree, and a replacement its old stage, to remove.
        self.assertTrue(pending_when_reported)
        self.assertTrue(all(count >= 1 for count in pending_when_reported))
        self.assertGreaterEqual(max(pending_when_reported), 2)
        self.assertEqual(leftovers, [])
        self.assertEqual(cycle_trees, [])
        self.assertIsNone(watch._trees_to_remove)  # noqa: SLF001

    def test_cycle_trees_left_by_an_earlier_process_do_not_fail_cycles(self) -> None:
        with _workspace(with_content_file=True, topology="grouped_large") as workspace_root:
            watch_work_root = workspace_root / "site/.site-pipeline-work/watch"
            for number in (1, 2, 3):
                leftover = watch_work_root / f"cycle-{number:06d}/stage/content/leftover.md"
                leftover.parent.mkdir(parents=True)
                leftover.write_text("left behind\n", encoding="utf-8")
            watched_file = workspace_root / "components/operator/docs/index.md"

            def _edit(text):
                def _mutate():
                    watched_file.write_text(text, encoding="utf-8")
                    return (watched_file.resolve(),)

                return _mutate

            events = io.StringIO()
            with unittest.mock.patch(
                "buildish_site_pipeline.commands.watch._WatchIo.emit_cycle_event",
                autospec=True,
                side_effect=lambda io_, report: events.write(f"{report.summary.succeeded}\n"),
            ):
                watch_snapshot = _run_watch_then_snapshot(
                    workspace_root=workspace_root,
                    responses=[
                        (True, _edit("first edit\n")),
                        (False, ()),
                        (True, _edit("second, longer edit\n")),
                        (False, None),
                    ],
                )
            build_exit_code, build_snapshot = _run_clean_build_snapshot(workspace_root)
            leftovers = sorted(path.name for path in watch_work_root.iterdir())

        self.assertEqual(build_exit_code, 0)
        self.assertEqual(watch_snapshot, build_snapshot)
        self.assertNotIn("False", events.getvalue().split())
        # Trees of other processes are not this process's to remove.
        self.assertEqual(leftovers, ["cycle-000001", "cycle-000002", "cycle-000003"])

    def test_changes_of_a_cycle_that_failed_to_build_are_built_by_the_next(self) -> None:
        from buildish_site_pipeline.commands import watch

        original_run_build = watch.run_build
        failures: list[str] = []

        def _failing_once(request):
            if failures == ["armed"]:
                failures[0] = "raised"
                raise StageIntegrityError("injected build failure")
            return original_run_build(request)

        with _workspace(with_content_file=True, topology="grouped_large") as workspace_root:
            spark_file = workspace_root / "components/spark/docs/index.md"
            operator_file = workspace_root / "components/operator/docs/index.md"

            def _edit(path, text, *, fail=False):
                def _mutate():
                    if fail:
                        failures.append("armed")
                    path.write_text(text, encoding="utf-8")
                    return (path.resolve(),)

                return _mutate

            with unittest.mock.patch.object(watch, "run_build", side_effect=_failing_once):
                watch_snapshot = _run_watch_then_snapshot(
                    workspace_root=workspace_root,
                    responses=[
                        (True, _edit(spark_file, "spark edit in the failed cycle\n", fail=True)),
                        (False, ()),
                        (True, _edit(operator_file, "operator edit\n")),
                        (False, None),
                    ],
                )
            build_exit_code, build_snapshot = _run_clean_build_snapshot(workspace_root)
            cycle_trees = list((workspace_root / "site/.site-pipeline-work/watch").glob("cycle-*"))

        self.assertEqual(failures, ["raised"])
        self.assertEqual(build_exit_code, 0)
        self.assertEqual(watch_snapshot, build_snapshot)
        self.assertEqual(cycle_trees, [])

    def test_edit_cycles_stage_only_changed_pages_and_link_the_others(self) -> None:
        from buildish_site_pipeline.staging import aggregates
        from buildish_site_pipeline.staging.units import component

        staged: list[list[str]] = [[]]
        finalized: list[list[str]] = [[]]
        original_stage = component.stage_authored_page
        original_finalize = aggregates.finalize_staged_page

        def _recording_stage(**kwargs):
            if kwargs["source_path"].is_relative_to(docs_root):
                staged[-1].append(kwargs["source_path"].relative_to(docs_root).as_posix())
            return original_stage(**kwargs)

        def _recording_finalize(**kwargs):
            if kwargs["cache_partition"] == "spark-operator":
                finalized[-1].append(kwargs["staged_page_path"].name)
            return original_finalize(**kwargs)

        with _workspace(with_content_file=True, topology="grouped_large") as workspace_root:
            catalog_path = workspace_root / "site/catalog.yaml"
            catalog = yaml.safe_load(catalog_path.read_text(encoding="utf-8"))
            catalog["components"][1]["localization"] = {"defaultLocale": "en", "supportedLocales": ["en", "de"]}
            catalog_path.write_text(yaml.safe_dump(catalog), encoding="utf-8")
            docs_root = workspace_root / "components/operator/docs"
            pages = {
                "guide.md": "---\ntitle: Guide\ntranslationKey: guide\n---\nGuide.\n",
                "de/guide.md": "---\ntitle: Anleitung\ntranslationKey: guide\n---\nAnleitung.\n",
                "a.md": "---\ntitle: A\n---\nA.\n",
                "b.md": "---\ntitle: B\n---\nB.\n",
            }
            for relative_path, text in pages.items():
                (docs_root / relative_path).parent.mkdir(parents=True, exist_ok=True)
                (docs_root / relative_path).write_text(text, encoding="utf-8")
            snapshots: list[tuple[dict[str, object], dict[str, object]]] = []

            def _compare_with_clean_build() -> None:
                shutil.rmtree(workspace_root / "site/.stage-clean", ignore_errors=True)
                # The clean build records into lists of its own.
                staged.append([])
                finalized.append([])
                exit_code, clean = _run_clean_build_snapshot(workspace_root)
                del staged[-1], finalized[-1]
                self.assertEqual(exit_code, 0)
                snapshots.append((_stage_snapshot_without_manifest(workspace_root / "site/.stage"), clean))
                shutil.rmtree(workspace_root / "site/.stage-clean")

            def _cycle(change):
                def _mutate():
                    _compare_with_clean_build()
                    staged.append([])
                    finalized.append([])
                    return change()

                return _mutate

            def _edit_a():
                (docs_root / "a.md").write_text("---\ntitle: A\n---\nA, edited.\n", encoding="utf-8")
                return ((docs_root / "a.md").resolve(),)

            def _retitle_translation():
                (docs_root / "de/guide.md").write_text(
                    "---\ntitle: Handbuch\ntranslationKey: guide\n---\nAnleitung.\n", encoding="utf-8"
                )
                return ((docs_root / "de/guide.md").resolve(),)

            def _add_and_remove():
                (docs_root / "c.md").write_text("---\ntitle: C\n---\nC.\n", encoding="utf-8")
                (docs_root / "b.md").unlink()
                return ((docs_root / "c.md").resolve(), (docs_root / "b.md").resolve())

            def _add_directory():
                (docs_root / "sub").mkdir()
                (docs_root / "sub/d.md").write_text("---\ntitle: D\n---\nD.\n", encoding="utf-8")
                return ((docs_root / "sub").resolve(),)

            def _move_publication():
                catalog["components"][1]["publication"]["pathSegment"] = "operator"
                catalog_path.write_text(yaml.safe_dump(catalog), encoding="utf-8")
                return (catalog_path.resolve(),)

            changes = (_edit_a, _retitle_translation, _add_and_remove, _add_directory, _move_publication)
            responses: list[tuple[bool, object]] = []
            for change in changes:
                responses.extend([(True, _cycle(change)), (False, ())])
            responses[-1] = (False, None)
            with (
                unittest.mock.patch.object(component, "_SETTLED_NS", -1),
                unittest.mock.patch.object(component, "stage_authored_page", side_effect=_recording_stage),
                unittest.mock.patch.object(aggregates, "finalize_staged_page", side_effect=_recording_finalize),
            ):
                watch_snapshot = _run_watch_then_snapshot(workspace_root=workspace_root, responses=responses)
            shutil.rmtree(workspace_root / "site/.stage-clean", ignore_errors=True)
            build_exit_code, build_snapshot = _run_clean_build_snapshot(workspace_root)

        self.assertEqual(build_exit_code, 0)
        self.assertEqual(watch_snapshot, build_snapshot)
        for index, (watched, clean) in enumerate(snapshots):
            self.assertEqual(watched, clean, f"after cycle {index}")
        operator_pages = {"a.md", "b.md", "guide.md", "de/guide.md", "index.md"}
        self.assertTrue(operator_pages <= set(staged[0]))
        self.assertEqual(staged[1:4], [["a.md"], ["de/guide.md"], ["c.md"]])
        # The English page's translation links changed with the German title.
        self.assertEqual(sorted(finalized[2]), ["guide.md", "guide.md"])
        self.assertEqual(finalized[1], ["a.md"])
        # A changed directory stages every page of the unit, and so does a
        # changed staging context.
        unit_pages = {"a.md", "c.md", "guide.md", "de/guide.md", "index.md", "sub/d.md"}
        self.assertTrue(unit_pages <= set(staged[4]))
        self.assertTrue(unit_pages <= set(staged[5]))

    def test_edit_cycles_scan_only_reported_page_files(self) -> None:
        from buildish_site_pipeline.evaluation import page_scan

        walked_per_scan: list[list[Path]] = []
        original_walk = page_scan._scan_page_root  # noqa: SLF001
        original_validate = page_scan.validate_page_scan

        def _recording_validate(*args, **kwargs):
            walked_per_scan.append([])
            scanned_per_scan.append([])
            return original_validate(*args, **kwargs)

        def _recording_walk(**kwargs):
            walked_per_scan[-1].append(kwargs["context"].root)
            return original_walk(**kwargs)

        scanned_per_scan: list[list[Path]] = []
        original_scan_file = page_scan._scan_page_file  # noqa: SLF001

        def _recording_scan_file(**kwargs):
            scanned_per_scan[-1].append(kwargs["entry"])
            return original_scan_file(**kwargs)

        with _workspace(with_content_file=True, topology="grouped_large") as workspace_root:
            watched_file = workspace_root / "components/operator/docs/index.md"

            def _edit(text):
                def _mutate():
                    watched_file.write_text(text, encoding="utf-8")
                    return (watched_file.resolve(),)

                return _mutate

            from buildish_site_pipeline.evaluation import phases

            with (
                unittest.mock.patch.object(page_scan, "_scan_page_root", side_effect=_recording_walk),
                unittest.mock.patch.object(page_scan, "_scan_page_file", side_effect=_recording_scan_file),
                unittest.mock.patch.object(phases, "validate_page_scan", side_effect=_recording_validate),
            ):
                watch_snapshot = _run_watch_then_snapshot(
                    workspace_root=workspace_root,
                    responses=[
                        (True, _edit("first edit\n")),
                        (False, ()),
                        (True, _edit("second edit\n")),
                        (False, None),
                    ],
                )
            build_exit_code, build_snapshot = _run_clean_build_snapshot(workspace_root)
            edited_file = watched_file.resolve()

        self.assertEqual(build_exit_code, 0)
        self.assertEqual(watch_snapshot, build_snapshot)
        self.assertGreater(len(walked_per_scan[0]), 1)
        self.assertEqual(walked_per_scan[-2:], [[], []])
        for scanned in scanned_per_scan[-2:]:
            self.assertEqual([path.resolve() for path in scanned], [edited_file])

    def test_watch_freezes_the_heap_between_cycles_and_unfreezes_on_return(self) -> None:
        import gc

        from buildish_site_pipeline.commands import watch

        frozen_after_settling: list[int] = []
        original_settle = watch._settle_heap  # noqa: SLF001

        def _recording_settle():
            original_settle()
            frozen_after_settling.append(gc.get_freeze_count())

        with _workspace(with_content_file=True) as workspace_root:
            watched_file = workspace_root / "components/runtime/docs/index.md"

            def _edit():
                watched_file.write_text("edited\n", encoding="utf-8")
                return (watched_file,)

            with unittest.mock.patch.object(watch, "_settle_heap", side_effect=_recording_settle):
                _run_watch_then_snapshot(
                    workspace_root=workspace_root,
                    responses=[(True, _edit), (False, None)],
                )

        # After the ready cycle, any startup re-run, and the edit cycle.
        self.assertGreaterEqual(len(frozen_after_settling), 2)
        self.assertTrue(all(count > 0 for count in frozen_after_settling))
        self.assertEqual(gc.get_freeze_count(), 0)

    def test_provider_snapshot_edit_matches_fresh_clean_build(self) -> None:
        with _workspace(with_content_file=True) as workspace_root:
            _expand_workspace_for_multiple_owned_units(workspace_root)
            provider_snapshot_path = workspace_root / "site/provider-snapshot.json"

            def _mutate_provider_snapshot():
                document = json.loads(provider_snapshot_path.read_text(encoding="utf-8"))
                document["providers"][0]["fetchedAt"] = "2026-04-04T00:00:00Z"
                provider_snapshot_path.write_text(json.dumps(document) + "\n", encoding="utf-8")
                return (provider_snapshot_path,)

            watch_snapshot = _run_watch_then_snapshot(
                workspace_root=workspace_root,
                responses=[(True, _mutate_provider_snapshot), (False, None)],
            )
            build_exit_code, build_snapshot = _run_clean_build_snapshot(workspace_root)

        self.assertEqual(build_exit_code, 0)
        self.assertEqual(watch_snapshot, build_snapshot)

    def test_catalog_mount_path_edit_matches_fresh_clean_build(self) -> None:
        with _workspace(with_content_file=True) as workspace_root:
            _expand_workspace_for_multiple_owned_units(workspace_root)
            catalog_path = workspace_root / "site/catalog.yaml"

            def _mutate_catalog_mount_path():
                catalog_text = catalog_path.read_text(encoding="utf-8")
                catalog_path.write_text(catalog_text.replace("mountPath: /spark/", "mountPath: /spark-docs/"), encoding="utf-8")
                return (catalog_path,)

            watch_snapshot = _run_watch_then_snapshot(
                workspace_root=workspace_root,
                responses=[(True, _mutate_catalog_mount_path), (False, None)],
            )
            build_exit_code, build_snapshot = _run_clean_build_snapshot(workspace_root)

        self.assertEqual(build_exit_code, 0)
        self.assertEqual(watch_snapshot, build_snapshot)

    def test_catalog_alias_route_edit_matches_fresh_clean_build(self) -> None:
        with _workspace(with_content_file=True) as workspace_root:
            _expand_workspace_for_multiple_owned_units(workspace_root)
            catalog_path = workspace_root / "site/catalog.yaml"

            def _mutate_catalog_alias_route():
                return _rewrite_catalog(
                    catalog_path,
                    replacements=(
                        (
                            "    publication:\n      mountPath: /spark/\n",
                            "    publication:\n      mountPath: /spark/\n      aliases:\n        - path: /spark/development/docs/\n",
                        ),
                    ),
                )

            watch_snapshot = _run_watch_then_snapshot(
                workspace_root=workspace_root,
                responses=[(True, _mutate_catalog_alias_route), (False, None)],
            )
            build_exit_code, build_snapshot = _run_clean_build_snapshot(workspace_root)

        self.assertEqual(build_exit_code, 0)
        self.assertEqual(watch_snapshot, build_snapshot)

    def test_catalog_redirect_edit_matches_fresh_clean_build(self) -> None:
        with _workspace(with_content_file=True) as workspace_root:
            _expand_workspace_for_multiple_owned_units(workspace_root)
            catalog_path = workspace_root / "site/catalog.yaml"

            def _mutate_catalog_redirect():
                return _rewrite_catalog(
                    catalog_path,
                    replacements=(
                        (
                            "    publication:\n      mountPath: /spark/\n",
                            "    publication:\n      mountPath: /spark/\n      redirects:\n        - fromPath: /spark/development/docs/\n          target: route:/spark/\n",
                        ),
                    ),
                )

            watch_snapshot = _run_watch_then_snapshot(
                workspace_root=workspace_root,
                responses=[(True, _mutate_catalog_redirect), (False, None)],
            )
            build_exit_code, build_snapshot = _run_clean_build_snapshot(workspace_root)

        self.assertEqual(build_exit_code, 0)
        self.assertEqual(watch_snapshot, build_snapshot)

    def test_catalog_canonical_path_edit_matches_fresh_clean_build(self) -> None:
        with _workspace(with_content_file=True) as workspace_root:
            _expand_workspace_for_multiple_owned_units(workspace_root)
            catalog_path = workspace_root / "site/catalog.yaml"

            def _mutate_catalog_canonical_path():
                return _rewrite_catalog(
                    catalog_path,
                    replacements=(
                        (
                            "    publication:\n      mountPath: /spark/\n",
                            "    publication:\n      mountPath: /spark/\n      canonicalPath: /spark/development/\n",
                        ),
                    ),
                )

            watch_snapshot = _run_watch_then_snapshot(
                workspace_root=workspace_root,
                responses=[(True, _mutate_catalog_canonical_path), (False, None)],
            )
            build_exit_code, build_snapshot = _run_clean_build_snapshot(workspace_root)

        self.assertEqual(build_exit_code, 0)
        self.assertEqual(watch_snapshot, build_snapshot)

    def test_catalog_origin_edit_matches_fresh_clean_build(self) -> None:
        with _workspace(with_content_file=True) as workspace_root:
            _expand_workspace_for_multiple_owned_units(workspace_root)
            catalog_path = workspace_root / "site/catalog.yaml"

            def _mutate_catalog_origin():
                return _rewrite_catalog(
                    catalog_path,
                    replacements=(
                        (
                            "origins:\n  docs:\n    baseUrl: https://docs.example.org\n",
                            "origins:\n  docs:\n    baseUrl: https://docs.example.org\n  archive:\n    baseUrl: https://archive.example.org\n",
                        ),
                        (
                            "    publication:\n      mountPath: /spark/\n",
                            "    publication:\n      origin: archive\n      mountPath: /spark/\n",
                        ),
                    ),
                )

            watch_snapshot = _run_watch_then_snapshot(
                workspace_root=workspace_root,
                responses=[(True, _mutate_catalog_origin), (False, None)],
            )
            build_exit_code, build_snapshot = _run_clean_build_snapshot(workspace_root)

        self.assertEqual(build_exit_code, 0)
        self.assertEqual(watch_snapshot, build_snapshot)

    def test_catalog_trust_class_edit_matches_fresh_clean_build(self) -> None:
        with _workspace(with_content_file=True) as workspace_root:
            _expand_workspace_for_multiple_owned_units(workspace_root)
            catalog_path = workspace_root / "site/catalog.yaml"
            _install_artifact_mount(catalog_path)
            (workspace_root / "generated/api").mkdir(parents=True, exist_ok=True)
            (workspace_root / "generated/api/index.json").write_text("{}\n", encoding="utf-8")

            def _mutate_catalog_trust_class():
                return _rewrite_catalog(
                    catalog_path,
                    replacements=(("trustClass: passive", "trustClass: active"),),
                )

            watch_snapshot = _run_watch_then_snapshot(
                workspace_root=workspace_root,
                responses=[(True, _mutate_catalog_trust_class), (False, None)],
            )
            build_exit_code, build_snapshot = _run_clean_build_snapshot(workspace_root)

        self.assertEqual(build_exit_code, 0)
        self.assertEqual(watch_snapshot, build_snapshot)

    def test_latest_candidate_selection_stays_consistent_across_planning_build_and_watch(
        self,
    ) -> None:
        with _workspace(
            with_content_file=True, topology="rich_lifecycle"
        ) as workspace_root:
            loaded_inputs = load_workspace_inputs(workspace_root)
            planning = evaluate_planning(
                target=PlanningTarget.BUILD,
                catalog=loaded_inputs.catalog,
                provider_snapshot=loaded_inputs.provider_snapshot,
                workspace_root=workspace_root,
                component_documents=loaded_inputs.component_documents,
                snapshot_inputs=loaded_inputs.snapshot_inputs,
                stage_root=workspace_root / "site/.stage",
                work_root=workspace_root / ".buildish/work",
            )

            self.assertEqual(
                _selected_context_summary(planning.selected_versions),
                {
                    (RecordKind.DEVELOPMENT, None, None),
                    (RecordKind.LINE_HEAD, None, "4.0"),
                    (RecordKind.LINE_HEAD, None, "4.1"),
                    (RecordKind.RELEASED, "4.0.2", "4.0"),
                    (RecordKind.RELEASED, "4.1.0", "4.1"),
                    (RecordKind.CANDIDATE, "4.2.0-rc2", None),
                },
            )

            evaluation = run_evaluation(
                request=EvaluationRequest(mode=EvaluationMode.BUILD),
                planning=planning,
            )

            self.assertTrue(evaluation.stage_gate.allowed)
            self.assertIsNotNone(evaluation.build_plan)
            self.assertEqual(
                _selected_context_summary(evaluation.build_plan.selected_versions),
                _selected_context_summary(planning.selected_versions),
            )

            build_exit_code, _build_snapshot = _run_clean_build_snapshot(workspace_root)
            watch_snapshot = _run_watch_then_snapshot(
                workspace_root=workspace_root,
                responses=[(True, None)],
            )
            clean_stage_root = workspace_root / "site/.stage-clean"
            watch_stage_root = workspace_root / "site/.stage"
            clean_route_paths = _route_path_by_target_id(clean_stage_root)
            clean_candidate_versions = _candidate_versions(clean_stage_root)
            clean_snapshot = _stage_snapshot_without_manifest(clean_stage_root)
            watch_route_paths = _route_path_by_target_id(watch_stage_root)
            watch_candidate_versions = _candidate_versions(watch_stage_root)

        self.assertEqual(build_exit_code, 0)
        self.assertEqual(
            clean_route_paths["candidate:spark:runtime:4.2.0-rc2"],
            "/spark/development/candidates/4.2.0-rc2/",
        )
        self.assertNotIn(
            "candidate:spark:runtime:4.2.0-rc1",
            clean_route_paths,
        )
        self.assertEqual(clean_candidate_versions, ["4.2.0-rc2"])
        self.assertEqual(
            watch_route_paths["candidate:spark:runtime:4.2.0-rc2"],
            "/spark/development/candidates/4.2.0-rc2/",
        )
        self.assertNotIn(
            "candidate:spark:runtime:4.2.0-rc1",
            watch_route_paths,
        )
        self.assertEqual(watch_candidate_versions, ["4.2.0-rc2"])
        self.assertEqual(
            watch_snapshot,
            clean_snapshot,
        )

    def test_release_redirect_resolution_stays_consistent_across_check_build_and_watch(
        self,
    ) -> None:
        with _workspace(with_content_file=True) as workspace_root:
            _expand_workspace_for_multiple_owned_units(workspace_root)
            catalog_path = workspace_root / "site/catalog.yaml"
            _rewrite_catalog(
                catalog_path,
                replacements=(
                    (
                        "    publication:\n      mountPath: /spark/\n",
                        "    publication:\n      mountPath: /spark/\n      redirects:\n        - fromPath: /spark/development/docs/\n          target: release:spark/runtime@4.0.0\n          reason: Current docs live on the latest release route.\n",
                    ),
                ),
            )

            check_exit_code, check_report = _run_check_json_report(workspace_root)
            build_exit_code, clean_snapshot = _run_clean_build_snapshot(workspace_root)
            watch_snapshot = _run_watch_then_snapshot(
                workspace_root=workspace_root,
                responses=[(True, None)],
            )
            clean_stage_root = workspace_root / "site/.stage-clean"
            watch_stage_root = workspace_root / "site/.stage"
            clean_redirects = _redirect_entry_by_source(clean_stage_root)
            watch_redirects = _redirect_entry_by_source(watch_stage_root)

        self.assertEqual(check_exit_code, 0)
        self.assertTrue(check_report["summary"]["passed"])
        self.assertFalse(
            any(diagnostic["code"].startswith("redirect-") for diagnostic in check_report["diagnostics"])
        )
        self.assertEqual(build_exit_code, 0)
        self.assertEqual(
            clean_redirects["https://docs.example.org/spark/development/docs/"]["toUrl"],
            "https://docs.example.org/spark/releases/4.0.0/",
        )
        self.assertEqual(
            clean_redirects["https://docs.example.org/spark/development/docs/"]["reason"],
            "Current docs live on the latest release route.",
        )
        self.assertEqual(
            watch_redirects["https://docs.example.org/spark/development/docs/"]["toUrl"],
            "https://docs.example.org/spark/releases/4.0.0/",
        )
        self.assertEqual(
            watch_redirects["https://docs.example.org/spark/development/docs/"]["reason"],
            "Current docs live on the latest release route.",
        )
        self.assertEqual(watch_snapshot, clean_snapshot)

    def test_noisy_watch_event_burst_matches_fresh_clean_build(self) -> None:
        with _workspace(with_content_file=True) as workspace_root:
            _expand_workspace_for_multiple_owned_units(workspace_root)
            watched_file = workspace_root / "components/runtime/docs/releases/4.0.0/index.md"

            def _mutate_component_page() -> None:
                watched_file.write_text("hello from noisy watch burst\n", encoding="utf-8")

            watch_snapshot = _run_watch_then_snapshot_from_raw_batches(
                workspace_root=workspace_root,
                before_first_batch=_mutate_component_page,
                raw_batches=(
                    {(None, str(watched_file))},
                    {(None, str(watched_file.parent))},
                    {(None, str(watched_file.parent.parent)), (None, str(watched_file))},
                    set(),
                ),
            )
            build_exit_code, build_snapshot = _run_clean_build_snapshot(workspace_root)

        self.assertEqual(build_exit_code, 0)
        self.assertEqual(watch_snapshot, build_snapshot)

    def test_renderer_probe_stays_consistent_during_noisy_watch_burst(self) -> None:
        with _workspace(with_content_file=True) as workspace_root:
            _expand_workspace_for_multiple_owned_units(workspace_root)
            stage_root = workspace_root / "site/.stage"
            watched_file = workspace_root / "components/runtime/docs/releases/4.0.0/index.md"
            release_page = stage_root / "content/spark/releases/4.0.0/index.md"
            failures: list[str] = []
            stop_event = threading.Event()
            raw_batches = (
                {(None, str(watched_file))},
                {(None, str(watched_file.parent))},
                {(None, str(watched_file.parent.parent)), (None, str(watched_file))},
                set(),
            )

            class _MutatingRawEventBatches:
                def __init__(self) -> None:
                    self._batch_index = 0

                def __iter__(self):
                    return self

                def __next__(self):
                    if self._batch_index >= len(raw_batches):
                        raise StopIteration
                    watched_file.write_text(f"renderer burst {self._batch_index}\n", encoding="utf-8")
                    batch = raw_batches[self._batch_index]
                    self._batch_index += 1
                    return batch

            def _manifest_changed(manifest_path, manifest_text: str) -> bool:
                try:
                    return manifest_path.read_text(encoding="utf-8") != manifest_text
                except FileNotFoundError:
                    return True

            def _probe() -> None:
                while not stop_event.is_set():
                    manifest_path = stage_root / "manifest.json"
                    if not manifest_path.exists():
                        continue
                    try:
                        manifest_text = manifest_path.read_text(encoding="utf-8")
                        manifest = json.loads(manifest_text)
                        for relative_path in manifest.get("dataFiles", {}).values():
                            if relative_path is None:
                                continue
                            if not (stage_root / relative_path).is_file():
                                if _manifest_changed(manifest_path, manifest_text):
                                    break
                                failures.append(f"missing data file: {relative_path}")
                                stop_event.set()
                                return
                        if not release_page.is_file():
                            if _manifest_changed(manifest_path, manifest_text):
                                continue
                            failures.append(str(release_page.relative_to(stage_root)))
                            stop_event.set()
                            return
                        release_page.read_text(encoding="utf-8")
                    except FileNotFoundError:
                        continue

            probe_thread = threading.Thread(target=_probe)
            probe_thread.start()
            try:
                with _cwd(workspace_root), unittest.mock.patch(
                    "buildish_site_pipeline.commands.watch_events.watch",
                    return_value=_MutatingRawEventBatches(),
                ):
                    exit_code = _run(argv=["watch"], stdout=io.StringIO(), stderr=io.StringIO())
            finally:
                stop_event.set()
                probe_thread.join(timeout=5)

        self.assertEqual(exit_code, 0)
        self.assertEqual(failures, [])


def _run_watch_then_snapshot(*, workspace_root, responses: list[tuple[bool, object]]) -> dict[str, object]:
    stdout = io.StringIO()
    stderr = io.StringIO()
    with _cwd(workspace_root), unittest.mock.patch(
        "buildish_site_pipeline.commands.watch._open_watch_event_stream",
        new=_fake_watch_event_stream_factory(responses=responses),
    ):
        exit_code = _run(argv=["watch"], stdout=stdout, stderr=stderr)

    if exit_code != 0:
        raise AssertionError(f"watch exited {exit_code}: {stderr.getvalue()}")
    return _stage_snapshot_without_manifest(workspace_root / "site/.stage")


def _run_watch_then_snapshot_from_raw_batches(
    *,
    workspace_root,
    before_first_batch,
    raw_batches: tuple[set[tuple[object, str]], ...],
) -> dict[str, object]:
    stdout = io.StringIO()
    stderr = io.StringIO()

    class _MutatingRawEventBatches:
        def __init__(self) -> None:
            self._batch_index = 0

        def __iter__(self):
            return self

        def __next__(self):
            if self._batch_index == 0:
                before_first_batch()
            if self._batch_index >= len(raw_batches):
                raise StopIteration
            batch = raw_batches[self._batch_index]
            self._batch_index += 1
            return batch

    with _cwd(workspace_root), unittest.mock.patch(
        "buildish_site_pipeline.commands.watch_events.watch",
        return_value=_MutatingRawEventBatches(),
    ):
        exit_code = _run(argv=["watch"], stdout=stdout, stderr=stderr)

    if exit_code != 0:
        raise AssertionError(f"watch exited {exit_code}: {stderr.getvalue()}")
    return _stage_snapshot_without_manifest(workspace_root / "site/.stage")


def _run_check_json_report(workspace_root) -> tuple[int, dict[str, object]]:
    stdout = io.StringIO()
    stderr = io.StringIO()
    with _cwd(workspace_root):
        exit_code = _run(
            argv=["check", "--report-format", "json", "--report-schema-version", "1"],
            stdout=stdout,
            stderr=stderr,
        )

    if stderr.getvalue() != "":
        raise AssertionError(f"check wrote unexpected stderr: {stderr.getvalue()}")
    return exit_code, json.loads(stdout.getvalue())


def _run_clean_build_snapshot(workspace_root) -> tuple[int, dict[str, object]]:
    clean_stage_root = workspace_root / "site/.stage-clean"
    loaded_inputs = load_workspace_inputs(workspace_root)
    planning = evaluate_planning(
        target=PlanningTarget.BUILD,
        catalog=loaded_inputs.catalog,
        provider_snapshot=loaded_inputs.provider_snapshot,
        workspace_root=workspace_root,
        component_documents=loaded_inputs.component_documents,
        snapshot_inputs=loaded_inputs.snapshot_inputs,
        stage_root=clean_stage_root,
        work_root=workspace_root / ".buildish/clean-work",
    )
    evaluation = run_evaluation(
        request=EvaluationRequest(mode=EvaluationMode.BUILD),
        planning=planning,
    )
    if evaluation.build_plan is None:
        return 3, {}
    materialize_stage_tree(
        stage_root=clean_stage_root,
        build_plan=evaluation.build_plan,
        diagnostics=evaluation.diagnostics,
        provider_snapshot=loaded_inputs.provider_snapshot,
    )
    return 0, _stage_snapshot_without_manifest(clean_stage_root)


def _stage_snapshot_without_manifest(stage_root) -> dict[str, object]:
    snapshot = _stage_snapshot(stage_root)
    snapshot.pop("manifest.json", None)
    return snapshot


def _rewrite_catalog(catalog_path, *, replacements: tuple[tuple[str, str], ...]) -> tuple[object, ...]:
    catalog_text = catalog_path.read_text(encoding="utf-8")
    for source_text, target_text in replacements:
        if source_text not in catalog_text:
            raise AssertionError(f"missing expected catalog text: {source_text!r}")
        catalog_text = catalog_text.replace(source_text, target_text, 1)
    catalog_path.write_text(catalog_text, encoding="utf-8")
    return (catalog_path,)


def _install_artifact_mount(catalog_path) -> None:
    import yaml

    catalog = yaml.safe_load(catalog_path.read_text())
    catalog["components"][0]["artifacts"][0]["mounts"] = [
        {
            "source": "generated/api",
            "mountPath": "/spark/api/",
            "kind": "generatedApi",
            "trustClass": "passive",
        }
    ]
    catalog_path.write_text(yaml.safe_dump(catalog, sort_keys=False))


def _selected_context_summary(selected_versions) -> set[tuple[RecordKind, str | None, str | None]]:
    contexts = (
        selected_versions.contexts
        if hasattr(selected_versions, "contexts")
        else selected_versions
    )
    return {
        (context.kind, context.version, context.release_line)
        for context in contexts
    }


def _route_path_by_target_id(stage_root) -> dict[str, str]:
    items = json.loads((stage_root / "data/routes.json").read_text(encoding="utf-8"))["items"]
    return {entry["targetId"]: entry["path"] for entry in items}


def _candidate_versions(stage_root) -> list[str]:
    items = json.loads((stage_root / "data/candidates.json").read_text(encoding="utf-8"))["items"]
    return [entry["version"] for entry in items]


def _redirect_entry_by_source(stage_root) -> dict[str, dict[str, object]]:
    items = json.loads((stage_root / "data/redirects.json").read_text(encoding="utf-8"))["items"]
    return {entry["fromUrl"]: entry for entry in items}
