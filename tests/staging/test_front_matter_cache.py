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

"""Tests for finalizing staged pages with the front-matter layer of the build cache."""

from __future__ import annotations

import io
import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from buildish_site_pipeline.build_cache import BuildCache
from buildish_site_pipeline.cli import _run
from buildish_site_pipeline.models.emitted.staged_front_matter import PipelinePageFrontMatter
from buildish_site_pipeline.staging import front_matter
from buildish_site_pipeline.staging.front_matter import (
    FRONT_MATTER_LAYER,
    build_page_front_matter,
    finalize_staged_page,
)
from buildish_site_pipeline.staging.worker_protocol import StagedPageContributionWire
from tests.support.workspace import _cwd
from tools.performance.generate_benchmark_corpus import CorpusSpec, generate_corpus

# Serializes front matter in finalize only; the site pages unit uses its own handler.
_YAML_EXPORT = "buildish_site_pipeline.staging.front_matter._YAML_HANDLER.export"

_SOURCE = "---\ntitle: Guide\n---\n\n\nBody with [a link](../other/).\n"


def _page(title: str = "Guide") -> PipelinePageFrontMatter:
    return build_page_front_matter(
        contribution=StagedPageContributionWire(
            stage_relative_path="content/spark/guide.md",
            component_slug="spark",
            artifact_key="runtime",
            section="docs",
            page_kind="docs-page",
            public_path="/spark/guide",
            public_url="https://docs.example.org/spark/guide",
            component_path="/spark/",
            component_url="https://docs.example.org/spark/",
            origin_key="docs",
            source_path="components/runtime/docs/guide.md",
            title=title,
            canonical_url="https://docs.example.org/spark/guide",
        ),
        translations=None,
    )


class FinalizeStagedPageTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.temp = Path(temporary.name)
        self.cache_root = self.temp / "cache"
        self.page_path = self.temp / "stage" / "guide.md"
        self.page_path.parent.mkdir()

    def _finalize(self, source: str, *, cache: BuildCache | None, page: PipelinePageFrontMatter | None = None) -> str:
        self.page_path.write_text(source, encoding="utf-8")
        finalize_staged_page(
            staged_page_path=self.page_path,
            page=page or _page(),
            component=None,
            build_cache=cache,
            cache_partition="spark",
            cache_key="content/spark/guide.md",
        )
        return self.page_path.read_text(encoding="utf-8")

    def test_finalizing_a_finalized_page_leaves_it_unchanged(self) -> None:
        finalized = self._finalize(_SOURCE, cache=None)

        self.assertIn("\n---\n\nBody with", finalized)
        self.assertEqual(self._finalize(finalized, cache=None), finalized)

    def test_cached_front_matter_is_reused_without_yaml_work(self) -> None:
        expected = self._finalize(_SOURCE, cache=None)
        first = BuildCache(self.cache_root)
        self.assertEqual(self._finalize(_SOURCE, cache=first), expected)
        first.save()

        with (
            mock.patch.object(front_matter, "_load_authored_post", side_effect=AssertionError("parsed")),
            mock.patch(_YAML_EXPORT, side_effect=AssertionError("serialized")),
        ):
            self.assertEqual(self._finalize(_SOURCE, cache=BuildCache(self.cache_root)), expected)

    def test_changed_authored_or_pipeline_metadata_is_not_served_from_the_cache(self) -> None:
        cache = BuildCache(self.cache_root)
        self._finalize(_SOURCE, cache=cache)
        cache.save()

        changed_source = _SOURCE.replace("title: Guide", "title: Changed")
        self.assertEqual(
            self._finalize(changed_source, cache=BuildCache(self.cache_root)),
            self._finalize(changed_source, cache=None),
        )
        changed_page = _page(title="Other")
        self.assertEqual(
            self._finalize(_SOURCE, cache=BuildCache(self.cache_root), page=changed_page),
            self._finalize(_SOURCE, cache=None, page=changed_page),
        )

    def test_finalized_page_is_a_hit_and_keeps_the_entry_for_its_source(self) -> None:
        cache = BuildCache(self.cache_root)
        finalized = self._finalize(_SOURCE, cache=cache)
        cache.save()

        no_yaml = (
            mock.patch.object(front_matter, "_load_authored_post", side_effect=AssertionError("parsed")),
            mock.patch(_YAML_EXPORT, side_effect=AssertionError("serialized")),
        )
        retained = BuildCache(self.cache_root)
        with no_yaml[0], no_yaml[1]:
            self.assertEqual(self._finalize(finalized, cache=retained), finalized)
        retained.save()
        with no_yaml[0], no_yaml[1]:
            self.assertEqual(self._finalize(_SOURCE, cache=BuildCache(self.cache_root)), finalized)

    def test_finalized_page_with_changed_pipeline_metadata_is_recomputed(self) -> None:
        cache = BuildCache(self.cache_root)
        finalized = self._finalize(_SOURCE, cache=cache)
        cache.save()
        changed_page = _page(title="Other")

        self.assertEqual(
            self._finalize(finalized, cache=BuildCache(self.cache_root), page=changed_page),
            self._finalize(_SOURCE, cache=None, page=changed_page),
        )

    def test_malformed_cached_value_is_recomputed(self) -> None:
        expected = self._finalize(_SOURCE, cache=None)
        for value in ({"frontMatter": 1, "input": "x"}, {"frontMatter": "x"}, ["x"], "x"):
            with self.subTest(value=value):
                corrupt = BuildCache(self.cache_root)
                corrupt.put("spark", FRONT_MATTER_LAYER, "content/spark/guide.md", value)
                corrupt.save()

                self.assertEqual(self._finalize(_SOURCE, cache=BuildCache(self.cache_root)), expected)


class CachedBuildTests(unittest.TestCase):
    """`build` stages the same files with and without the cache."""

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.workspace = Path(temporary.name)
        generate_corpus(self.workspace, CorpusSpec(components=2, releases=2, pages=6))

    def _stage_files(self, *extra: str) -> dict[str, bytes]:
        stage = self.workspace / "site/.stage"
        with _cwd(self.workspace):
            exit_code = _run(argv=["build", *extra], stdout=io.StringIO(), stderr=io.StringIO())
        self.assertEqual(exit_code, 0)
        files = {path.relative_to(stage).as_posix(): path.read_bytes() for path in stage.rglob("*") if path.is_file()}
        shutil.rmtree(stage)
        manifest = json.loads(files["manifest.json"])
        manifest.pop("generatedAt")
        files["manifest.json"] = json.dumps(manifest).encode()
        return files

    def test_stage_is_identical_with_empty_and_full_cache(self) -> None:
        uncached = self._stage_files("--no-cache")

        self.assertEqual(self._stage_files(), uncached)
        with mock.patch(_YAML_EXPORT, side_effect=AssertionError("cache miss")):
            self.assertEqual(self._stage_files(), uncached)


if __name__ == "__main__":
    unittest.main()
