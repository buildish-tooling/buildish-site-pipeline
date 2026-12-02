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

"""Coordinator-owned destination claims for pages, copied files and reservations."""

from __future__ import annotations

import os
import stat
import time
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from ..cli.errors import StageIntegrityError
from ..models.enums import ContextAction
from ..models.emitted.staged_front_matter import PipelineComponentFrontMatter
from ..planning.types import ResolvedSiteConfig, SelectedVersionContext
from ..public_paths import join_public_path, normalize_public_path
from .front_matter import detect_locale, is_page_path, public_page_path
from .ownership import source_root_for_context
from .publication_paths import (
    can_share_context_route,
    public_path_for_context,
    stage_root_for_public_path,
    target_id_for_context,
)
from .source_tree import iter_source_tree_files
from .worker_protocol import (
    LocalizationWire,
    StagedPageContributionWire,
    WorkerSpecWire,
)
from ..planning.types import ResolvedLocalizationPolicy

_MAX_DESTINATION_CLAIMS = 100_000
# Covers coarse file-system timestamps and the kernel's coarse clock.
_SETTLED_NS = 2_000_000_000


@dataclass(frozen=True, slots=True)
class DestinationClaim:
    """One producer's concrete file or reserved public surface."""

    producer: str
    source: str
    public_path: str
    origin: str | None = None
    stage_path: Path | None = None
    page: bool = False
    locale: str | None = None
    kind: str = "file"
    artifact_key: str | None = None
    unit_id: str | None = None
    context: SelectedVersionContext | None = None
    artifact_routing: str = "shared"

    @property
    def output_path(self) -> str:
        path = normalize_public_path(self.public_path, trailing_slash=False)
        if (
            self.page or self.kind in {"alias", "redirect"}
        ) and not path.lower().endswith((".html", ".htm")):
            return join_public_path(path, "index.html", trailing_slash=False)
        return path


def _tree_claims(
    source: Path | None,
    stage: Path,
    public: str,
    producer: str,
    *,
    origin: str | None = None,
    pages: bool = False,
    localization: ResolvedLocalizationPolicy | LocalizationWire | None = None,
    exclusions: tuple[str, ...] = (".git",),
    snapshots: tuple[str, ...] = (),
    artifact_key: str | None = None,
    unit_id: str | None = None,
) -> Iterable[DestinationClaim]:
    if source is None:
        return
    for source_path, relative in iter_source_tree_files(
        source_root=source,
        exclusions=exclusions,
        snapshot_paths=snapshots,
    ):
        page = pages and is_page_path(source_path)
        locale, _, routed = (
            detect_locale(relative, localization) if page else (None, False, relative)
        )
        path = (
            public_page_path(public, routed)
            if page
            else join_public_path(public, relative.as_posix(), trailing_slash=False)
        )
        yield DestinationClaim(
            producer,
            str(source_path),
            path,
            origin,
            stage / relative,
            page,
            locale,
            artifact_key=artifact_key,
            unit_id=unit_id,
        )


class ClaimsMemo:
    """Claims and validation results kept across collections in one process.

    A source tree's claims depend on its entry names and kinds only, and
    adding, removing or renaming an entry changes its directory's
    modification and change time. A tree's claims are reused while every
    directory in it has the same inode and times. Trees with symlinks are
    not remembered, since a symlink's target can change without changing
    a directory, nor are trees with a directory changed within the
    timestamp granularity.
    """

    def __init__(self) -> None:
        self._trees: dict[
            tuple[str, str, str], tuple[tuple[object, ...], tuple[tuple[str, int, int, int], ...], tuple[DestinationClaim, ...]]
        ] = {}
        self._validated: tuple[DestinationClaim, ...] | None = None

    def tree_claims(
        self,
        source: Path | None,
        stage: Path,
        public: str,
        producer: str,
        **options: Any,
    ) -> tuple[DestinationClaim, ...]:
        if source is None:
            return ()
        key = (producer, str(source), str(stage))
        arguments = (public, tuple(sorted(options.items(), key=lambda item: item[0])))
        signature = _tree_signature(source, options.get("exclusions", (".git",)))
        remembered = self._trees.get(key)
        if (
            remembered is not None
            and signature is not None
            and remembered[0] == arguments
            and remembered[1] == signature
        ):
            return remembered[2]
        claims = tuple(_tree_claims(source, stage, public, producer, **options))
        if signature is not None:
            self._trees[key] = (arguments, signature, claims)
        else:
            self._trees.pop(key, None)
        return claims

    def validate(self, claims: tuple[DestinationClaim, ...]) -> None:
        """``validate_destination_claims``, skipped for the last validated claims.

        Reused trees return the same claim objects, so comparing with the
        last validated claims is cheap when nothing changed.
        """

        if claims == self._validated:
            return
        validate_destination_claims(claims)
        self._validated = claims


