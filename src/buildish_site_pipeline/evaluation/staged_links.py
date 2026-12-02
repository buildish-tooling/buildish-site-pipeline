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

"""Validate authored internal page links against resolved staged public routes."""

from __future__ import annotations

from pathlib import Path, PurePosixPath
from urllib.parse import urljoin, urlsplit

from buildish_site_pipeline.models.enums import DiagnosticSeverity, LinkCheckMode, RecordKind
from buildish_site_pipeline.page_support import (
    SUPPORTED_PAGE_EXTENSIONS,
    strips_suffix_in_pretty_route,
)
from buildish_site_pipeline.public_paths import normalize_public_path
from buildish_site_pipeline.planning.types import (
    PlanningEvaluation,
    ResolvedLinkCheckPolicy,
)
from buildish_site_pipeline.staging.front_matter import public_page_path
from buildish_site_pipeline.staging.publication_paths import public_path_for_context

from . import diagnostic_codes
from .collector import DiagnosticCollector
from .types import (
    EvaluationMemo,
    ExtractedLinkReference,
    InventoryPage,
    PageInventory,
    RememberedLinkChecks,
    RememberedPageLinks,
)


def validate_staged_links(
    *,
    planning: PlanningEvaluation,
    page_inventory: PageInventory,
    collector: DiagnosticCollector,
    memo: EvaluationMemo | None = None,
) -> None:
    """Warn when authored internal page links do not resolve to any known page route.

    With a ``memo``, a page whose links, route base, known routes and check
    settings equal an earlier check's reuses that check's findings.
    """

    policy = planning.site.link_checks
    if policy is None or not policy.enabled:
        return

    previous = memo.link_checks if memo is not None else None
    prior_pages = previous.pages if previous is not None and previous.mode is policy.mode else {}
    # Each page's route and resolution base, reused while its routed path
    # and base are unchanged.
    priors: list[RememberedPageLinks | None] = []
    page_paths: list[str] = []
    base_paths: list[str] = []
    for page in page_inventory.pages:
        prior = prior_pages.get((page.input_id, page.relative_path))
        if (
            prior is not None
            and prior.routed_relative_path == page.routed_relative_path
            and prior.base_public_path == page.base_public_path
        ):
            page_path, base_path = prior.page_path, prior.base_path
        else:
            prior = None
            page_path = _page_public_path(page, mode=policy.mode)
            base_path = _resolution_base_path(page=page, mode=policy.mode, current_path=page_path)
        priors.append(prior)
        page_paths.append(page_path)
        base_paths.append(base_path)
    known_paths = set(page_paths)
    components = {component.slug: component for component in planning.site.components}
    known_paths.update(
        _normalize_public_path(
            public_path_for_context(components[item.component_slug].publication, item)
        )
        for item in planning.selected_versions.contexts
        if item.action.value in {"notice", "redirect"}
    )
    if policy.mode is LinkCheckMode.FILE_HTML:
        known_paths.update(
            _normalize_public_path(
                public_path_for_context(
                    components[item.component_slug].publication, item
                )
                + "index.html"
            )
            for item in planning.selected_versions.contexts
            if item.action.value in {"notice", "redirect"}
        )
    omitted_identities = {
        (item.component_slug, item.artifact_key, item.version)
        for item in planning.context_dispositions
        if item.action.value == "omit" and item.reason == "snapshot-absent"
    }
    omitted_roots = tuple(
        public_path_for_context(components[item.component_slug].publication, item)
        for item in planning.desired_versions
        if item.kind is RecordKind.RELEASED and (item.component_slug, item.artifact_key, item.version) in omitted_identities
    )
    settings = (policy, omitted_roots, planning.profile)
    frozen_known_paths = frozenset(known_paths)
    findings_reusable = (
        previous is not None
        and previous.mode is policy.mode
        and previous.known_paths == frozen_known_paths
        and previous.settings == settings
    )
    remembered = RememberedLinkChecks(frozen_known_paths, settings, policy.mode) if memo is not None else None
    seen_occurrences: set[tuple[str, int, str, str]] = set()
    for page, page_path, base_path, prior in zip(
        page_inventory.pages, page_paths, base_paths, priors, strict=True
    ):
        if findings_reusable and prior is not None and prior.links is page.extracted_links:
            findings = prior.findings
        elif not page.extracted_links:
            findings = ()
        else:
            findings = _missing_link_findings(
                page=page,
                page_path=page_path,
                base_path=base_path,
                known_paths=known_paths,
                policy=policy,
                local_omission_roots=omitted_roots if planning.profile.value == "local" else (),
            )
        if remembered is not None:
            remembered.pages[(page.input_id, page.relative_path)] = (
                prior
                if prior is not None and prior.links is page.extracted_links and prior.findings is findings
                else RememberedPageLinks(
                    page.routed_relative_path,
                    page.base_public_path,
                    page_path,
                    base_path,
                    page.extracted_links,
                    findings,
                )
            )
        for occurrence_key, fields in findings:
            if occurrence_key in seen_occurrences:
                continue
            seen_occurrences.add(occurrence_key)
            collector.add(**fields)  # type: ignore[arg-type]
    if memo is not None:
        memo.link_checks = remembered


