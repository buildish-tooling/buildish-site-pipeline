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

"""Persisted build cache: one zstd-compressed JSON Lines file per partition.

The cache only saves work; correctness never depends on it. Anything that
cannot be read, or was written for another cache-model-version, is treated as
an empty partition, never as an error. A cache may come from another checkout
or a CI run, so it is untrusted input: it is decoded as plain JSON only, and
publication builds do not use it.

A partition is one component, or ``_site`` for site-level pages (component
identifiers cannot start with ``_``). After a complete run, a saved partition
keeps, for each layer the run used, exactly the entries the run used, which
keeps the cache from growing without bound. Layers the run did not touch, such
as staging layers during ``check``, are kept as they are.
"""

from __future__ import annotations

import json
import logging
import re
import tempfile
from compression import zstd
from pathlib import Path

from buildish_site_pipeline.models.enums import ExecutionProfile

# Bump whenever cached values could differ for the same key: a record format
# change, or a change in what the cached computation produces.
CACHE_MODEL_VERSION = 2

SITE_PARTITION = "_site"

_FORMAT = "buildish-site-pipeline-cache"
_CODEC = "zstd"
_HASH = "sha256"
_COMPRESSION_LEVEL = 3
_MAX_PARTITION_BYTES = 512 * 1024 * 1024
_PARTITION_SUFFIX = ".jsonl.zst"

_LOGGER = logging.getLogger(__name__)

type _EntryKey = tuple[str, str]
type _JsonValue = object
# Entries stay encoded as their JSON line until read: far smaller than the
# decoded values, and saved again unchanged.
type _EntryLine = str

# The layer and key that start every entry line, as JSON string contents.
_ENTRY_PREFIX = re.compile(r'\["((?:[^"\\]|\\.)*)","((?:[^"\\]|\\.)*)",')


def open_build_cache(*, work_root: Path, profile: ExecutionProfile, use_cache: bool) -> BuildCache:
    """Return the cache a command run uses.

    Publication runs never use it, so published output never depends on a
    cache restored from elsewhere.
    """

    if not use_cache or profile is ExecutionProfile.PUBLICATION:
        return BuildCache.disabled()
    return BuildCache(work_root / "cache")


