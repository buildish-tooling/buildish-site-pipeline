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

"""Helpers for enumerating source-tree files without escaping declared roots."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
import os

from buildish_site_pipeline.cli.errors import StageIntegrityError


def iter_source_tree_files(
    *,
    source_root: Path,
    exclusions: tuple[str, ...] = (".git",),
    snapshot_paths: tuple[str, ...] = (),
) -> Iterator[tuple[Path, Path]]:
    """Yield contained files, pruning context-owned and bookkeeping subtrees."""
    snapshot_files = {Path(item) for item in snapshot_paths}
    excluded = {Path(item).as_posix() for item in exclusions}
    if "." in excluded:
        # Every entry is below the root, so the root's exclusion covers all.
        return
    normalized_root = source_root.resolve(strict=False)
    relative_dirs: dict[Path, Path] = {}
    for directory, dirnames, filenames in os.walk(source_root, followlinks=False):
        current = Path(directory)
        relative_dir = relative_dirs.pop(current, Path())
        for name in sorted(dirnames + filenames):
            source_path = current / name
            relative = relative_dir / name
            # Excluded ancestors were pruned, so an exact match suffices.
            if relative.as_posix() in excluded:
                if name in dirnames:
                    dirnames.remove(name)
                continue
            # The walk does not enter symlinked directories, so only a symlink
            # itself can resolve elsewhere than below the resolved root.
            is_link = source_path.is_symlink()
            resolved = source_path.resolve(strict=False) if is_link else normalized_root / relative
            if resolved in snapshot_files:
                if name in dirnames:
                    dirnames.remove(name)
                continue
            if is_link and not resolved.is_relative_to(normalized_root):
                raise StageIntegrityError(
                    f"Source path escapes declared root after symlink resolution: {source_path}"
                )
            if name in filenames:
                yield source_path, relative
            elif not is_link:
                relative_dirs[source_path] = relative
        dirnames.sort()
