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

"""Focused coverage for staged internal page-link validation."""

from __future__ import annotations

import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from mistletoe import Document as MistletoeDocument

from buildish_site_pipeline.evaluation.collector import DiagnosticCollector
from buildish_site_pipeline.evaluation.link_references import extract_link_references
from buildish_site_pipeline.evaluation.staged_links import validate_staged_links
from buildish_site_pipeline.evaluation.types import (
    ExtractedLinkReference,
    InventoryPage,
    PageInventory,
)
from buildish_site_pipeline.models.enums import LinkCheckMode
from buildish_site_pipeline.planning.types import ResolvedLinkCheckPolicy


class StagedLinksTests(unittest.TestCase):
    def test_all_supported_page_extension_families_are_checked(self) -> None:
        markdown = extract_link_references(
            source_path=Path("index.markdown"),
            text="[Missing](missing.htm)",
        )
        html = extract_link_references(
            source_path=Path("index.htm"),
            text='<a href="missing.markdown">Missing</a>',
        )

        self.assertEqual([link.href for link in markdown], ["missing.htm"])
        self.assertEqual([link.href for link in html], ["missing.markdown"])

        collector = DiagnosticCollector()
        validate_staged_links(
            planning=self._planning(
                mode=LinkCheckMode.DIRECTORY,
                check_root_absolute=False,
            ),
            page_inventory=PageInventory(
                pages=(
                    self._page("index.markdown", "[Missing](missing.htm)"),
                    self._page(
                        "other.htm",
                        '<a href="missing.markdown">Missing</a>',
                    ),
                )
            ),
            collector=collector,
        )

        self.assertEqual(len(collector.build()), 2)

    def test_directory_mode_warns_for_missing_relative_page_links(self) -> None:
        collector = DiagnosticCollector()
        planning = self._planning(
            mode=LinkCheckMode.DIRECTORY,
            check_root_absolute=False,
        )
        inventory = PageInventory(
            pages=(
                self._page(
                    "index.md",
                    "[Guide](guide/) [Missing](missing/) [Asset](./logo.png)",
                ),
                self._page("guide.md", "Guide body"),
            )
        )

        validate_staged_links(
            planning=planning,
            page_inventory=inventory,
            collector=collector,
        )

        diagnostics = collector.build()
        self.assertEqual(len(diagnostics), 1)
        self.assertEqual(diagnostics[0].details["resolvedPath"], "/missing")
        self.assertEqual(diagnostics[0].code, "page-link-target-missing")
        self.assertEqual(diagnostics[0].details["sourceLine"], 1)
        self.assertEqual(diagnostics[0].details["occurrenceIndex"], 1)
        self.assertEqual(diagnostics[0].details["sourceColumn"], 27)
        self.assertFalse(diagnostics[0].details["approximateLineColumn"])
        self.assertEqual(
            diagnostics[0].message,
            "index.md:1:27: internal page link 'missing/' resolves to missing staged page /missing",
        )

    def test_memo_replays_findings_until_links_or_routes_change(self) -> None:
        from buildish_site_pipeline.evaluation import staged_links
        from buildish_site_pipeline.evaluation.types import EvaluationMemo

        planning = self._planning(mode=LinkCheckMode.DIRECTORY, check_root_absolute=False)
        index = self._page("index.md", "[Guide](guide/) [Missing](missing/)")
        guide = self._page("guide.md", "[Index](../)")
        memo = EvaluationMemo()
        checked_pages: list[str] = []
        routed_pages: list[str] = []
        original = staged_links._missing_link_findings  # noqa: SLF001
        original_route = staged_links._page_public_path  # noqa: SLF001

        def recording_route(page, *, mode):
            routed_pages.append(page.relative_path)
            return original_route(page, mode=mode)

        def recording(**kwargs):
            checked_pages.append(kwargs["page"].relative_path)
            return original(**kwargs)

        def check(*pages: InventoryPage, planning=planning) -> list[str]:
            checked_pages.clear()
            routed_pages.clear()
            collector = DiagnosticCollector()
            with (
                patch.object(staged_links, "_missing_link_findings", side_effect=recording),
                patch.object(staged_links, "_page_public_path", side_effect=recording_route),
            ):
                validate_staged_links(
                    planning=planning,
                    page_inventory=PageInventory(pages=pages),
                    collector=collector,
                    memo=memo,
                )
            return [entry.details["resolvedPath"] for entry in collector.build()]

        self.assertEqual(check(index, guide), ["/missing"])
        self.assertEqual(sorted(checked_pages), ["guide.md", "index.md"])
        self.assertEqual(check(index, guide), ["/missing"])
        self.assertEqual(checked_pages, [])
        self.assertEqual(routed_pages, [])

        # Changed links are checked again; equal but new link objects count as changed.
        edited = self._page("index.md", "[Guide](guide/) [Gone](gone/)")
        self.assertEqual(check(edited, guide), ["/gone"])
        self.assertEqual(checked_pages, ["index.md"])

        # A changed route set checks every page again, reusing unchanged routes.
        self.assertEqual(check(edited, guide, self._page("gone.md", "")), [])
        self.assertEqual(sorted(checked_pages), ["guide.md", "index.md"])
        self.assertEqual(routed_pages, ["gone.md"])

        # A page whose base moved gets a new route; a new mode recomputes all.
        moved = self._page("guide.md", "[Index](../)", base_public_path="/docs/")
        check(edited, moved, self._page("gone.md", ""))
        self.assertEqual(routed_pages, ["guide.md"])
        file_html = self._planning(mode=LinkCheckMode.FILE_HTML, check_root_absolute=False)
        check(edited, moved, self._page("gone.md", ""), planning=file_html)
        self.assertEqual(sorted(routed_pages), ["gone.md", "guide.md", "index.md"])

    def test_file_html_mode_resolves_html_links(self) -> None:
        collector = DiagnosticCollector()
        planning = self._planning(
            mode=LinkCheckMode.FILE_HTML,
            check_root_absolute=False,
        )
        inventory = PageInventory(
            pages=(
                self._page("index.md", "[Guide](guide.html) [Missing](missing.html)"),
                self._page("guide.md", "Guide body"),
            )
        )

        validate_staged_links(
            planning=planning,
            page_inventory=inventory,
            collector=collector,
        )

        diagnostics = collector.build()
        self.assertEqual(len(diagnostics), 1)
        self.assertEqual(diagnostics[0].details["resolvedPath"], "/missing.html")
        self.assertEqual(diagnostics[0].details["mode"], "file-html")

    def test_markdown_html_links_outside_code_blocks_are_checked(self) -> None:
        collector = DiagnosticCollector()
        planning = self._planning(
            mode=LinkCheckMode.DIRECTORY,
            check_root_absolute=False,
        )
        inventory = PageInventory(
            pages=(
                self._page(
                    "index.md",
                    '<a href="guide/">Guide</a> <a href="missing/">Missing</a>',
                ),
                self._page("guide.md", "Guide body"),
            )
        )

        validate_staged_links(
            planning=planning,
            page_inventory=inventory,
            collector=collector,
        )

        diagnostics = collector.build()
        self.assertEqual(len(diagnostics), 1)
        self.assertEqual(diagnostics[0].details["resolvedPath"], "/missing")
        self.assertEqual(diagnostics[0].details["sourceColumn"], 37)

    def test_markdown_ignores_html_links_inside_code_blocks_and_inline_code(self) -> None:
        collector = DiagnosticCollector()
        planning = self._planning(
            mode=LinkCheckMode.DIRECTORY,
            check_root_absolute=False,
        )
        inventory = PageInventory(
            pages=(
                self._page(
                    "index.md",
                    """
Literal shortcode example:

```go-html-template
<li><a href="{{ index $entry \"path\" }}">{{ index $entry "title" }}</a></li>
```

Inline example: `<a href="missing/">Missing</a>`
""",
                ),
            )
        )

        validate_staged_links(
            planning=planning,
            page_inventory=inventory,
            collector=collector,
        )

        diagnostics = collector.build()
        self.assertEqual(diagnostics, ())

    def test_malformed_inline_markdown_does_not_consume_following_text(self) -> None:
        references = extract_link_references(
            source_path=Path("index.md"),
            text="[Valid](guide/) [broken](missing/\n",
        )

        self.assertEqual(
            references,
            (
                ExtractedLinkReference(
                    href="guide/",
                    occurrence_index=0,
                    source_line=1,
                    source_column=9,
                    approximate_line_column=False,
                ),
            ),
        )

    def test_root_absolute_links_require_declared_internal_prefixes(self) -> None:
        collector = DiagnosticCollector()
        planning = self._planning(
            mode=LinkCheckMode.DIRECTORY,
            check_root_absolute=True,
            internal_prefixes=("/components/",),
        )
        inventory = PageInventory(
            pages=(
                self._page(
                    "index.md",
                    "[Spark](/components/spark/guide) [Ignored](/assets/logo.png) [Missing](/components/missing/guide)",
                    base_public_path="/components/spark",
                ),
                self._page(
                    "guide.md",
                    "Guide body",
                    base_public_path="/components/spark",
                ),
            )
        )

        validate_staged_links(
            planning=planning,
            page_inventory=inventory,
            collector=collector,
        )

        diagnostics = collector.build()
        self.assertEqual(len(diagnostics), 1)
        self.assertEqual(diagnostics[0].details["resolvedPath"], "/components/missing/guide")

    def test_reports_each_missing_occurrence_instead_of_deduplicating_by_target(self) -> None:
        collector = DiagnosticCollector()
        planning = self._planning(
            mode=LinkCheckMode.DIRECTORY,
            check_root_absolute=False,
        )
        inventory = PageInventory(
            pages=(
                self._page(
                    "index.md",
                    "[Missing](missing/)\nAgain [Missing](missing/)",
                ),
            )
        )

        validate_staged_links(
            planning=planning,
            page_inventory=inventory,
            collector=collector,
        )

        diagnostics = collector.build()
        self.assertEqual(len(diagnostics), 2)
        self.assertEqual([entry.details["sourceLine"] for entry in diagnostics], [1, 2])
        self.assertEqual([entry.details["occurrenceIndex"] for entry in diagnostics], [0, 1])

    def test_reference_style_links_can_fall_back_to_approximate_line_only(self) -> None:
        collector = DiagnosticCollector()
        planning = self._planning(
            mode=LinkCheckMode.DIRECTORY,
            check_root_absolute=False,
        )
        inventory = PageInventory(
            pages=(
                self._page(
                    "index.md",
                    "[Missing][missing]\n\n[missing]: missing/\n",
                ),
            )
        )

        validate_staged_links(
            planning=planning,
            page_inventory=inventory,
            collector=collector,
        )

        diagnostics = collector.build()
        self.assertEqual(len(diagnostics), 1)
        self.assertEqual(diagnostics[0].details["sourceLine"], 1)
        self.assertIsNone(diagnostics[0].details["sourceColumn"])
        self.assertTrue(diagnostics[0].details["approximateLineColumn"])
        self.assertEqual(
            diagnostics[0].message,
            "index.md:~1: internal page link 'missing/' resolves to missing staged page /missing",
        )

    def test_plain_full_reference_links_avoid_the_general_markdown_parser(self) -> None:
        text = (
            "[First][TARGET  ONE]\n"
            "[Second][target one]\n"
            "[Ignored][missing]\n\n"
            "[target one]: guide/\n"
            "[target one]: ignored-duplicate/\n"
        )

        with patch(
            "buildish_site_pipeline.evaluation.link_references.Document",
            side_effect=AssertionError(
                "plain full references should use the fast path"
            ),
        ):
            references = extract_link_references(
                source_path=Path("index.md"),
                text=text,
                source_line_offset=4,
            )

        self.assertEqual(
            references,
            (
                ExtractedLinkReference(
                    href="guide/",
                    occurrence_index=0,
                    source_line=5,
                    source_column=None,
                    approximate_line_column=True,
                ),
                ExtractedLinkReference(
                    href="guide/",
                    occurrence_index=1,
                    source_line=5,
                    source_column=None,
                    approximate_line_column=True,
                ),
            ),
        )

    def test_simple_titled_reference_definitions_avoid_the_general_parser(self) -> None:
        cases = {
            "double-quoted title": '[target]: guide/ "Title"\n',
            "single-quoted title": "[target]: guide/ 'Title'\n",
            "parenthesized title": "[target]: guide/ (Title)\n",
            "empty title": '[target]: guide/ ""\n',
        }

        for name, definition in cases.items():
            text = f"[First][target]\n\n{definition}"
            with self.subTest(name=name), patch(
                "buildish_site_pipeline.evaluation.link_references.Document",
                side_effect=AssertionError(
                    "simple titled references should use the fast path"
                ),
            ):
                references = extract_link_references(
                    source_path=Path("index.md"),
                    text=text,
                )

            self.assertEqual(
                [reference.href for reference in references],
                ["guide/"],
            )

    def test_multiple_plain_full_references_match_general_parser_order(self) -> None:
        text = (
            "[Zed][z] [Alpha][a]\n"
            "[Beta][b] [ordinary brackets]\n\n"
            "[z]: z/\n"
            "[a]: a/\n"
            "[b]: b/\n"
        )

        with patch(
            "buildish_site_pipeline.evaluation.link_references.Document",
            side_effect=AssertionError(
                "multiple plain full references should use the fast path"
            ),
        ):
            references = extract_link_references(
                source_path=Path("index.md"),
                text=text,
            )

        self.assertEqual(
            [reference.href for reference in references],
            ["a/", "b/", "z/"],
        )

    def test_resolved_shortcut_references_keep_the_general_parser(self) -> None:
        cases = {
            "same line": (
                "[Full][target] [target]\n",
                ["guide/", "guide/"],
            ),
            "following line": (
                "[Full][target]\n[target]\n",
                ["guide/", "guide/"],
            ),
            "different target": (
                "[Full][target]\n[other]\n",
                ["guide/", "other/"],
            ),
        }

        for name, (authored_links, expected_hrefs) in cases.items():
            text = (
                f"{authored_links}\n"
                "[target]: guide/\n"
                "[other]: other/\n"
            )
            with self.subTest(name=name), patch(
                "buildish_site_pipeline.evaluation.link_references.Document",
                wraps=MistletoeDocument,
            ) as document:
                references = extract_link_references(
                    source_path=Path("index.md"),
                    text=text,
                )

            document.assert_called_once_with(text)
            self.assertEqual(
                [reference.href for reference in references],
                expected_hrefs,
            )

    def test_complex_reference_syntax_keeps_the_general_markdown_parser(self) -> None:
        cases = {
            "escaped definition title": (
                '[First][target]\n\n[target]: guide/ "Escaped \\" title"\n',
                ["guide/"],
            ),
            "trailing content after definition title": (
                '[First][target]\n\n[target]: guide/ "Title" trailing\n',
                [],
            ),
            "collapsed reference": (
                "[First][]\n\n[First]: guide/\n",
                ["guide/"],
            ),
            "image reference": (
                "![First][target]\n\n[target]: guide/\n",
                [],
            ),
            "block container": (
                "> [First][target]\n\n[target]: guide/\n",
                ["guide/"],
            ),
            "whitespace-only label": (
                "[First][ ]\n\n[ ]: guide/\n",
                [],
            ),
            "definition cannot interrupt a paragraph": (
                "[First][target]\n[target]: guide/\n",
                [],
            ),
        }

        for name, (text, expected_hrefs) in cases.items():
            with self.subTest(name=name), patch(
                "buildish_site_pipeline.evaluation.link_references.Document",
                wraps=MistletoeDocument,
            ) as document:
                references = extract_link_references(
                    source_path=Path("index.md"),
                    text=text,
                )

            document.assert_called_once_with(text)
            self.assertEqual(
                [reference.href for reference in references], expected_hrefs
            )

    def test_links_in_every_table_cell_are_extracted(self) -> None:
        # Mistletoe gives cells of one row the same line number, so the text
        # sliced for a non-last cell is empty; its link must still be kept.
        references = extract_link_references(
            source_path=Path("index.md"),
            text=(
                "Intro `code`.\n\n"
                "| Need | Choice |\n"
                "| ---- | ------ |\n"
                "| [first](first/) | plain |\n"
                "| plain | [second](second/) |\n"
            ),
        )

        self.assertEqual([link.href for link in references], ["first/", "second/"])

    def test_autolinks_and_html_links_without_brackets_are_extracted(self) -> None:
        references = extract_link_references(
            source_path=Path("index.md"),
            text='Text `code`.\n\nSee <https://example.org/a> and <a href="b/">b</a>.\n\nPlain *em*.\n',
        )

        self.assertEqual([link.href for link in references], ["https://example.org/a", "b/"])

    def test_link_scan_does_not_change_mistletoe_for_other_callers(self) -> None:
        extract_link_references(source_path=Path("index.md"), text="Text `code` [a](a/).\n")

        paragraph = MistletoeDocument("Plain *em* text.\n").children[0]

        self.assertEqual(
            [type(child).__name__ for child in paragraph.children],
            ["RawText", "Emphasis", "RawText"],
        )

    def test_approximate_same_line_occurrences_are_not_collapsed(self) -> None:
        collector = DiagnosticCollector()
        planning = self._planning(
            mode=LinkCheckMode.DIRECTORY,
            check_root_absolute=False,
        )
        inventory = PageInventory(
            pages=(
                self._page(
                    "index.md",
                    "[First][missing] [Second][missing]\n\n[missing]: missing/\n",
                ),
            )
        )

        validate_staged_links(
            planning=planning,
            page_inventory=inventory,
            collector=collector,
        )

        diagnostics = collector.build()
        self.assertEqual(len(diagnostics), 2)
        self.assertEqual([entry.details["occurrenceIndex"] for entry in diagnostics], [0, 1])
        self.assertEqual([entry.details["sourceLine"] for entry in diagnostics], [1, 1])
        self.assertEqual([entry.details["sourceColumn"] for entry in diagnostics], [None, None])

    def test_duplicate_inventory_views_of_same_occurrence_are_collapsed(self) -> None:
        collector = DiagnosticCollector()
        planning = self._planning(
            mode=LinkCheckMode.DIRECTORY,
            check_root_absolute=False,
        )
        page = self._page("index.md", "[Missing](missing/)")
        inventory = PageInventory(pages=(page, page))

        validate_staged_links(
            planning=planning,
            page_inventory=inventory,
            collector=collector,
        )

        diagnostics = collector.build()
        self.assertEqual(len(diagnostics), 1)
        self.assertEqual(diagnostics[0].details["occurrenceIndex"], 0)

    def test_section_index_pages_resolve_relative_targets_from_directory_root(self) -> None:
        collector = DiagnosticCollector()
        planning = self._planning(
            mode=LinkCheckMode.DIRECTORY,
            check_root_absolute=False,
        )
        inventory = PageInventory(
            pages=(
                self._page("guide/_index.md", "[Concepts](../concepts/)"),
                self._page("concepts/_index.md", "Section body"),
            )
        )

        validate_staged_links(
            planning=planning,
            page_inventory=inventory,
            collector=collector,
        )

        self.assertEqual(collector.build(), ())

    def test_directory_mode_treats_pretty_leaf_pages_as_directory_roots(self) -> None:
        collector = DiagnosticCollector()
        planning = self._planning(
            mode=LinkCheckMode.DIRECTORY,
            check_root_absolute=False,
        )
        inventory = PageInventory(
            pages=(
                self._page(
                    "how-to/integrate-with-hugo.md",
                    "[Inspect](../inspect-staged-output-and-routes/) "
                    "[Concepts](../../concepts/staged-output-and-consumers/)",
                    base_public_path="/components/site-pipeline",
                    component_slug="site-pipeline",
                    artifact_key=None,
                ),
                self._page(
                    "how-to/inspect-staged-output-and-routes.md",
                    "Guide body",
                    base_public_path="/components/site-pipeline",
                    component_slug="site-pipeline",
                    artifact_key=None,
                ),
                self._page(
                    "concepts/staged-output-and-consumers.md",
                    "Concept body",
                    base_public_path="/components/site-pipeline",
                    component_slug="site-pipeline",
                    artifact_key=None,
                ),
            )
        )

        validate_staged_links(
            planning=planning,
            page_inventory=inventory,
            collector=collector,
        )

        self.assertEqual(collector.build(), ())

    def test_directory_mode_keeps_html_leaf_pages_file_relative(self) -> None:
        collector = DiagnosticCollector()
        planning = self._planning(
            mode=LinkCheckMode.DIRECTORY,
            check_root_absolute=False,
        )
        inventory = PageInventory(
            pages=(
                self._page("guide/page.html", "[Sibling](sibling.html)"),
                self._page("guide/sibling.html", "Sibling body"),
            )
        )

        validate_staged_links(
            planning=planning,
            page_inventory=inventory,
            collector=collector,
        )

        self.assertEqual(collector.build(), ())

    def test_file_html_mode_treats_section_index_pages_as_index_html(self) -> None:
        collector = DiagnosticCollector()
        planning = self._planning(
            mode=LinkCheckMode.FILE_HTML,
            check_root_absolute=False,
        )
        inventory = PageInventory(
            pages=(
                self._page("guide/_index.md", "[Concepts](../concepts/index.html)"),
                self._page("concepts/_index.md", "Section body"),
            )
        )

        validate_staged_links(
            planning=planning,
            page_inventory=inventory,
            collector=collector,
        )

        self.assertEqual(collector.build(), ())

    def test_asciidoc_link_syntax_is_checked(self) -> None:
        collector = DiagnosticCollector()
        planning = self._planning(mode=LinkCheckMode.FILE_HTML, check_root_absolute=False)
        inventory = PageInventory(
            pages=(
                self._page("guide.adoc", "link:missing.html[Missing]", suffix=".adoc"),
            )
        )

        validate_staged_links(
            planning=planning,
            page_inventory=inventory,
            collector=collector,
        )

        diagnostics = collector.build()
        self.assertEqual(len(diagnostics), 1)
        self.assertEqual(diagnostics[0].details["resolvedPath"], "/missing.html")

    @staticmethod
    def _planning(
        *,
        mode: LinkCheckMode,
        check_root_absolute: bool,
        internal_prefixes: tuple[str, ...] = (),
    ) -> SimpleNamespace:
        return SimpleNamespace(
            profile=SimpleNamespace(value="local"), context_dispositions=(), desired_versions=(), selected_versions=SimpleNamespace(contexts=()),
            site=SimpleNamespace(
                components=(),
                link_checks=ResolvedLinkCheckPolicy(
                    enabled=True,
                    mode=mode,
                    check_root_absolute=check_root_absolute,
                    internal_prefixes=internal_prefixes,
                )
            )
        )

    @staticmethod
    def _page(
        relative_path: str,
        body_text: str,
        *,
        base_public_path: str = "/",
        component_slug: str | None = "spark",
        artifact_key: str | None = "runtime",
        suffix: str | None = None,
    ) -> InventoryPage:
        source_path = Path(relative_path)
        if suffix is not None:
            source_path = source_path.with_suffix(suffix)
        return InventoryPage(
            input_id="development:spark:runtime",
            component_slug=component_slug,
            artifact_key=artifact_key,
            relative_path=source_path.as_posix(),
            routed_relative_path=source_path.as_posix(),
            source_path=source_path,
            base_public_path=base_public_path,
            translation_key=None,
            extracted_links=extract_link_references(source_path=source_path, text=body_text),
        )