def _missing_link_findings(
    *,
    page: InventoryPage,
    page_path: str,
    base_path: str,
    known_paths: set[str],
    policy: ResolvedLinkCheckPolicy,
    local_omission_roots: tuple[str, ...],
) -> tuple[tuple[tuple[str, int, str, str], dict[str, object]], ...]:
    """Return each missing link's deduplication key and diagnostic fields."""

    findings: list[tuple[tuple[str, int, str, str], dict[str, object]]] = []
    for reference in page.extracted_links:
        href = reference.href
        resolved = _resolve_link_target(href=href, policy=policy, base_path=base_path)
        if resolved is None or resolved in known_paths:
            continue
        occurrence_key = (
            str(page.source_path.resolve(strict=False)),
            reference.occurrence_index,
            href,
            resolved,
        )
        local_omission = any(
            _within_omitted_route(resolved, root) for root in local_omission_roots
        )
        findings.append(
            (
                occurrence_key,
                {
                    "severity": DiagnosticSeverity.INFO
                    if local_omission
                    else DiagnosticSeverity.WARNING,
                    "code": diagnostic_codes.PAGE_LINK_TARGET_MISSING,
                    "message": (
                        f"{_diagnostic_source_location(page.relative_path, reference)}: "
                        f"internal page link {href!r} resolves to missing staged page {resolved}"
                    ),
                    "component_slug": page.component_slug,
                    "artifact_key": page.artifact_key,
                    "details": {
                        "inputId": page.input_id,
                        "sourcePath": str(page.source_path),
                        "sourceRelativePath": page.relative_path,
                        "occurrenceIndex": reference.occurrence_index,
                        "sourceLine": reference.source_line,
                        "sourceColumn": reference.source_column,
                        "approximateLineColumn": reference.approximate_line_column,
                        "sourceRoute": page_path,
                        "href": href,
                        "resolvedPath": resolved,
                        "mode": policy.mode.value,
                    },
                },
            )
        )
    return tuple(findings)


def _resolve_link_target(
    *, href: str, policy: ResolvedLinkCheckPolicy, base_path: str
) -> str | None:
    parsed = urlsplit(href.strip())
    if parsed.scheme or parsed.netloc or not parsed.path or href.startswith("#"):
        return None
    if not _looks_like_page_target(parsed.path):
        return None
    if parsed.path.startswith("/"):
        if not policy.check_root_absolute:
            return None
        resolved = _normalize_public_path(parsed.path)
        if not _matches_internal_prefix(resolved, policy.internal_prefixes):
            return None
        return resolved
    resolved = urlsplit(urljoin(f"https://buildish.invalid{base_path}", parsed.path)).path
    return _normalize_public_path(resolved)


def _page_public_path(page: InventoryPage, *, mode: LinkCheckMode) -> str:
    relative_path = Path(page.routed_relative_path)
    if mode is LinkCheckMode.DIRECTORY:
        return _normalize_public_path(
            public_page_path(page.base_public_path, relative_path),
        )
    return _normalize_public_path(
        _file_html_public_path(page.base_public_path, relative_path),
    )


def _file_html_public_path(base_public_path: str, relative_path: Path) -> str:
    if relative_path.stem in {"index", "_index"}:
        html_relative = relative_path.parent.joinpath("index.html").as_posix().strip("/")
    else:
        html_relative = relative_path.with_suffix(".html").as_posix().strip("/")
    normalized_base = "/" + base_public_path.strip("/") if base_public_path.strip("/") else "/"
    if not html_relative:
        return f"{normalized_base.rstrip('/')}/index.html" if normalized_base != "/" else "/index.html"
    return f"{normalized_base.rstrip('/')}/{html_relative}" if normalized_base != "/" else f"/{html_relative}"


def _resolution_base_path(*, page: InventoryPage, mode: LinkCheckMode, current_path: str) -> str:
    if mode is LinkCheckMode.DIRECTORY and _uses_directory_root_resolution(
        Path(page.routed_relative_path)
    ):
        return current_path if current_path == "/" else f"{current_path.rstrip('/')}/"
    return current_path


def _uses_directory_root_resolution(relative_path: Path) -> bool:
    return relative_path.stem in {"index", "_index"} or strips_suffix_in_pretty_route(
        relative_path
    )


def _looks_like_page_target(path: str) -> bool:
    if path.endswith("/"):
        return True
    suffix = PurePosixPath(path).suffix.lower()
    return suffix == "" or suffix in SUPPORTED_PAGE_EXTENSIONS


def _matches_internal_prefix(path: str, internal_prefixes: tuple[str, ...]) -> bool:
    for prefix in internal_prefixes:
        normalized_prefix = _normalize_public_path(prefix)
        if path == normalized_prefix or path.startswith(f"{normalized_prefix}/"):
            return True
    return False


def _normalize_public_path(path: str) -> str:
    return normalize_public_path(path, trailing_slash=False)


def _diagnostic_source_location(relative_path: str, reference: ExtractedLinkReference) -> str:
    if reference.source_line is None:
        return relative_path
    prefix = "~" if reference.approximate_line_column else ""
    if reference.source_column is None:
        return f"{relative_path}:{prefix}{reference.source_line}"
    return (
        f"{relative_path}:{prefix}{reference.source_line}:"
        f"{prefix}{reference.source_column}"
    )


def _within_omitted_route(resolved: str, root: str) -> bool:
    normalized = _normalize_public_path(root)
    return resolved == normalized or resolved.startswith(normalized + "/")