def _tree_signature(
    source: Path, exclusions: tuple[str, ...]
) -> tuple[tuple[str, int, int, int], ...] | None:
    """Return each directory's relative path, inode and times, or ``None`` when
    the tree has a symlink, cannot be read, or changed too recently."""

    excluded = {Path(item).as_posix() for item in exclusions}
    settled_before = time.time_ns() - _SETTLED_NS
    signature: list[tuple[str, int, int, int]] = []
    pending = [(str(source), "")]
    try:
        while pending:
            directory, relative = pending.pop()
            status = Path(directory).lstat()
            if stat.S_ISLNK(status.st_mode) or max(status.st_mtime_ns, status.st_ctime_ns) >= settled_before:
                return None
            signature.append((relative, status.st_ino, status.st_mtime_ns, status.st_ctime_ns))
            with os.scandir(directory) as entries:
                for entry in entries:
                    entry_relative = relative + entry.name
                    if entry_relative in excluded:
                        continue
                    if entry.is_symlink():
                        return None
                    if entry.is_dir(follow_symlinks=False):
                        pending.append((entry.path, entry_relative + "/"))
    except OSError:
        return None
    signature.sort()
    return tuple(signature)


def collect_destination_claims(
    site: ResolvedSiteConfig,
    contexts: Iterable[SelectedVersionContext],
    snapshot_paths: tuple[Path, ...] = (),
    memo: ClaimsMemo | None = None,
) -> tuple[DestinationClaim, ...]:
    """Enumerate actual owned inputs without trusting worker or retained labels.

    With a ``memo``, a source tree whose directories are unchanged since an
    earlier collection in this process yields that collection's claims.
    """
    snapshots = tuple(str(path) for path in snapshot_paths)
    claims: list[DestinationClaim] = []
    tree_claims = memo.tree_claims if memo is not None else _tree_claims

    def add(items: Iterable[DestinationClaim]) -> None:
        for item in items:
            if len(claims) >= _MAX_DESTINATION_CLAIMS:
                raise StageIntegrityError(
                    "Destination claim inventory exceeds its safety ceiling; validation is incomplete"
                )
            claims.append(item)

    add(
        tree_claims(
            site.site_pages_root,
            Path("content/site"),
            "/site/",
            "site-pages",
            pages=True,
            snapshots=snapshots,
        )
    )
    add(
        tree_claims(
            site.site_assets_root,
            Path("static/site"),
            "/site/",
            "site-assets",
            snapshots=snapshots,
        )
    )
    for asset in site.vendor_assets:
        add(
            tree_claims(
                asset.source_path,
                Path("static/site/vendor") / asset.key,
                f"/site/vendor/{asset.key}/",
                f"vendor:{asset.key}",
                snapshots=snapshots,
            )
        )
    components = {component.slug: component for component in site.components}
    for component in site.components:
        publication = component.publication
        origin = publication.origin.key
        unit_id = f"component:{component.slug}"
        add(
            tree_claims(
                component.pages_root,
                stage_root_for_public_path("content", publication.component_path),
                publication.component_path,
                f"{unit_id}:pages",
                origin=origin,
                pages=True,
                localization=component.localization,
                snapshots=snapshots,
                unit_id=unit_id,
            )
        )
        add(
            tree_claims(
                component.assets_root,
                stage_root_for_public_path("static", publication.assets_path),
                publication.assets_path,
                f"{unit_id}:assets",
                origin=origin,
                snapshots=snapshots,
            )
        )
        for alias in publication.aliases:
            add(
                (
                    DestinationClaim(
                        f"alias:{component.slug}:{alias.path}",
                        str(component.metadata_file),
                        str(alias.path),
                        alias.origin or origin,
                        kind="alias",
                    ),
                )
            )
        for redirect in publication.redirects:
            add(
                (
                    DestinationClaim(
                        f"redirect:{component.slug}:{redirect.from_path}",
                        str(component.metadata_file),
                        str(redirect.from_path),
                        redirect.from_origin or origin,
                        kind="redirect",
                    ),
                )
            )
        mount_groups = [(unit_id, component.authored.mounts or ())]
        mount_groups.extend(
            (f"artifact:{component.slug}:{artifact.key}", artifact.binding.mounts or ())
            for artifact in component.artifacts
            if artifact.binding is not None
        )
        for owner, mounts in mount_groups:
            for index, mount in enumerate(mounts):
                add(
                    (
                        DestinationClaim(
                            f"mount:{owner}:{index}",
                            str(mount.source),
                            str(mount.mount_path),
                            origin,
                            kind="mount",
                        ),
                    )
                )
    for context in contexts:
        component = components[context.component_slug]
        public = public_path_for_context(component.publication, context)
        origin = component.publication.origin.key
        producer = target_id_for_context(context)
        unit_id = f"component:{component.slug}"
        add(
            (
                DestinationClaim(
                    producer,
                    str(context.docs_root),
                    public,
                    origin,
                    kind="redirect"
                    if context.action is ContextAction.REDIRECT
                    else "context",
                    context=context,
                    artifact_routing=component.publication.artifact_routing,
                ),
            )
        )
        content_root = stage_root_for_public_path("content", public)
        if context.action is ContextAction.NOTICE:
            add(
                (
                    DestinationClaim(
                        producer,
                        "generated withdrawal notice",
                        normalize_public_path(public, trailing_slash=False),
                        origin,
                        content_root / "index.md",
                        page=True,
                        artifact_key=context.artifact_key,
                        unit_id=unit_id,
                    ),
                )
            )
        elif context.action is ContextAction.DOCS:
            if context.release_notes is not None:
                add(
                    (
                        _release_notes_claim(
                            producer,
                            public,
                            content_root,
                            context.release_notes.segment,
                            origin=origin,
                            artifact_key=context.artifact_key,
                            unit_id=unit_id,
                        ),
                    )
                )
            add(
                tree_claims(
                    source_root_for_context(context.docs_root, context),
                    content_root,
                    public,
                    producer,
                    origin=origin,
                    pages=True,
                    localization=component.localization,
                    exclusions=context.source_exclusions,
                    snapshots=snapshots,
                    artifact_key=context.artifact_key,
                    unit_id=unit_id,
                )
            )
            add(
                tree_claims(
                    source_root_for_context(context.assets_root, context),
                    stage_root_for_public_path("static", public),
                    public,
                    producer + ":assets",
                    origin=origin,
                    exclusions=context.source_exclusions,
                    snapshots=snapshots,
                )
            )
    return tuple(claims)


