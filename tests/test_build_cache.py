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

"""Tests for the persisted build cache store."""

from __future__ import annotations

import json
import shutil
import tempfile
import unittest
from compression import zstd
from pathlib import Path
from unittest import mock

from buildish_site_pipeline import build_cache
from buildish_site_pipeline.build_cache import BuildCache, open_build_cache
from buildish_site_pipeline.models.enums import ExecutionProfile


class BuildCacheTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / "cache"

    def _saved(self, entries: dict[tuple[str, str, str], object], *, complete: bool = True) -> None:
        cache = BuildCache(self.root)
        for (partition, layer, key), value in entries.items():
            cache.put(partition, layer, key, value)
        cache.save(complete=complete)

    def _partition_file(self, partition: str) -> Path:
        return self.root / "components" / f"{partition}.jsonl.zst"

    def test_saved_entries_are_read_back(self) -> None:
        self._saved({("comp", "scan", "k1"): {"a": [1, None, "x"]}, ("_site", "scan", "k2"): {"b": True}})

        cache = BuildCache(self.root)

        self.assertEqual(cache.get("comp", "scan", "k1"), {"a": [1, None, "x"]})
        self.assertEqual(cache.get("_site", "scan", "k2"), {"b": True})
        self.assertIsNone(cache.get("comp", "scan", "missing"))
        self.assertIsNone(cache.get("comp", "other-layer", "k1"))

    def test_keys_needing_json_escapes_are_read_back(self) -> None:
        keys = ('quote"d', "back\\slash", "tab\tnew\nline", "unicode é ✓", 'end\\"')
        self._saved({("comp", "layer\\x", key): index for index, key in enumerate(keys)})

        cache = BuildCache(self.root)

        for index, key in enumerate(keys):
            with self.subTest(key=key):
                self.assertEqual(cache.get("comp", "layer\\x", key), index)

    def test_malformed_entry_value_is_a_miss_for_that_entry_only(self) -> None:
        self._saved({("comp", "scan", "a"): 1, ("comp", "scan", "c"): 3})
        header, *entries = zstd.decompress(self._partition_file("comp").read_bytes()).splitlines()
        lines = [header, *entries[:1], b'["scan","b",{broken', b'["scan","n",null]', *entries[1:]]
        self._partition_file("comp").write_bytes(zstd.compress(b"\n".join(lines) + b"\n"))

        cache = BuildCache(self.root)

        self.assertEqual((cache.get("comp", "scan", "a"), cache.get("comp", "scan", "c")), (1, 3))
        self.assertIsNone(cache.get("comp", "scan", "b"))
        self.assertIsNone(cache.get("comp", "scan", "n"))

    def test_save_keeps_only_entries_used_by_the_run(self) -> None:
        self._saved({("comp", "scan", "old"): 1, ("comp", "scan", "kept"): 2})
        cache = BuildCache(self.root)
        cache.get("comp", "scan", "kept")
        cache.put("comp", "scan", "new", 3)
        cache.save(complete=True)

        reread = BuildCache(self.root)

        self.assertIsNone(reread.get("comp", "scan", "old"))
        self.assertEqual(reread.get("comp", "scan", "kept"), 2)
        self.assertEqual(reread.get("comp", "scan", "new"), 3)

    def test_next_run_starts_from_loaded_partitions_with_no_entries_used(self) -> None:
        self._saved({("comp", "scan", "old"): 1, ("comp", "scan", "kept"): 2})
        first = BuildCache(self.root)
        self.assertEqual(first.get("comp", "scan", "kept"), 2)
        first.put("other", "scan", "new", 3)
        first.save(complete=True)

        second = first.next_run()
        with mock.patch.object(BuildCache, "_read_partition", side_effect=AssertionError("read again")):
            self.assertEqual(second.get("comp", "scan", "kept"), 2)
            self.assertEqual(second.get("other", "scan", "new"), 3)
        self.assertIsNone(second.get("comp", "scan", "old"))
        second.save(complete=True)

        # Only what the later run used is kept.
        reread = BuildCache(self.root)
        self.assertIsNone(reread.get("comp", "scan", "old"))
        self.assertEqual((reread.get("comp", "scan", "kept"), reread.get("other", "scan", "new")), (2, 3))
        self.assertFalse(BuildCache.disabled().next_run().enabled)

    def test_next_run_after_a_header_change_reads_partitions_saved_since(self) -> None:
        with mock.patch.object(build_cache, "CACHE_MODEL_VERSION", build_cache.CACHE_MODEL_VERSION + 1):
            self._saved({("comp", "scan", "k"): 1})
        first = BuildCache(self.root)
        self.assertIsNone(first.get("comp", "scan", "k"))
        first.put("comp", "scan", "k", 2)
        first.save(complete=True)
        self._saved({("comp", "scan", "k"): 2, ("late", "scan", "k"): 4}, complete=False)

        self.assertEqual(first.next_run().get("late", "scan", "k"), 4)

    def test_complete_save_keeps_layers_the_run_did_not_use(self) -> None:
        self._saved({("comp", "scan", "old"): 1, ("comp", "frontMatter", "page"): 2})
        cache = BuildCache(self.root)
        cache.put("comp", "scan", "new", 3)
        cache.save(complete=True)

        reread = BuildCache(self.root)

        self.assertIsNone(reread.get("comp", "scan", "old"))
        self.assertEqual(reread.get("comp", "frontMatter", "page"), 2)

    def test_incomplete_save_only_adds_entries(self) -> None:
        self._saved({("comp", "scan", "old"): 1, ("removed", "scan", "k"): 2})
        for name, save in (
            ("not complete", lambda cache: cache.save(complete=False)),
            ("marked partial", lambda cache: (cache.mark_partial(), cache.save())),
        ):
            with self.subTest(name):
                cache = BuildCache(self.root)
                cache.put("comp", "scan", name, 3)
                save(cache)

                reread = BuildCache(self.root)
                self.assertEqual(reread.get("comp", "scan", "old"), 1)
                self.assertEqual(reread.get("comp", "scan", name), 3)
                self.assertTrue(self._partition_file("removed").exists())

    def test_saving_twice_writes_entries_added_in_between(self) -> None:
        cache = BuildCache(self.root)
        cache.put("comp", "scan", "first", 1)
        cache.save()
        cache.put("comp", "frontMatter", "second", 2)
        cache.save()

        reread = BuildCache(self.root)

        self.assertEqual(reread.get("comp", "scan", "first"), 1)
        self.assertEqual(reread.get("comp", "frontMatter", "second"), 2)

    def test_unused_partitions_are_removed_only_after_a_complete_run(self) -> None:
        self._saved({("removed", "scan", "k"): 1, ("comp", "scan", "k"): 2})

        partial = BuildCache(self.root)
        partial.get("comp", "scan", "k")
        partial.save(complete=False)
        self.assertTrue(self._partition_file("removed").exists())

        complete = BuildCache(self.root)
        complete.get("comp", "scan", "k")
        complete.save(complete=True)
        self.assertFalse(self._partition_file("removed").exists())
        self.assertTrue(self._partition_file("comp").exists())

    def test_unchanged_partition_is_not_rewritten(self) -> None:
        self._saved({("comp", "scan", "k"): 1})
        cache = BuildCache(self.root)
        cache.get("comp", "scan", "k")
        cache.put("comp", "scan", "k", 1)

        with mock.patch.object(build_cache, "_write_atomically") as write:
            cache.save(complete=True)

        write.assert_not_called()

    def test_saved_files_are_deterministic(self) -> None:
        entries = {("comp", "scan", key): {"n": index} for index, key in enumerate(("b", "a", "c"))}
        self._saved(entries)
        first = self._partition_file("comp").read_bytes()
        shutil.rmtree(self.root)
        self._saved(dict(reversed(entries.items())))

        self.assertEqual(self._partition_file("comp").read_bytes(), first)

    def test_unusable_partition_files_are_empty_partitions(self) -> None:
        self._saved({("comp", "scan", "k"): 1, ("other", "scan", "k"): 2})
        valid = zstd.decompress(self._partition_file("comp").read_bytes())
        header, entry = valid.splitlines()
        variants = {
            "not zstd": b"not a cache file",
            "truncated": self._partition_file("comp").read_bytes()[:-4],
            "not JSON": zstd.compress(header + b"\n{broken\n"),
            "entry not a triple": zstd.compress(header + b'\n["scan","k"]\n'),
            "null value": zstd.compress(header + b'\n["scan","k",null]\n'),
            "other partition": self._partition_file("other").read_bytes(),
            "no header": zstd.compress(entry + b"\n"),
        }
        for name, data in variants.items():
            with self.subTest(name):
                self._partition_file("comp").write_bytes(data)

                self.assertIsNone(BuildCache(self.root).get("comp", "scan", "k"))

    def test_other_cache_model_version_is_an_empty_cache_and_replaced_on_save(self) -> None:
        self._saved({("comp", "scan", "k"): 1, ("stale", "scan", "k"): 2})

        with mock.patch.object(build_cache, "CACHE_MODEL_VERSION", build_cache.CACHE_MODEL_VERSION + 1):
            cache = BuildCache(self.root)
            self.assertIsNone(cache.get("comp", "scan", "k"))
            cache.put("comp", "scan", "k", 3)
            cache.save(complete=False)

            self.assertFalse(self._partition_file("stale").exists())
            self.assertEqual(BuildCache(self.root).get("comp", "scan", "k"), 3)
            header = json.loads((self.root / "cache.json").read_text(encoding="utf-8"))
            self.assertEqual(header["cacheModelVersion"], build_cache.CACHE_MODEL_VERSION)

    def test_missing_or_invalid_root_header_is_an_empty_cache(self) -> None:
        self._saved({("comp", "scan", "k"): 1})
        for content in (None, "{}", "not json"):
            with self.subTest(content=content):
                header = self.root / "cache.json"
                if content is None:
                    header.unlink(missing_ok=True)
                else:
                    header.write_text(content, encoding="utf-8")

                self.assertIsNone(BuildCache(self.root).get("comp", "scan", "k"))

    def test_moved_cache_directory_still_hits(self) -> None:
        self._saved({("comp", "scan", "k"): 1})
        moved = self.root.parent / "elsewhere" / "cache"
        shutil.copytree(self.root, moved)

        self.assertEqual(BuildCache(moved).get("comp", "scan", "k"), 1)

    def test_save_failure_is_not_an_error(self) -> None:
        self.root.parent.mkdir(parents=True, exist_ok=True)
        self.root.write_text("a file where the cache directory belongs", encoding="utf-8")
        cache = BuildCache(self.root)
        cache.put("comp", "scan", "k", 1)

        with self.assertLogs(build_cache.__name__, level="WARNING"):
            cache.save(complete=True)

    def test_disabled_cache_never_hits_or_writes(self) -> None:
        cache = BuildCache.disabled()
        cache.put("comp", "scan", "k", 1)
        cache.save(complete=True)

        self.assertFalse(cache.enabled)
        self.assertIsNone(cache.get("comp", "scan", "k"))

    def test_publication_profile_and_no_cache_disable_the_cache(self) -> None:
        work_root = self.root.parent / ".site-pipeline-work"

        self.assertTrue(open_build_cache(work_root=work_root, profile=ExecutionProfile.LOCAL, use_cache=True).enabled)
        self.assertFalse(open_build_cache(work_root=work_root, profile=ExecutionProfile.LOCAL, use_cache=False).enabled)
        self.assertFalse(
            open_build_cache(work_root=work_root, profile=ExecutionProfile.PUBLICATION, use_cache=True).enabled
        )


if __name__ == "__main__":
    unittest.main()
