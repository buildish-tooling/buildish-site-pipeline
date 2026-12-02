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

"""Tests for stage files written in chunks."""

from __future__ import annotations

import tempfile
import unittest
import unittest.mock
from pathlib import Path

from buildish_site_pipeline.cli.errors import StageIntegrityError
from buildish_site_pipeline.staging.aggregates import (
    _file_identity,
    _items_chunks,
    _persisted_unit_contributions_chunks,
    _previous_unit_contributions,
    _serialize_item,
)
from buildish_site_pipeline.staging.types import RememberedUnitContributionsText
from buildish_site_pipeline.staging.file_writes import write_utf8_text_chunks
from buildish_site_pipeline.staging.incremental_metadata import PersistedUnitContributionsV1
from buildish_site_pipeline.staging.worker_protocol import (
    StagedPageContributionWire,
    UnitContributionManifestWire,
)


def _page(name: str, **extra: object) -> StagedPageContributionWire:
    return StagedPageContributionWire(
        stage_relative_path=f"content/spark/{name}.md",
        component_slug="spark",
        section="docs",
        page_kind="docs-page",
        public_path=f"/spark/{name}",
        component_path="/spark/",
        origin_key="docs",
        **extra,
    )


class StreamedWriteTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "data" / "file.json"

    def test_chunks_are_written_and_unchanged_files_are_kept(self) -> None:
        self.assertTrue(write_utf8_text_chunks(self.path, iter(["a", "é", "\n"])))
        self.assertEqual(self.path.read_text(encoding="utf-8"), "aé\n")

        self.assertFalse(write_utf8_text_chunks(self.path, ["aé", "\n"]))
        self.assertTrue(write_utf8_text_chunks(self.path, ["b\n"]))
        self.assertEqual(self.path.read_text(encoding="utf-8"), "b\n")
        self.assertEqual(sorted(path.name for path in self.path.parent.iterdir()), ["file.json"])

    def test_unit_contributions_reuse_previous_unit_texts_by_byte_range(self) -> None:
        units = (
            UnitContributionManifestWire(unit_id="component:a", pages=(_page("a", title="Ärger"),)),
            UnitContributionManifestWire(unit_id="component:b", pages=(_page("b"), _page("c", title="Ünïcode"))),
        )
        seed_root = self.path.parent.parent / "seed"
        stage_relative_path = "data/_pipeline/unit-contributions.json"
        path = seed_root / stage_relative_path
        ranges: dict[str, tuple[object, int, int]] = {}
        write_utf8_text_chunks(path, _persisted_unit_contributions_chunks(units, ranges=ranges))
        expected = "".join(_persisted_unit_contributions_chunks(units))
        self.assertEqual(path.read_text(encoding="utf-8"), expected)
        written = path.read_bytes()
        for unit in units:
            _, start, end = ranges[unit.unit_id]
            self.assertEqual(written[start:end].decode("utf-8"), _serialize_item(unit, indent="    "))

        remembered = RememberedUnitContributionsText(stage_relative_path, _file_identity(path), ranges)
        # One unit is new; the other reuses its text without serializing it.
        replaced = UnitContributionManifestWire(unit_id="component:a", pages=(_page("a", title="Neu"),))
        current = (replaced, units[1])
        serialized: list[str] = []
        from buildish_site_pipeline.staging import aggregates

        def counting(item, *, indent):
            serialized.append(item.unit_id)
            return _serialize_item(item, indent=indent)

        with (
            unittest.mock.patch.object(aggregates, "_serialize_item", side_effect=counting),
            _previous_unit_contributions(
                remembered, seed_stage_root=seed_root, stage_relative_path=stage_relative_path
            ) as previous,
        ):
            self.assertIsNotNone(previous)
            reused = "".join(_persisted_unit_contributions_chunks(current, previous=previous))
        self.assertEqual(reused, "".join(_persisted_unit_contributions_chunks(current)))
        self.assertEqual(serialized, ["component:a"])

        # A file that is no longer the one written is not used.
        path.write_text(path.read_text(encoding="utf-8") + " ", encoding="utf-8")
        with _previous_unit_contributions(
            remembered, seed_stage_root=seed_root, stage_relative_path=stage_relative_path
        ) as previous:
            self.assertIsNone(previous)

    def test_failure_while_producing_chunks_leaves_the_file_untouched(self) -> None:
        write_utf8_text_chunks(self.path, ["old\n"])

        def chunks() -> object:
            yield "new"
            raise StageIntegrityError("broken item")

        with self.assertRaises(StageIntegrityError):
            write_utf8_text_chunks(self.path, chunks())  # type: ignore[arg-type]

        self.assertEqual(self.path.read_text(encoding="utf-8"), "old\n")
        self.assertEqual(sorted(path.name for path in self.path.parent.iterdir()), ["file.json"])

    def test_symlinked_target_is_rejected(self) -> None:
        target = self.path.parent / "target.json"
        target.parent.mkdir(parents=True)
        target.write_text("x\n", encoding="utf-8")
        self.path.symlink_to(target)

        with self.assertRaises(StageIntegrityError):
            write_utf8_text_chunks(self.path, ["y\n"])

    def test_streamed_items_match_the_joined_format(self) -> None:
        for items in ([], [{"a": 1}], [{"a": 1}, _page("p", title="T")]):
            with self.subTest(count=len(items)):
                joined = '{\n  "items": [\n' + ",\n".join(_serialize_item(item, indent="    ") for item in items)
                self.assertEqual("".join(_items_chunks(items)), joined + "\n  ]\n}\n")

    def test_streamed_unit_contributions_match_the_model_dump(self) -> None:
        cases = (
            (),
            (UnitContributionManifestWire(unit_id="component:spark"),),
            (
                UnitContributionManifestWire(
                    unit_id="component:spark",
                    pages=(_page("a", title="Ä"), _page("b", version_context={"kind": "released", "nested": {"x": []}})),
                ),
                UnitContributionManifestWire(unit_id="site:pages", pages=(_page("c"),)),
            ),
        )
        for units in cases:
            with self.subTest(units=len(units)):
                expected = PersistedUnitContributionsV1(units=units).model_dump_json(
                    indent=2, exclude_none=True, by_alias=True
                )

                self.assertEqual("".join(_persisted_unit_contributions_chunks(units)), expected + "\n")


if __name__ == "__main__":
    unittest.main()
