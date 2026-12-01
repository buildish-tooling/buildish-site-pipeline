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

"""Tests for context-free per-page scan records."""

from __future__ import annotations

import unittest

from buildish_site_pipeline.evaluation.page_scan_record import (
    FrontMatterProblem,
    scan_page_text,
)


def _hrefs_and_lines(text: str, *, suffix: str = ".md") -> list[tuple[str, int | None]]:
    record = scan_page_text(text, suffix=suffix)
    return [(link.href, link.source_line) for link in record.extracted_links]


class PageScanRecordTests(unittest.TestCase):
    """Pin what one page's text alone determines."""

    def test_extracts_links_with_lines_counted_from_the_file_start(self) -> None:
        text = "---\ntitle: Page\n---\n\nSee [other](../other/).\n"

        record = scan_page_text(text, suffix=".md")

        self.assertIsNone(record.front_matter_problem)
        self.assertFalse(record.uses_reserved_namespace)
        self.assertIsNone(record.translation_key)
        self.assertEqual(_hrefs_and_lines(text), [("../other/", 5)])

    def test_unterminated_front_matter_has_no_reason_and_no_links(self) -> None:
        record = scan_page_text("---\ntitle: Page\n\n[other](../other/)\n", suffix=".md")

        self.assertIs(record.front_matter_problem, FrontMatterProblem.NOT_TERMINATED)
        self.assertIsNone(record.front_matter_problem_reason)
        self.assertEqual(record.extracted_links, ())

    def test_malformed_front_matter_keeps_reason_and_body_links(self) -> None:
        text = "---\ntitle: [unclosed\n---\n\n[other](../other/)\n"

        record = scan_page_text(text, suffix=".md")

        self.assertIs(record.front_matter_problem, FrontMatterProblem.MALFORMED)
        self.assertIsNotNone(record.front_matter_problem_reason)
        self.assertEqual(_hrefs_and_lines(text), [("../other/", 5)])

    def test_duplicate_front_matter_key_is_malformed(self) -> None:
        record = scan_page_text("---\ntitle: a\ntitle: b\n---\n\nbody\n", suffix=".md")

        self.assertIs(record.front_matter_problem, FrontMatterProblem.MALFORMED)
        self.assertIn("Duplicate YAML key", record.front_matter_problem_reason or "")

    def test_reports_reserved_namespace_and_translation_key(self) -> None:
        record = scan_page_text(
            "---\ntranslationKey: shared\npipeline:\n  x: 1\n---\n\nbody\n",
            suffix=".md",
        )

        self.assertTrue(record.uses_reserved_namespace)
        self.assertEqual(record.translation_key, "shared")
        self.assertIsNone(record.translation_key_problem_reason)

    def test_suffix_selects_link_syntax_case_insensitively(self) -> None:
        self.assertEqual(_hrefs_and_lines("= T\n\nlink:../a/[a]\n", suffix=".adoc"), [("../a/", 3)])
        self.assertEqual(
            [href for href, _ in _hrefs_and_lines('<a href="../b/">b</a>\n', suffix=".html")],
            ["../b/"],
        )
        self.assertEqual(
            scan_page_text("[c](../c/)\n", suffix=".MD"),
            scan_page_text("[c](../c/)\n", suffix=".md"),
        )


if __name__ == "__main__":
    unittest.main()
