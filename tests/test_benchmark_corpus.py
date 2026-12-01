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

"""Tests for the synthetic benchmark corpus generator."""

from __future__ import annotations

import io
import tempfile
import unittest
from pathlib import Path

from buildish_site_pipeline.cli import _run
from tests.support.workspace import _cwd
from tools.performance.generate_benchmark_corpus import CorpusSpec, generate_corpus

_SPEC = CorpusSpec(components=2, releases=3, pages=12)


def _tree_bytes(root: Path) -> dict[str, bytes]:
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


class BenchmarkCorpusTests(unittest.TestCase):
    """Keep the benchmark corpus reproducible and valid for the pipeline."""

    def test_same_spec_produces_identical_bytes(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            first = Path(tempdir) / "first"
            second = Path(tempdir) / "second"
            generate_corpus(first, _SPEC)
            generate_corpus(second, _SPEC)

            self.assertEqual(_tree_bytes(first), _tree_bytes(second))

    def test_releases_share_most_page_contents(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            summary = generate_corpus(Path(tempdir) / "corpus", _SPEC)

        self.assertEqual(summary.release_pages, _SPEC.releases * summary.development_pages)
        self.assertLess(summary.unique_release_pages, summary.release_pages)
        self.assertGreater(summary.unique_release_pages, summary.release_pages // 3)

    def test_pipeline_check_passes_on_generated_corpus(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            workspace_root = Path(tempdir) / "corpus"
            generate_corpus(workspace_root, _SPEC)
            stdout = io.StringIO()
            stderr = io.StringIO()
            with _cwd(workspace_root):
                exit_code = _run(
                    argv=["check", "--report-format", "text", "--report-output", "-"],
                    stdout=stdout,
                    stderr=stderr,
                )

        self.assertEqual(exit_code, 0, stdout.getvalue() + stderr.getvalue())
        self.assertIn("check clean", stdout.getvalue())


if __name__ == "__main__":
    unittest.main()