def _release_notes_claim(
    producer: str,
    public: str,
    content_root: Path,
    segment: str,
    *,
    origin: str | None = None,
    artifact_key: str | None = None,
    unit_id: str | None = None,
) -> DestinationClaim:
    return DestinationClaim(
        producer,
        "generated release notes",
        public_page_path(public, Path(segment) / "index.md"),
        origin,
        content_root / segment / "index.md",
        page=True,
        kind="release-notes",
        artifact_key=artifact_key,
        unit_id=unit_id,
    )


def _conflict(
    first: DestinationClaim, second: DestinationClaim, path: str
) -> StageIntegrityError:
    return StageIntegrityError(
        f"Destination conflict at {path}: {first.producer} ({first.source}) and {second.producer} ({second.source})"
    )


def validate_destination_claims(claims: Iterable[DestinationClaim]) -> None:
    """Reject ambiguous files, rendered URLs and reserved mount subtrees."""
    claims = tuple(claims)
    files = [claim for claim in claims if claim.stage_path is not None]
    routes = [claim for claim in claims if claim.kind in {"alias", "redirect"}]
    contexts: dict[tuple[str | None, str], list[DestinationClaim]] = {}
    for claim in claims:
        if claim.context is None:
            continue
        context_key = (
            claim.origin,
            normalize_public_path(claim.public_path, trailing_slash=False).lower(),
        )
        previous = contexts.setdefault(context_key, [])
        for other in previous:
            if other.context is not None and not can_share_context_route(
                claim.artifact_routing, other.context, claim.context
            ):
                raise _conflict(other, claim, claim.public_path)
        previous.append(claim)
    stage_paths: dict[str, DestinationClaim] = {}
    for claim in files:
        if claim.stage_path is None:
            continue
        key = claim.stage_path.as_posix().casefold()
        if key in stage_paths:
            raise _conflict(stage_paths[key], claim, key)
        stage_paths[key] = claim
    for key, claim in stage_paths.items():
        for parent in _parent_strings(key):
            if parent in stage_paths:
                raise _conflict(stage_paths[parent], claim, key)

    # A page is a container in pretty URLs, but renders to an actual index file.
    # Compare rendered filenames to catch content/static file-vs-directory claims.
    outputs: dict[str, list[DestinationClaim]] = {}
    for claim in (*files, *routes):
        outputs.setdefault(claim.output_path.casefold(), []).append(claim)
    for path, group in outputs.items():
        candidates = list(group)
        for parent in _parent_strings(path):
            candidates.extend(outputs.get(parent, ()))
        for claim in group:
            for other in candidates:
                if other is claim or not _same_origin(other, claim):
                    continue
                if (
                    other.page
                    and claim.page
                    and other.locale
                    and claim.locale
                    and other.locale != claim.locale
                ):
                    continue
                raise _conflict(other, claim, path)
    # Generated notes render as a leaf page; nothing else may live at or beneath it.
    # Index the notes routes once so each claim only walks its own parent paths.
    notes_routes: dict[str, list[DestinationClaim]] = {}
    for notes in files:
        if notes.kind == "release-notes":
            root = normalize_public_path(notes.public_path, trailing_slash=False).casefold()
            notes_routes.setdefault(root, []).append(notes)
    if notes_routes:
        for other in (*files, *routes):
            path = normalize_public_path(other.public_path, trailing_slash=False).casefold()
            for candidate in (path, *_parent_strings(path)):
                for notes in notes_routes.get(candidate, ()):
                    if notes is not other and _same_origin(notes, other):
                        raise _conflict(notes, other, path)
    reservations = [claim for claim in claims if claim.kind == "mount"]
    for index, mount in enumerate(reservations):
        root = normalize_public_path(mount.public_path, trailing_slash=False).casefold()
        for other in (
            *files,
            *routes,
            *reservations[index + 1 :],
            *(claim for claim in claims if claim.kind == "context"),
        ):
            if not _same_origin(mount, other):
                continue
            path = normalize_public_path(
                other.public_path, trailing_slash=False
            ).casefold()
            if (
                _within(path, root)
                or (other.kind in {"mount", "redirect"} and _within(root, path))
                or (
                    other.stage_path is not None
                    and _within(root, other.output_path.casefold())
                )
            ):
                raise _conflict(mount, other, path)


