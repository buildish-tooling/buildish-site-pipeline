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

"""Tests for finding watched paths changed before watcher registration."""

from __future__ import annotations

import io
import os
import shutil
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from buildish_site_pipeline.cli import _run
from buildish_site_pipeline.commands import watch_events
from buildish_site_pipeline.commands.watch_events import changed_watch_paths, directory_listings
from tests.support.workspace import _cwd, _fake_watch_event_stream_factory, _workspace

# Small enough that files written before a test's start time count as unchanged.
_TEST_MARGIN_NS = 50_000_000


class ChangedWatchPathsTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve() / "site"
        for relative in ("pages/a.md", "pages/sub/b.md", "pages/c.md", ".stage/x.md", "catalog.yaml"):
            (self.root / relative).parent.mkdir(parents=True, exist_ok=True)
            (self.root / relative).write_text("x\n", encoding="utf-8")
        margin = mock.patch.object(watch_events, "_CHANGE_TIME_MARGIN_NS", _TEST_MARGIN_NS)
        margin.start()
        self.addCleanup(margin.stop)
        time.sleep(2 * _TEST_MARGIN_NS / 1e9)
        self.started_ns = time.time_ns()

    def _changed(self, *roots: Path, listings_before: dict[str, frozenset[str]] | None = None) -> tuple[str, ...]:
        changed = changed_watch_paths(
            roots or (self.root,),
            self.started_ns,
            keep=lambda path: ".stage" not in Path(path).parts,
            listings_before=listings_before or {},
        )
        return tuple(path.relative_to(self.root.parent).as_posix() for path in changed)

    def test_unchanged_tree_has_no_changed_paths(self) -> None:
        self.assertEqual(self._changed(), ())

    def test_edits_additions_deletions_and_renames_are_found(self) -> None:
        (self.root / "pages/a.md").write_text("edited\n", encoding="utf-8")
        (self.root / "pages/sub/new.md").write_text("new\n", encoding="utf-8")
        (self.root / "pages/c.md").rename(self.root / "pages/renamed.md")

        self.assertEqual(self._changed(), ("site/pages",))

    def test_deletion_marks_its_directory(self) -> None:
        (self.root / "pages/sub/b.md").unlink()

        self.assertEqual(self._changed(), ("site/pages/sub",))

    def test_write_with_an_older_modification_time_is_found(self) -> None:
        page = self.root / "pages/sub/b.md"
        before = page.stat()
        page.write_text("edited\n", encoding="utf-8")
        os.utime(page, ns=(before.st_atime_ns, before.st_mtime_ns))

        self.assertEqual(self._changed(), ("site/pages/sub/b.md",))

    def test_filtered_paths_and_their_subtrees_are_ignored(self) -> None:
        (self.root / ".stage/x.md").write_text("pipeline output\n", encoding="utf-8")
        (self.root / ".stage/new").mkdir()

        self.assertEqual(self._changed(), ())

    def test_output_parent_reports_only_added_or_removed_entries(self) -> None:
        listings_before = directory_listings((self.root,))
        shutil.rmtree(self.root / ".stage")
        (self.root / ".stage").mkdir()
        self.assertEqual(self._changed(listings_before=listings_before), ())

        (self.root / "catalog.yaml").rename(self.root / "renamed.yaml")
        (self.root / "added").mkdir()

        self.assertEqual(
            self._changed(listings_before=listings_before),
            ("site/added", "site/catalog.yaml", "site/renamed.yaml"),
        )

    def test_file_roots_and_missing_roots(self) -> None:
        catalog = self.root / "catalog.yaml"
        self.assertEqual(self._changed(catalog), ())

        catalog.write_text("edited\n", encoding="utf-8")
        missing = self.root / "missing"

        self.assertEqual(self._changed(catalog, missing), ("site/catalog.yaml", "site/missing"))


class WatchStartupReconcileTests(unittest.TestCase):
    def test_cycle_one_is_not_repeated_when_nothing_changed_during_startup(self) -> None:
        import buildish_site_pipeline.commands.watch as watch_command

        cycles: list[tuple[object, ...]] = []
        original_cycle = watch_command._run_watch_cycle  # noqa: SLF001

        def _counting_cycle(*args: object, **kwargs: object):
            cycles.append(tuple(kwargs.get("dirty_paths", ())))  # type: ignore[arg-type]
            return original_cycle(*args, **kwargs)

        with _workspace(with_content_file=True) as workspace_root:
            time.sleep(2 * _TEST_MARGIN_NS / 1e9)
            with (
                mock.patch.object(watch_events, "_CHANGE_TIME_MARGIN_NS", _TEST_MARGIN_NS),
                mock.patch(
                    "buildish_site_pipeline.commands.watch._open_watch_event_stream",
                    new=_fake_watch_event_stream_factory(responses=[(True, None)]),
                ),
                mock.patch.object(watch_command, "_run_watch_cycle", side_effect=_counting_cycle),
                _cwd(workspace_root),
            ):
                exit_code = _run(argv=["watch", "--quiet"], stdout=io.StringIO(), stderr=io.StringIO())

        self.assertEqual(exit_code, 0)
        self.assertEqual(cycles, [()])


if __name__ == "__main__":
    unittest.main()
