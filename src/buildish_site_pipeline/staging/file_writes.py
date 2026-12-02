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

"""Helpers for writing visible stage files without needless byte-identical churn."""

from __future__ import annotations

from collections.abc import Iterable
import filecmp
import shutil
from pathlib import Path
import tempfile

from buildish_site_pipeline.cli.errors import StageIntegrityError


def copy_file_replacing(source: Path, destination: Path) -> None:
    """Copy ``source`` to a new file at ``destination``.

    An existing destination is unlinked first: a seeded stage file may be
    a hard link shared with the published stage, which copying over it
    would change as well.
    """

    destination.unlink(missing_ok=True)
    shutil.copy2(source, destination)


def write_utf8_text_file(path: Path, text: str) -> bool:
    """Write one UTF-8 text file atomically unless the existing bytes already match.

    The file is not fsynced: stage files are regenerable, and stage publication
    syncs the manifest and stage directories once after the atomic swap.
    """

    path.parent.mkdir(parents=True, exist_ok=True)
    if _existing_text_matches(path=path, text=text):
        return False
    temp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as temp_file:
            temp_file.write(text)
            temp_path = Path(temp_file.name)
        temp_path.replace(path)
    except OSError as exc:
        raise StageIntegrityError(
            f"Could not write stage text file {path}: {exc}"
        ) from exc
    finally:
        if temp_path is not None and temp_path.exists():
            temp_path.unlink(missing_ok=True)
    return True


def write_utf8_text_chunks(path: Path, chunks: Iterable[str]) -> bool:
    """``write_utf8_text_file`` for text produced in chunks, never held whole."""

    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists() and (path.is_symlink() or not path.is_file()):
        raise StageIntegrityError(f"Stage text output must be a normal file: {path}")
    temp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as temp_file:
            temp_path = Path(temp_file.name)
            temp_file.writelines(chunks)
        if path.exists() and filecmp.cmp(temp_path, path, shallow=False):
            return False
        temp_path.replace(path)
    except OSError as exc:
        raise StageIntegrityError(
            f"Could not write stage text file {path}: {exc}"
        ) from exc
    finally:
        if temp_path is not None and temp_path.exists():
            temp_path.unlink(missing_ok=True)
    return True


def _existing_text_matches(*, path: Path, text: str) -> bool:
    if not path.exists():
        return False
    if path.is_symlink() or not path.is_file():
        raise StageIntegrityError(f"Stage text output must be a normal file: {path}")
    try:
        return path.read_text(encoding="utf-8") == text
    except OSError as exc:
        raise StageIntegrityError(
            f"Could not read existing stage text file {path}: {exc}"
        ) from exc