def _parent_strings(path: str) -> list[str]:
    """``[str(parent) for parent in PurePosixPath(path).parents]``, without
    ``Sequence`` iteration over path objects."""

    pure = PurePosixPath(path)
    if pure.anchor == "//":
        return [str(parent) for parent in pure.parents]
    current = str(pure)
    parents: list[str] = []
    while (cut := current.rfind("/")) > 0:
        current = current[:cut]
        parents.append(current)
    if cut == 0 and current != "/":
        parents.append("/")
    elif cut < 0 and current != ".":
        parents.append(".")
    return parents


def _within(path: str, root: str) -> bool:
    return path == root or path.startswith(root.rstrip("/") + "/")


def _same_origin(first: DestinationClaim, second: DestinationClaim) -> bool:
    return (
        first.origin is None or second.origin is None or first.origin == second.origin
    )


def reconcile_candidate_files(
    root: Path,
    claims: tuple[DestinationClaim, ...],
    pages: Iterable[StagedPageContributionWire],
) -> None:
    """Directory ownership cannot vouch for unmanifested retained descendants."""
    expected = {
        claim.stage_path.as_posix(): claim for claim in claims if claim.stage_path is not None
    }
    actual: set[str] = set()
    for tree in ("content", "static"):
        for path in _candidate_files(root / tree, tree):
            if path not in expected:
                raise StageIntegrityError(
                    f"Unexpected candidate file without a current producer: {path}"
                )
            actual.add(path)
    missing = expected.keys() - actual
    if missing:
        raise StageIntegrityError(f"Missing claimed candidate file: {min(Path(path) for path in missing)}")
    seen: set[str] = set()
    for page in pages:
        path = page.stage_relative_path
        if path not in expected:
            # Claims use normalized paths; contributions may spell them differently.
            path = Path(path).as_posix()
        claim = expected.get(path)
        if path in seen:
            raise StageIntegrityError(
                f"Duplicate page contribution destination: {path}"
            )
        if (
            claim is None
            or not claim.page
            or claim.artifact_key != page.artifact_key
            or claim.public_path != page.public_path
        ):
            raise StageIntegrityError(
                f"Page contribution does not match its owned destination claim: {path}"
            )
        seen.add(path)
    missing_pages = {
        path
        for path, claim in expected.items()
        if claim.page and claim.unit_id is not None
    } - seen
    if missing_pages:
        raise StageIntegrityError(
            f"Missing owned page contribution: {min(Path(path) for path in missing_pages)}"
        )