class BuildCache:
    """Cache entries keyed by partition, layer and key."""

    def __init__(self, root: Path | None) -> None:
        self._root = root
        self._header_valid: bool | None = None
        self._loaded: dict[str, dict[_EntryKey, _EntryLine]] = {}
        self._used: dict[str, dict[_EntryKey, _EntryLine]] = {}
        self._used_layers: set[str] = set()
        self._changed: set[str] = set()
        self._partial = False

    @classmethod
    def disabled(cls) -> BuildCache:
        """Return a cache that never hits and never writes."""

        return cls(None)

    def next_run(self) -> BuildCache:
        """Return the cache for a later run in this process.

        It starts from the partitions this run loaded or saved rather than
        reading them again. Entries are keyed by what they were computed
        from, so they stay valid; which entries a run used starts empty.
        """

        run = BuildCache(self._root)
        if self._root is not None:
            run._header_valid = self._header_valid
            run._loaded = dict(self._loaded)
        return run

    @property
    def enabled(self) -> bool:
        return self._root is not None

    def get(self, partition: str, layer: str, key: str) -> _JsonValue | None:
        """Return the cached value, or ``None`` on a miss."""

        if self._root is None:
            return None
        self._used_layers.add(layer)
        line = self._partition(partition).get((layer, key))
        if line is None:
            return None
        try:
            entry = json.loads(line)
        except ValueError:
            return None
        match entry:
            case [str(), str(), value] if value is not None:
                self._used.setdefault(partition, {})[(layer, key)] = line
                return value
            case _:
                return None

    def touch(self, partition: str, layer: str, key: str) -> bool:
        """Mark an entry used without decoding it; return whether it exists.

        For callers that kept the decoded value from an earlier read.
        """

        if self._root is None:
            return False
        self._used_layers.add(layer)
        line = self._partition(partition).get((layer, key))
        if line is None:
            return False
        self._used.setdefault(partition, {})[(layer, key)] = line
        return True

    def put(self, partition: str, layer: str, key: str, value: _JsonValue) -> None:
        """Record a value computed in this run."""

        if self._root is None:
            return
        self._used_layers.add(layer)
        line = _dumps([layer, key, value])
        if self._partition(partition).get((layer, key)) != line:
            self._changed.add(partition)
        self._used.setdefault(partition, {})[(layer, key)] = line

    def mark_partial(self) -> None:
        """Record that this run did not cover the whole site."""

        self._partial = True

    def save(self, *, complete: bool = True) -> None:
        """Write the partitions this run used.

        With ``complete`` and no ``mark_partial``, the run covered the whole
        site: entries it did not use in the layers it used are dropped, and
        partitions it did not use belong to removed components and are
        deleted. Otherwise new entries are only added.
        """

        root = self._root
        if root is None:
            return
        complete = complete and not self._partial
        directory = root / "components"
        try:
            directory.mkdir(parents=True, exist_ok=True)
            self._write_header(root)
            for partition, used in self._used.items():
                loaded = self._loaded.get(partition, {})
                entries = {
                    **{
                        entry_key: value
                        for entry_key, value in loaded.items()
                        if not complete or entry_key[0] not in self._used_layers
                    },
                    **used,
                }
                if partition in self._changed or entries.keys() != loaded.keys():
                    _write_atomically(directory / f"{partition}{_PARTITION_SUFFIX}", _encode_partition(partition, entries))
                    self._loaded[partition] = entries
            self._changed.clear()
            if complete:
                for path in directory.glob(f"*{_PARTITION_SUFFIX}"):
                    if path.name.removesuffix(_PARTITION_SUFFIX) not in self._used:
                        path.unlink(missing_ok=True)
        except OSError as exc:
            _LOGGER.warning("Could not save the build cache in %s: %s", root, exc)

    def _partition(self, partition: str) -> dict[_EntryKey, _EntryLine]:
        loaded = self._loaded.get(partition)
        if loaded is None:
            loaded = self._read_partition(partition)
            self._loaded[partition] = loaded
        return loaded

    def _read_partition(self, partition: str) -> dict[_EntryKey, _EntryLine]:
        root = self._root
        if root is None or not self._header_matches(root):
            return {}
        path = root / "components" / f"{partition}{_PARTITION_SUFFIX}"
        try:
            data = path.read_bytes()
        except FileNotFoundError:
            return {}
        except OSError as exc:
            _LOGGER.debug("Ignoring unreadable build cache file %s: %s", path, exc)
            return {}
        entries = _decode_partition(partition, data)
        if entries is None:
            _LOGGER.debug("Ignoring invalid build cache file %s", path)
            return {}
        return entries

    def _header_matches(self, root: Path) -> bool:
        if self._header_valid is None:
            try:
                self._header_valid = json.loads((root / "cache.json").read_text(encoding="utf-8")) == _root_header()
            except (OSError, ValueError):
                self._header_valid = False
        return self._header_valid

    def _write_header(self, root: Path) -> None:
        if self._header_matches(root):
            return
        # Partitions written under another header are stale as a whole.
        for path in (root / "components").glob(f"*{_PARTITION_SUFFIX}"):
            path.unlink(missing_ok=True)
        _write_atomically(root / "cache.json", (json.dumps(_root_header(), sort_keys=True) + "\n").encode("utf-8"))
        self._header_valid = True


def _root_header() -> dict[str, object]:
    return {"format": _FORMAT, "cacheModelVersion": CACHE_MODEL_VERSION, "codec": _CODEC, "hash": _HASH}


def _partition_header(partition: str) -> dict[str, object]:
    return {**_root_header(), "partition": partition}


def _encode_partition(partition: str, entries: dict[_EntryKey, _EntryLine]) -> bytes:
    lines = [_dumps(_partition_header(partition))]
    lines.extend(entries[entry_key] for entry_key in sorted(entries))
    return zstd.compress(("\n".join(lines) + "\n").encode("utf-8"), level=_COMPRESSION_LEVEL)


def _decode_partition(partition: str, data: bytes) -> dict[_EntryKey, _EntryLine] | None:
    """Index entry lines by layer and key; values are decoded when read."""

    try:
        decompressor = zstd.ZstdDecompressor()
        raw = decompressor.decompress(data, max_length=_MAX_PARTITION_BYTES)
        if not decompressor.eof:
            return None
        lines = raw.decode("utf-8").splitlines()
        if not lines or json.loads(lines[0]) != _partition_header(partition):
            return None
        entries: dict[_EntryKey, _EntryLine] = {}
        for line in lines[1:]:
            prefix = _ENTRY_PREFIX.match(line)
            if prefix is None:
                return None
            entries[(_json_string(prefix[1]), _json_string(prefix[2]))] = line
    except (zstd.ZstdError, UnicodeDecodeError, ValueError):
        return None
    return entries


def _json_string(contents: str) -> str:
    return json.loads(f'"{contents}"') if "\\" in contents else contents


def _dumps(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def _write_atomically(path: Path, data: bytes) -> None:
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}.", delete=False) as handle:
        temp_path = Path(handle.name)
        try:
            handle.write(data)
        except BaseException:
            handle.close()
            temp_path.unlink(missing_ok=True)
            raise
    try:
        temp_path.replace(path)
    except BaseException:
        temp_path.unlink(missing_ok=True)
        raise
