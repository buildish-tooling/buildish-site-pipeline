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

"""Direct coverage for localization and page-scan helper modules."""

from __future__ import annotations

import os
import unittest
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import mock

from buildish_site_pipeline.evaluation.collector import DiagnosticCollector
from buildish_site_pipeline.evaluation.localization import validate_localization
from buildish_site_pipeline.build_cache import BuildCache
from buildish_site_pipeline.evaluation import page_scan
from buildish_site_pipeline.evaluation.page_scan_cache import SCAN_LAYER
from buildish_site_pipeline.evaluation.types import EvaluationMemo, InventoryPage
from buildish_site_pipeline.evaluation.page_scan import validate_page_scan
from buildish_site_pipeline.evaluation.types import (
    ExtractedLinkReference,
    PageScanResult,
    ScannedPage,
)
from buildish_site_pipeline.models.enums import (
    MaterializationInputKind,
    MaterializationStatus,
    RouteMode,
)
from buildish_site_pipeline.planning.types import (
    InputReadiness,
    LocalInputIdentity,
    MaterializationStatusReason,
    ResolvedLocalInput,
)


class LocalizationAndPageScanTests(unittest.TestCase):
    def test_validate_localization_reports_invalid_policy_combinations(self) -> None:
        collector = DiagnosticCollector()
        planning = SimpleNamespace(
            site=SimpleNamespace(
                components=(
                    self._component(
                        "spark",
                        default_locale=None,
                        supported_locales=None,
                        fallback_locale=None,
                        route_mode=RouteMode.PREFIX_ALL,
                    ),
                    self._component(
                        "flink",
                        default_locale="en",
                        supported_locales=("de", "fr"),
                        fallback_locale="es",
                        route_mode=RouteMode.NONE,
                    ),
                )
            )
        )

        validate_localization(
            planning=planning,
            page_scan=PageScanResult(pages=()),
            collector=collector,
        )

        self.assertEqual(
            [entry.code for entry in collector.build()],
            [
                "localization-policy-invalid",
                "localization-policy-invalid",
                "localization-policy-invalid",
                "localization-policy-invalid",
            ],
        )

    def test_validate_localization_reports_unresolved_duplicate_and_conflicting_translations(self) -> None:
        collector = DiagnosticCollector()
        planning = SimpleNamespace(
            site=SimpleNamespace(components=(self._component("spark"),))
        )
        page_scan = PageScanResult(
            pages=(
                self._page("guide.md", "guide"),
                self._page("en/guide.md", "guide"),
                self._page("en/guide-copy.md", "guide"),
                self._page("de/guide.md", "handbuch"),
                self._page("fr/uebersicht.md", "guide"),
            )
        )

        validate_localization(
            planning=planning,
            page_scan=page_scan,
            collector=collector,
        )

        self.assertEqual(
            {entry.code for entry in collector.build()},
            {
                "translation-locale-unresolved",
                "translation-locale-duplicate",
                "translation-linkage-conflict",
                "translation-route-inconsistent",
            },
        )

    def test_validate_localization_ignores_non_prefixed_components_and_incomplete_page_records(self) -> None:
        collector = DiagnosticCollector()
        planning = SimpleNamespace(
            site=SimpleNamespace(
                components=(
                    self._component("spark", route_mode=RouteMode.NONE),
                    self._component("flink"),
                )
            )
        )
        page_scan = PageScanResult(
            pages=(
                self._page("guide.md", "guide", component_slug="spark"),
                self._page("en/guide.md", "guide", component_slug=None),
                self._page("en/guide.md", "guide", artifact_key=None),
            )
        )

        validate_localization(
            planning=planning,
            page_scan=page_scan,
            collector=collector,
        )

        self.assertEqual(collector.build(), ())

    def test_validate_page_scan_scans_only_present_page_inputs(self) -> None:
        with TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            docs_root = root / "docs"
            docs_root.mkdir()
            (docs_root / "Guide.MDX").write_text("body\n", encoding="utf-8")
            (docs_root / "Install.adoc").write_text(
                "---\ntranslationKey: install\n---\n= Install\n",
                encoding="utf-8",
            )
            (docs_root / "Reference.asciidoc").write_text("= Reference\n", encoding="utf-8")
            (docs_root / "ignored.txt").write_text("body\n", encoding="utf-8")
            assets_root = root / "assets"
            assets_root.mkdir()
            (assets_root / "asset.md").write_text("body\n", encoding="utf-8")

            scanned = validate_page_scan(
                self._planning(
                    self._local_input(docs_root),
                    self._local_input(
                        assets_root,
                        input_kind=MaterializationInputKind.SITE_ASSETS,
                    ),
                    self._local_input(
                        root / "missing",
                        readiness=InputReadiness(
                            status=MaterializationStatus.MISSING,
                            reason=MaterializationStatusReason.PATH_MISSING,
                        ),
                    ),
                ),
                DiagnosticCollector(),
            )

        self.assertEqual(
            [(page.relative_path, page.translation_key) for page in scanned.pages],
            [
                ("Guide.MDX", None),
                ("Install.adoc", "install"),
                ("Reference.asciidoc", None),
            ],
        )
        self.assertEqual(scanned.pages[0].routed_relative_path, "Guide.MDX")
        self.assertEqual(scanned.pages[0].base_public_path, "/")
        self.assertEqual(scanned.pages[0].extracted_links, ())

    def test_validate_page_scan_preserves_source_line_offsets_for_extracted_links(self) -> None:
        collector = DiagnosticCollector()
        with TemporaryDirectory() as temp_dir:
            docs_root = Path(temp_dir) / "docs"
            docs_root.mkdir()
            (docs_root / "guide.md").write_text(
                "---\ntitle: Guide\n---\n[Guide](guide/)\n",
                encoding="utf-8",
            )

            scanned = validate_page_scan(
                self._planning(self._local_input(docs_root)),
                collector,
            )

        self.assertEqual(collector.build(), ())
        self.assertEqual(
            scanned.pages[0].extracted_links,
            (
                ExtractedLinkReference(
                    href="guide/",
                    occurrence_index=0,
                    source_line=4,
                    source_column=9,
                    approximate_line_column=False,
                ),
            ),
        )

    def test_validate_page_scan_reports_root_escape_and_read_failures(self) -> None:
        collector = DiagnosticCollector()
        with TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            docs_root = root / "docs"
            docs_root.mkdir()
            outside = root / "outside.md"
            outside.write_text("outside\n", encoding="utf-8")
            (docs_root / "escape.md").symlink_to(outside)
            (docs_root / "broken.md").write_bytes(b"\xff")

            scanned = validate_page_scan(
                self._planning(self._local_input(docs_root)),
                collector,
            )

        self.assertEqual(tuple(page.relative_path for page in scanned.pages), ("broken.md",))
        self.assertEqual(
            {entry.code for entry in collector.build()},
            {"page-path-outside-root", "page-read-failed"},
        )

    def test_validate_page_scan_reports_front_matter_failures_and_reserved_namespace(self) -> None:
        collector = DiagnosticCollector()
        with TemporaryDirectory() as temp_dir:
            docs_root = Path(temp_dir) / "docs"
            docs_root.mkdir()
            (docs_root / "unterminated.md").write_text("---\nkey: value\n", encoding="utf-8")
            (docs_root / "malformed.md").write_text("---\nkey: [\n---\n", encoding="utf-8")
            (docs_root / "reserved.md").write_text("---\npipeline: {}\n---\nbody\n", encoding="utf-8")
            (docs_root / "translation.md").write_text(
                "---\ntranslationKey: []\n---\nbody\n",
                encoding="utf-8",
            )

            scanned = validate_page_scan(
                self._planning(self._local_input(docs_root)),
                collector,
            )

        self.assertEqual(len(scanned.pages), 4)
        self.assertEqual(
            [entry.code for entry in collector.build()],
            [
                "page-front-matter-invalid",
                "page-front-matter-invalid",
                "page-front-matter-invalid",
                "page-reserved-namespace",
            ],
        )
        translation_page = next(page for page in scanned.pages if page.relative_path == "translation.md")
        self.assertIsNone(translation_page.translation_key)

    def test_validate_page_scan_does_not_traverse_directory_symlink_aliases(self) -> None:
        collector = DiagnosticCollector()
        with TemporaryDirectory() as temp_dir:
            docs_root = Path(temp_dir) / "docs"
            docs_root.mkdir()
            real_dir = docs_root / "real"
            real_dir.mkdir()
            (real_dir / "guide.md").write_text("guide\n", encoding="utf-8")
            (docs_root / "alias").symlink_to(real_dir, target_is_directory=True)

            scanned = validate_page_scan(
                self._planning(self._local_input(docs_root)),
                collector,
            )

        self.assertEqual(
            tuple(page.relative_path for page in scanned.pages),
            ("real/guide.md",),
        )
        self.assertEqual(collector.build(), ())

    def test_validate_page_scan_accepts_contained_file_symlinks(self) -> None:
        collector = DiagnosticCollector()
        with TemporaryDirectory() as temp_dir:
            docs_root = Path(temp_dir) / "docs"
            docs_root.mkdir()
            target = docs_root / "guide.md"
            target.write_text("guide\n", encoding="utf-8")
            (docs_root / "alias.md").symlink_to(target)

            scanned = validate_page_scan(
                self._planning(self._local_input(docs_root)),
                collector,
            )

        self.assertEqual(
            tuple(page.relative_path for page in scanned.pages),
            ("alias.md", "guide.md"),
        )
        self.assertEqual(collector.build(), ())

    def test_validate_page_scan_reports_directory_scan_failures(self) -> None:
        collector = DiagnosticCollector()
        with TemporaryDirectory() as temp_dir:
            docs_root = Path(temp_dir) / "docs"
            docs_root.mkdir()
            original_scandir = os.scandir

            def _scandir(path):
                if Path(path) == docs_root:
                    raise OSError("permission denied")
                return original_scandir(path)

            with mock.patch.object(page_scan.os, "scandir", side_effect=_scandir):
                scanned = validate_page_scan(
                    self._planning(self._local_input(docs_root)),
                    collector,
                )

        self.assertEqual(scanned.pages, ())
        self.assertEqual([entry.code for entry in collector.build()], ["page-read-failed"])

    def test_validate_page_scan_memo_reuses_settled_unchanged_pages(self) -> None:
        with TemporaryDirectory() as temp_dir:
            docs_root = Path(temp_dir) / "docs"
            docs_root.mkdir()
            (docs_root / "a.md").write_text("[a](../b/)\n", encoding="utf-8")
            (docs_root / "b.md").write_text("[b](../a/)\n", encoding="utf-8")
            planning = self._planning(self._local_input(docs_root))
            memo = EvaluationMemo()
            cache_root = Path(temp_dir) / "cache"
            read_names: list[str] = []
            original_read_text = Path.read_text

            def counting_read_text(path, *args, **kwargs):
                if path.parent == docs_root:
                    read_names.append(path.name)
                return original_read_text(path, *args, **kwargs)

            scanned_pages: list[tuple[InventoryPage, ...]] = []

            def scan(scan_planning=planning) -> tuple[tuple[str, ...], ...]:
                # Each scan opens and completely saves its own cache, as a cycle does.
                read_names.clear()
                cache = BuildCache(cache_root)
                with mock.patch.object(Path, "read_text", counting_read_text):
                    scanned = validate_page_scan(scan_planning, DiagnosticCollector(), build_cache=cache, memo=memo)
                cache.save()
                scanned_pages.append(scanned.pages)
                return tuple(tuple(link.href for link in page.extracted_links) for page in scanned.pages)

            # Files changed within the settling time are read again.
            self.assertEqual(scan(), (("../b/",), ("../a/",)))
            self.assertEqual(memo.page_scans, {})
            with mock.patch.object(page_scan, "_SETTLED_NS", 0):
                self.assertEqual(scan(), (("../b/",), ("../a/",)))
                self.assertEqual(sorted(read_names), ["a.md", "b.md"])
                self.assertEqual(len(memo.page_scans), 2)

                self.assertEqual(scan(), (("../b/",), ("../a/",)))
                self.assertEqual(read_names, [])
                # Unchanged files in an unchanged root context are the same pages.
                for before, after in zip(scanned_pages[-2], scanned_pages[-1], strict=True):
                    self.assertIs(after, before)

                # Another context rebuilds the pages from the remembered records.
                candidate = self._planning(
                    self._local_input(docs_root, input_kind=MaterializationInputKind.CANDIDATE)
                )
                scan(candidate)
                self.assertEqual(read_names, [])
                self.assertNotEqual(scanned_pages[-1][0].input_id, scanned_pages[-2][0].input_id)
                scan(candidate)
                for before, after in zip(scanned_pages[-2], scanned_pages[-1], strict=True):
                    self.assertIs(after, before)
                scan()

                (docs_root / "b.md").write_text("[c](../c/)\n", encoding="utf-8")
                self.assertEqual(scan(), (("../b/",), ("../c/",)))
                self.assertEqual(read_names, ["b.md"])

            # Reused records keep their cache entries in a complete save.
            reloaded = BuildCache(cache_root)
            for remembered in memo.page_scans.values():
                self.assertIsNotNone(reloaded.get("spark", SCAN_LAYER, remembered.cache_key))

    def test_validate_page_scan_reuses_roots_no_reported_change_touched(self) -> None:
        with TemporaryDirectory() as temp_dir:
            base = Path(temp_dir)
            development = base / "development"
            candidate = base / "candidate"
            development.mkdir()
            candidate.mkdir()
            (development / "a.md").write_text("[a](../b/)\n", encoding="utf-8")
            (candidate / "b.md").write_text("---\n- not a mapping\n---\nbody\n", encoding="utf-8")
            planning = self._planning(
                self._local_input(development),
                self._local_input(candidate, input_kind=MaterializationInputKind.CANDIDATE),
            )
            memo = EvaluationMemo()
            walked: list[str] = []
            original_walk = page_scan._scan_page_root  # noqa: SLF001

            def recording_walk(**kwargs):
                walked.append(kwargs["context"].root.name)
                return original_walk(**kwargs)

            def scan() -> tuple[tuple[str, ...], tuple[str, ...]]:
                walked.clear()
                collector = DiagnosticCollector()
                with mock.patch.object(page_scan, "_scan_page_root", side_effect=recording_walk):
                    scanned = validate_page_scan(planning, collector, memo=memo)
                return (
                    tuple(page.relative_path for page in scanned.pages),
                    tuple(entry.code for entry in collector.build()),
                )

            first = scan()
            self.assertEqual(sorted(walked), ["candidate", "development"])
            self.assertEqual(first, (("a.md", "b.md"), ("page-front-matter-invalid",)))

            def fresh_scan() -> tuple[tuple[str, ...], tuple[str, ...]]:
                collector = DiagnosticCollector()
                scanned = validate_page_scan(planning, collector)
                return (
                    tuple(page.relative_path for page in scanned.pages),
                    tuple(entry.code for entry in collector.build()),
                )

            # A root whose reported changes are files scans just those files;
            # no root is walked, and the result equals a walk's.
            (development / "c.md").write_text("c\n", encoding="utf-8")
            memo.observe_changes((base,), (development / "c.md",))
            self.assertEqual(scan(), (("a.md", "c.md", "b.md"), ("page-front-matter-invalid",)))
            self.assertEqual(walked, [])
            (development / "a.md").write_text("---\n- not a mapping\n---\n", encoding="utf-8")
            (development / "c.md").unlink()
            (development / "image.png").write_bytes(b"png")
            memo.observe_changes(
                (base,), (development / "a.md", development / "c.md", development / "image.png")
            )
            self.assertEqual(scan(), fresh_scan())
            self.assertEqual(scan()[1], ("page-front-matter-invalid", "page-front-matter-invalid"))
            self.assertEqual(walked, [])
            (development / "a.md").write_text("[a](../b/)\n", encoding="utf-8")
            memo.observe_changes((base,), (development / "a.md",))
            self.assertEqual(scan(), (("a.md", "b.md"), ("page-front-matter-invalid",)))
            self.assertEqual(walked, [])

            # A directory, a removed directory of pages, or a symlink is walked.
            (development / "nested").mkdir()
            (development / "nested" / "d.md").write_text("d\n", encoding="utf-8")
            memo.observe_changes((base,), (development / "nested",))
            self.assertEqual(scan(), fresh_scan())
            self.assertEqual(walked, ["development"])
            (development / "nested" / "d.md").unlink()
            (development / "nested").rmdir()
            memo.observe_changes((base,), (development / "nested",))
            self.assertEqual(scan(), fresh_scan())
            self.assertEqual(walked, ["development"])
            (development / "e.md").symlink_to(development / "a.md")
            memo.observe_changes((base,), (development / "e.md",))
            self.assertEqual(scan(), fresh_scan())
            self.assertEqual(walked, ["development"])
            # A root whose walk met a symlink is walked for any change.
            memo.observe_changes((base,), (development / "a.md",))
            scan()
            self.assertEqual(walked, ["development"])
            (development / "e.md").unlink()
            memo.observe_changes((base,), (development / "e.md",))
            scan()
            self.assertEqual(walked, ["development"])

            memo.observe_changes((base,), ())
            self.assertEqual(scan(), (("a.md", "b.md"), ("page-front-matter-invalid",)))
            self.assertEqual(walked, [])

            # A change of an ancestor directory touches every root below it.
            memo.observe_changes((base,), (base,))
            scan()
            self.assertEqual(sorted(walked), ["candidate", "development"])

            # Unknown changes, other watched roots, and an elapsed interval walk every root.
            memo.observe_unknown_changes((base,))
            scan()
            self.assertEqual(sorted(walked), ["candidate", "development"])
            memo.observe_changes((development,), ())
            scan()
            self.assertEqual(sorted(walked), ["candidate", "development"])
            memo.observe_changes((development,), ())
            scan()
            # Only the root below the watched root is reused.
            self.assertEqual(walked, ["candidate"])
            with mock.patch.object(page_scan, "_FULL_SCAN_INTERVAL_NS", 0):
                memo.observe_changes((development,), ())
                scan()
            self.assertEqual(sorted(walked), ["candidate", "development"])

    def test_evaluation_memo_tracks_whether_reported_changes_are_complete(self) -> None:
        with TemporaryDirectory() as temp_dir:
            first, second = Path(temp_dir) / "first", Path(temp_dir) / "second"
            memo = EvaluationMemo()
            memo.changes_known = True

            # The first report sets the roots reports cover.
            memo.observe_changes((first,), (first / "a.md",))
            self.assertTrue(memo.changes_known)
            self.assertEqual(memo.changed_paths, [str(first / "a.md")])

            # Reports under other roots cannot vouch for the earlier ones.
            memo.observe_changes((second,), (second / "b.md",))
            self.assertFalse(memo.changes_known)
            self.assertEqual(memo.changed_paths, [str(second / "b.md")])

            memo.changes_known = True
            memo.observe_unknown_changes((first,))
            self.assertFalse(memo.changes_known)
            self.assertEqual(memo.changed_paths, [])

            # A full scan's caller can move the roots without losing what is known.
            memo.changes_known = True
            memo.expect_reports_below((second,))
            memo.observe_changes((second,), ())
            self.assertTrue(memo.changes_known)

    def test_validate_page_scan_accepts_empty_front_matter_blocks(self) -> None:
        collector = DiagnosticCollector()
        with TemporaryDirectory() as temp_dir:
            docs_root = Path(temp_dir) / "docs"
            docs_root.mkdir()
            (docs_root / "empty.md").write_text("---\n\n---\nbody\n", encoding="utf-8")

            scanned = validate_page_scan(
                self._planning(self._local_input(docs_root)),
                collector,
            )

        self.assertEqual(tuple(page.relative_path for page in scanned.pages), ("empty.md",))
        self.assertEqual(collector.build(), ())

    def test_validate_page_scan_includes_component_pages_roots_in_shared_inventory(self) -> None:
        collector = DiagnosticCollector()
        with TemporaryDirectory() as temp_dir:
            pages_root = Path(temp_dir) / "pages"
            pages_root.mkdir()
            (pages_root / "guide.md").write_text("guide body\n", encoding="utf-8")

            scanned = validate_page_scan(
                self._planning(
                    components=(
                        self._component("spark", pages_root=pages_root, component_path="/spark"),
                    )
                ),
                collector,
            )

        self.assertEqual(len(scanned.pages), 1)
        self.assertEqual(scanned.pages[0].input_id, "componentPages:spark")
        self.assertEqual(scanned.pages[0].base_public_path, "/spark")
        self.assertEqual(scanned.pages[0].extracted_links, ())

    def test_validate_page_scan_stops_after_limit_plus_one_entries(self) -> None:
        collector = DiagnosticCollector()
        with TemporaryDirectory() as temp_dir:
            docs_root = Path(temp_dir) / "docs"
            docs_root.mkdir()
            first_page = docs_root / "first.md"
            second_page = docs_root / "second.md"
            first_page.write_text("first\n", encoding="utf-8")
            second_page.write_text("second\n", encoding="utf-8")
            original_scandir = os.scandir
            with original_scandir(docs_root) as scanned_entries:
                entries_by_name = {entry.name: entry for entry in scanned_entries}
            yielded_entries: list[Path] = []

            @contextmanager
            def _scandir(path):
                if Path(path) != docs_root:
                    with original_scandir(path) as entries:
                        yield entries
                    return

                def _adversarial_entries():
                    for page in (first_page, second_page):
                        yielded_entries.append(page)
                        yield entries_by_name[page.name]
                    raise AssertionError("page discovery continued after limit plus one")

                yield _adversarial_entries()

            with (
                mock.patch(
                    "buildish_site_pipeline.evaluation.limits._CONTENT_INDEX_LIMIT",
                    1,
                ),
                mock.patch.object(page_scan.os, "scandir", side_effect=_scandir),
            ):
                scanned = validate_page_scan(
                    self._planning(self._local_input(docs_root)),
                    collector,
                )

        self.assertFalse(scanned.complete)
        self.assertEqual(len(scanned.pages), 2)
        self.assertEqual(yielded_entries, [first_page, second_page])
        self.assertEqual(collector.build(), ())

    def test_validate_page_scan_orders_accepted_inventory_across_batches(self) -> None:
        with TemporaryDirectory() as temp_dir:
            docs_root = Path(temp_dir) / "docs"
            docs_root.mkdir()
            first_page = docs_root / "a.md"
            last_page = docs_root / "z.md"
            ignored_entries = tuple(docs_root / f"ignored-{index}.txt" for index in range(3))
            for path in (first_page, last_page, *ignored_entries):
                path.write_text(path.name, encoding="utf-8")
            original_iterdir = type(docs_root).iterdir

            def _scan(entries: tuple[Path, ...]):
                def _iterdir(path: Path):
                    if path == docs_root:
                        return iter(entries)
                    return original_iterdir(path)

                with (
                    mock.patch(
                        "buildish_site_pipeline.evaluation.limits._CONTENT_INDEX_LIMIT",
                        2,
                    ),
                    mock.patch.object(
                        type(docs_root),
                        "iterdir",
                        autospec=True,
                        side_effect=_iterdir,
                    ),
                ):
                    return validate_page_scan(
                        self._planning(self._local_input(docs_root)),
                        DiagnosticCollector(),
                    )

            forward = _scan(
                (
                    last_page,
                    ignored_entries[0],
                    ignored_entries[1],
                    first_page,
                    ignored_entries[2],
                )
            )
            reverse = _scan(
                (
                    first_page,
                    ignored_entries[2],
                    ignored_entries[1],
                    last_page,
                    ignored_entries[0],
                )
            )

        self.assertTrue(forward.complete)
        self.assertTrue(reverse.complete)
        self.assertEqual(
            tuple(page.relative_path for page in forward.pages),
            ("a.md", "z.md"),
        )
        self.assertEqual(forward.pages, reverse.pages)

    @staticmethod
    def _component(
        slug: str,
        *,
        default_locale: str | None = "en",
        supported_locales: tuple[str, ...] | None = ("en", "de", "fr"),
        fallback_locale: str | None = None,
        route_mode: RouteMode | None = RouteMode.PREFIX_ALL,
        pages_root: Path | None = None,
        component_path: str = "/spark",
    ) -> SimpleNamespace:
        return SimpleNamespace(
            slug=slug,
            pages_root=pages_root,
            publication=SimpleNamespace(component_path=component_path),
            localization=SimpleNamespace(
                default_locale=default_locale,
                supported_locales=supported_locales,
                fallback_locale=fallback_locale,
                route_mode=route_mode,
            ),
        )

    @staticmethod
    def _page(
        relative_path: str,
        translation_key: str | None,
        *,
        input_id: str = "development:spark:runtime",
        component_slug: str | None = "spark",
        artifact_key: str | None = "runtime",
        routed_relative_path: str | None = None,
        base_public_path: str = "/",
        extracted_links: tuple[ExtractedLinkReference, ...] = (),
    ) -> ScannedPage:
        return ScannedPage(
            input_id=input_id,
            component_slug=component_slug,
            artifact_key=artifact_key,
            relative_path=relative_path,
            routed_relative_path=routed_relative_path or relative_path,
            source_path=Path(relative_path),
            base_public_path=base_public_path,
            translation_key=translation_key,
            extracted_links=extracted_links,
        )

    @staticmethod
    def _planning(
        *local_inputs: ResolvedLocalInput,
        components: tuple[SimpleNamespace, ...] = (),
        selected_contexts: tuple[SimpleNamespace, ...] = (),
    ) -> SimpleNamespace:
        return SimpleNamespace(
            snapshot_inputs=(),
            local_inputs=local_inputs,
            site=SimpleNamespace(components=components),
            selected_versions=SimpleNamespace(contexts=selected_contexts),
        )

    @staticmethod
    def _local_input(
        expected_local_path: Path,
        *,
        input_kind: MaterializationInputKind = MaterializationInputKind.DEVELOPMENT,
        readiness: InputReadiness | None = None,
    ) -> ResolvedLocalInput:
        return ResolvedLocalInput(
            identity=LocalInputIdentity(
                source_key="runtime",
                input_kind=input_kind,
                component_slug="spark",
                artifact_key="runtime",
            ),
            declared_root=expected_local_path.parent,
            expected_local_path=expected_local_path,
            provenance="component:spark",
            readiness=readiness or InputReadiness(status=MaterializationStatus.PRESENT),
            watch_eligible=True,
        )
