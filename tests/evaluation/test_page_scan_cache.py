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

"""Tests for the scan-record layer of the build cache."""

from __future__ import annotations

import hashlib
import io
import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from buildish_site_pipeline.build_cache import CACHE_MODEL_VERSION, BuildCache
from buildish_site_pipeline.cli import _run
from buildish_site_pipeline.evaluation import page_scan_cache
from buildish_site_pipeline.evaluation.page_scan_cache import (
    SCAN_LAYER,
    decode_scan_record,
    encode_scan_record,
    scan_page_text_cached,
    scan_record_key,
)
from buildish_site_pipeline.evaluation.page_scan_record import scan_page_text
from tests.support.workspace import _cwd
from tools.performance.generate_benchmark_corpus import CorpusSpec, generate_corpus

# Pages exercising every part of a scan record. Their scan output is pinned to
# the cache-model-version below.
_PIN_FIXTURES: tuple[tuple[str, str], ...] = (
    (
        ".md",
        (
            "---\ntitle: Links\ntranslationKey: guide-links\n---\n\n"
            "See [a](../a/), [b][ref] and <https://example.org/x>.\n\n"
            "| Name | Link |\n| ---- | ---- |\n| [c](c/) | plain |\n\n"
            '`[not](code/)` and <a href="d/">d</a>.\n\n'
            "```text\n[not a link](fenced/)\n```\n\n"
            "[ref]: ../b/\n"
        ),
    ),
    (".md", "---\ntitle: [unclosed\n---\n\n[still scanned](x/)\n"),
    (".md", "---\ntitle: never closed\n\n[ignored](y/)\n"),
    (".md", "---\npipeline:\n  kind: page\n---\n\n[z](z/)\n"),
    (".md", "---\ntranslationKey: Not A Valid Key!\n---\n\nPlain text only.\n"),
    (".html", "<p><a href=\"h/\">h</a> <a href='#top'>top</a></p>\n"),
    (".adoc", "= Title\n\nlink:docs/[Docs] and xref:other.adoc[Other] and https://example.org/y[Y].\n"),
)

# When this fails, cached scan records no longer match what a scan produces.
# Bump CACHE_MODEL_VERSION in build_cache.py and record the new hash under it.
_PINNED_SCAN_OUTPUT = {
    1: "9d6facab2dcf16eed3071a011f5893fc86abcdb2f16ed9a2a546e3fa4d257b67",
    2: "9d6facab2dcf16eed3071a011f5893fc86abcdb2f16ed9a2a546e3fa4d257b67",
}

_BAD_PAGES = {
    "malformed.md": "---\ntitle: [unclosed\n---\n\n[x](../missing/)\n",
    "unterminated.md": "---\ntitle: never closed\n",
    "reserved.md": "---\npipeline:\n  kind: page\n---\n\nText.\n",
    "broken-link.md": "---\ntitle: Broken\n---\n\nSee [nowhere](../nowhere/).\n",
}


class ScanRecordCodecTests(unittest.TestCase):
    def test_scan_output_matches_the_cache_model_version(self) -> None:
        encoded = [encode_scan_record(scan_page_text(text, suffix=suffix)) for suffix, text in _PIN_FIXTURES]
        digest = hashlib.sha256(json.dumps(encoded, sort_keys=True, separators=(",", ":")).encode()).hexdigest()

        self.assertEqual(digest, _PINNED_SCAN_OUTPUT.get(CACHE_MODEL_VERSION))

    def test_records_survive_a_json_round_trip(self) -> None:
        for suffix, text in _PIN_FIXTURES:
            with self.subTest(text=text[:30]):
                record = scan_page_text(text, suffix=suffix)

                self.assertEqual(decode_scan_record(json.loads(json.dumps(encode_scan_record(record)))), record)

    def test_malformed_cached_values_are_rejected(self) -> None:
        valid = encode_scan_record(scan_page_text(_PIN_FIXTURES[0][1], suffix=".md"))
        link = valid["links"][0]
        variants: dict[str, object] = {
            "not a mapping": ["links"],
            "missing field": {key: value for key, value in valid.items() if key != "links"},
            "extra field": {**valid, "extra": 1},
            "unknown problem": {**valid, "frontMatterProblem": "unknown"},
            "flag not a bool": {**valid, "usesReservedNamespace": 1},
            "key not a string": {**valid, "translationKey": 7},
            "links not a list": {**valid, "links": "x"},
            "short link": {**valid, "links": [link[:4]]},
            "bool as line": {**valid, "links": [[link[0], link[1], True, link[3], link[4]]]},
            "href not a string": {**valid, "links": [[None, *link[1:]]]},
        }
        for name, value in variants.items():
            with self.subTest(name):
                self.assertIsNone(decode_scan_record(value))

    def test_key_depends_on_text_and_suffix_only(self) -> None:
        self.assertEqual(scan_record_key("a", suffix=".md"), scan_record_key("a", suffix=".md"))
        self.assertNotEqual(scan_record_key("a", suffix=".md"), scan_record_key("a", suffix=".html"))
        self.assertNotEqual(scan_record_key("a", suffix=".md"), scan_record_key("b", suffix=".md"))


class CachedScanTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / "cache"

    def test_hit_skips_the_scan(self) -> None:
        text = "[a](a/)\n"
        first = BuildCache(self.root)
        expected = scan_page_text_cached(text, suffix=".md", cache=first, partition="comp")
        first.save(complete=True)

        with mock.patch.object(page_scan_cache, "scan_page_text", side_effect=AssertionError("scanned")):
            cached = scan_page_text_cached(text, suffix=".md", cache=BuildCache(self.root), partition="comp")

        self.assertEqual(cached, expected)

    def test_malformed_cached_value_is_rescanned_and_replaced(self) -> None:
        text = "[a](a/)\n"
        key = scan_record_key(text, suffix=".md")
        corrupt = BuildCache(self.root)
        corrupt.put("comp", SCAN_LAYER, key, {"links": "not a record"})
        corrupt.save(complete=True)

        cache = BuildCache(self.root)
        record = scan_page_text_cached(text, suffix=".md", cache=cache, partition="comp")
        cache.save(complete=True)

        self.assertEqual(record, scan_page_text(text, suffix=".md"))
        self.assertEqual(BuildCache(self.root).get("comp", SCAN_LAYER, key), encode_scan_record(record))


class CachedCheckTests(unittest.TestCase):
    """`check` reports the same diagnostics with and without the cache."""

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.temp = Path(temporary.name)
        self.workspace = self.temp / "first"
        generate_corpus(self.workspace, CorpusSpec(components=2, releases=2, pages=6))
        bad_dir = self.workspace / "components/comp-000/docs/section-00"
        for name, text in _BAD_PAGES.items():
            (bad_dir / name).write_text(text, encoding="utf-8")

    def _diagnostics(self, workspace: Path, *extra: str) -> list[object]:
        stdout = io.StringIO()
        stderr = io.StringIO()
        with _cwd(workspace):
            _run(
                argv=["check", "--report-format", "json", "--report-schema-version", "1", "--report-output", "-", *extra],
                stdout=stdout,
                stderr=stderr,
            )
        report = json.loads(stdout.getvalue())
        return report["diagnostics"]

    def test_diagnostics_are_identical_with_empty_full_and_relocated_cache(self) -> None:
        uncached = self._diagnostics(self.workspace, "--no-cache")
        self.assertFalse((self.workspace / "site/.site-pipeline-work/cache").exists())
        codes = {entry["code"] for entry in uncached}
        self.assertGreaterEqual(len(codes), 2, uncached)

        self.assertEqual(self._diagnostics(self.workspace), uncached)
        self.assertTrue((self.workspace / "site/.site-pipeline-work/cache/cache.json").exists())
        self.assertEqual(self._diagnostics(self.workspace), uncached)

        relocated = self.temp / "second"
        shutil.copytree(self.workspace, relocated)
        with mock.patch.object(page_scan_cache, "scan_page_text", side_effect=AssertionError("cache miss")):
            relocated_diagnostics = self._diagnostics(relocated)
        # Some diagnostics name the source file, which now lives elsewhere.
        self.assertEqual(
            json.loads(json.dumps(relocated_diagnostics).replace(str(relocated), str(self.workspace))),
            uncached,
        )

    def test_publication_profile_ignores_the_cache(self) -> None:
        self._diagnostics(self.workspace, "--profile", "publication")

        self.assertFalse((self.workspace / "site/.site-pipeline-work/cache").exists())


if __name__ == "__main__":
    unittest.main()