def _candidate_files(root: Path, prefix: str) -> Iterable[str]:
    """Yield the stage-relative path of every file below ``root``.

    Publication rejects symlinks in a stage tree, so they are rejected here
    as well.
    """

    pending = [(str(root), prefix)]
    while pending:
        directory, relative = pending.pop()
        try:
            entries = list(os.scandir(directory))
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise StageIntegrityError(f"Could not inspect candidate stage directory {directory}: {exc}") from exc
        for entry in entries:
            path = f"{relative}/{entry.name}"
            if entry.is_symlink():
                raise StageIntegrityError(f"Stage tree must not contain symlinks: {path}")
            if entry.is_dir(follow_symlinks=False):
                pending.append((entry.path, path))
            else:
                yield path


def validate_component_worker_claims(spec: WorkerSpecWire) -> None:
    """Guard same-unit writes using current producers, including seeded outputs."""
    claims: list[DestinationClaim] = []
    publication = spec.component_publication
    if publication is not None:
        claims.extend(
            _tree_claims(
                Path(spec.component_pages_source)
                if spec.component_pages_source
                else None,
                Path(spec.component_pages_stage_root or ""),
                publication.path,
                "component-pages",
                pages=True,
                localization=spec.localization,
                snapshots=spec.snapshot_paths,
            )
        )
    assets_public = (
        PipelineComponentFrontMatter.model_validate(
            spec.component_front_matter
        ).publication.paths.assets
        if spec.component_front_matter is not None
        else "/"
    )
    claims.extend(
        _tree_claims(
            Path(spec.component_assets_source)
            if spec.component_assets_source
            else None,
            Path(spec.component_assets_stage_root or ""),
            assets_public,
            "component-assets",
            snapshots=spec.snapshot_paths,
        )
    )
    for context in spec.contexts:
        content = Path(context.content_stage_root)
        if context.action == "notice":
            claims.append(
                DestinationClaim(
                    context.context_id,
                    "generated withdrawal notice",
                    context.publication.path,
                    stage_path=content / "index.md",
                    page=True,
                )
            )
        elif context.action == "docs":
            if context.release_notes_segment is not None:
                claims.append(
                    _release_notes_claim(
                        context.context_id,
                        context.publication.path,
                        content,
                        context.release_notes_segment,
                    )
                )
            claims.extend(
                _tree_claims(
                    Path(context.source_docs_root)
                    if context.source_docs_root
                    else None,
                    content,
                    context.publication.path,
                    context.context_id,
                    pages=True,
                    localization=spec.localization,
                    exclusions=context.source_exclusions,
                    snapshots=spec.snapshot_paths,
                )
            )
            claims.extend(
                _tree_claims(
                    Path(context.source_assets_root)
                    if context.source_assets_root
                    else None,
                    Path(context.static_stage_root),
                    context.publication.path,
                    context.context_id + ":assets",
                    exclusions=context.source_exclusions,
                    snapshots=spec.snapshot_paths,
                )
            )
    validate_destination_claims(claims)
