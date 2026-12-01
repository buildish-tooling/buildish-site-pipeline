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

"""Pipeline-owned page front matter helpers for stage assembly."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import re
import frontmatter
from frontmatter.default_handlers import DEFAULT_POST_TEMPLATE, YAMLHandler
import yaml

from buildish_site_pipeline.authored_page import (
    AuthoredPageParseError,
    authored_page_content,
    parse_authored_page,
)
from buildish_site_pipeline.build_cache import SITE_PARTITION, BuildCache
from buildish_site_pipeline.cli.errors import StageIntegrityError
from buildish_site_pipeline.models.authored.artifacts import (
    ArtifactLifecycleConfig,
    ExactReleaseConfig,
    ReleaseLineConfig,
)
from buildish_site_pipeline.models.authored.page_metadata import (
    PageTranslationMetadata,
)
from buildish_site_pipeline.page_support import (
    is_supported_page_path,
    strips_suffix_in_pretty_route,
)
from buildish_site_pipeline.public_paths import join_public_path
from buildish_site_pipeline.models.emitted.staged_front_matter import (
    ArtifactFrontMatterSummary,
    PipelineComponentFrontMatter,
    PipelineFrontMatterNamespace,
    PipelinePageFrontMatter,
    ProviderProvenance,
    ReleaseLineContext,
    ReleaseLineSummary,
    ResolvedOrigin,
    ResolvedPathSet,
    ResolvedPublication,
    ResolvedUrlSet,
    TranslationLinkSummary,
    VersionContext,
)
from buildish_site_pipeline.planning.component_names import component_display_name
from buildish_site_pipeline.models.enums import RecordKind
from buildish_site_pipeline.planning.types import (
    ResolvedArtifactConfig,
    ResolvedComponentConfig,
    ResolvedLocalizationPolicy,
    SelectedVersionContext,
)
from buildish_site_pipeline.staging.file_writes import write_utf8_text_file
from buildish_site_pipeline.staging.publication_paths import (
    public_path_for_context,
)
from buildish_site_pipeline.staging.worker_protocol import (
    LocalizationWire,
    StagedPageContributionWire,
)

_MARKDOWN_TITLE_EXTENSIONS = frozenset({".md", ".markdown", ".mdx"})
_ASCIIDOC_TITLE_EXTENSIONS = frozenset({".adoc", ".asciidoc"})
_MARKDOWN_ATX_TITLE_PATTERN = re.compile(r"^\s{0,3}#\s+(?P<title>.+?)\s*#*\s*$")
_MARKDOWN_SETEXT_TITLE_PATTERN = re.compile(r"^\s{0,3}=+\s*$")
_MARKDOWN_ORDERED_LIST_PATTERN = re.compile(r"^\s{0,3}[0-9]+\.\s+")
_ASCIIDOC_TITLE_PATTERN = re.compile(r"^=\s+(?P<title>.+?)\s*$")
_ASCIIDOC_ATTRIBUTE_PATTERN = re.compile(r"^:[A-Za-z0-9_-]+:\s*")
_ASCIIDOC_BLOCK_DELIMITER_PATTERN = re.compile(
    r"^(?:----|====|____|\+\+\+\+|\.\.\.\.|\*\*\*\*)\s*$"
)


FRONT_MATTER_LAYER = "frontMatter"

_YAML_HANDLER = YAMLHandler()


@dataclass(frozen=True, slots=True)
class _DerivedPageMetadata:
    """Small body-derived page metadata inferred from authored text content."""

    title: str | None = None
    description: str | None = None


@dataclass(frozen=True, slots=True)
class StagedAuthoredPage:
    """Result of staging one authored page without mutating authored metadata."""

    authored_metadata: Mapping[str, object]
    derived_metadata: _DerivedPageMetadata


def is_page_path(path: Path) -> bool:
    """Return whether one source file should be treated as a content page."""

    return is_supported_page_path(path)


def build_component_front_matter(
    component: ResolvedComponentConfig,
    selected_versions: tuple[SelectedVersionContext, ...],
) -> PipelineComponentFrontMatter:
    """Build the stable pipeline-owned component summary for staged pages."""

    selected_by_artifact: dict[str, list[SelectedVersionContext]] = {}
    for context in selected_versions:
        if context.component_slug != component.slug:
            continue
        if context.artifact_key is None:
            continue
        selected_by_artifact.setdefault(context.artifact_key, []).append(context)

    artifact_summaries: list[ArtifactFrontMatterSummary] = []
    for artifact in component.artifacts:
        lifecycle = artifact.lifecycle
        release_lines = _release_line_summaries(
            artifact, selected_by_artifact.get(artifact.key, [])
        )
        artifact_summaries.append(
            ArtifactFrontMatterSummary(
                key=artifact.key,
                display_name=_artifact_display_name(artifact),
                latest_stable=lifecycle.latest_stable
                if lifecycle is not None
                else None,
                release_lines=release_lines or None,
            ),
        )

    publication = component.publication
    return PipelineComponentFrontMatter(
        slug=component.slug,
        display_name=component_display_name(component),
        latest_stable=_component_latest_stable(component),
        publication=ResolvedPublication(
            artifact_routing=publication.artifact_routing,
            default_artifact=publication.default_artifact,
            origin=ResolvedOrigin(
                key=publication.origin.key,
                base_url=publication.origin.base_url,
                hostname=publication.origin.hostname,
            ),
            paths=ResolvedPathSet(
                component=publication.component_path,
                development=publication.development_path,
                docs=publication.docs_path,
                assets=publication.assets_path,
            ),
            urls=ResolvedUrlSet(
                component=publication.component_url,
                development=publication.development_url,
                docs=publication.docs_url,
                assets=publication.assets_url,
            ),
        ),
        artifacts=artifact_summaries or None,
    )


def build_version_context(
    component: ResolvedComponentConfig, context: SelectedVersionContext
) -> VersionContext:
    """Build the page-local version context for one selected version subtree."""

    publication = component.publication
    lifecycle = _artifact_lifecycle(component, artifact_key=context.artifact_key)
    provider_record = context.provider_record
    release_line_key = context.release_line or (
        provider_record.release_line if provider_record is not None else None
    )
    line_config = _release_line_config(lifecycle, release_line_key=release_line_key)
    exact_release = _exact_release_config(lifecycle, version=context.version)
    support_window = exact_release.support_window if exact_release is not None else None
    if support_window is None and line_config is not None:
        support_window = line_config.support_window

    release_line = None
    if release_line_key is not None:
        release_line = ReleaseLineContext(
            key=release_line_key,
            support_status=(
                exact_release.support_status if exact_release is not None else None
            )
            or (line_config.support_status if line_config is not None else None),
            ancestors=list(
                context.release_line_ancestors
                or (provider_record.release_line_ancestors if provider_record else ())
            ),
            support_window=line_config.support_window
            if line_config is not None
            else None,
        )

    label = (
        context.display_version
        or context.version
        or context.named_ref_key
        or context.ref
        or context.release_line
        or context.kind.value
    )

    return VersionContext(
        kind=context.kind,
        label=label,
        path=public_path_for_context(publication=publication, context=context),
        url=_public_url_for_path(
            publication.origin.base_url,
            public_path_for_context(publication=publication, context=context),
        ),
        docs_path=public_path_for_context(publication=publication, context=context)
        if context.action.value == "docs"
        else None,
        docs_url=_public_url_for_path(
            publication.origin.base_url,
            public_path_for_context(publication=publication, context=context),
        )
        if context.action.value == "docs"
        else None,
        tag=context.tag
        or (provider_record.tag if provider_record is not None else None),
        ref=context.ref,
        # Only release and candidate commits identify the staged content.
        commit_sha=(
            context.commit_sha
            or (provider_record.commit_sha if provider_record is not None else None)
        )
        if context.kind in (RecordKind.RELEASED, RecordKind.CANDIDATE)
        else None,
        named_ref_key=context.named_ref_key
        if context.kind.value == "namedRef"
        else None,
        publication_state=context.publication_state
        or (provider_record.publication_state if provider_record is not None else None),
        maturity=context.maturity
        or (provider_record.maturity if provider_record is not None else None),
        candidate_sequence=provider_record.candidate_sequence
        if provider_record is not None
        else None,
        vote_status=provider_record.vote_status
        if provider_record is not None
        else None,
        release_line=release_line,
        support_window=support_window,
    )


def stage_authored_page(
    *,
    source_path: Path,
    destination_path: Path,
    namespace: PipelineFrontMatterNamespace | None,
    finalized_later: bool = False,
) -> StagedAuthoredPage:
    """Copy one page source into the private stage and merge pipeline metadata.

    A page ``finalized_later`` gets its front matter from
    ``finalize_staged_page``, so it is staged as read, without a namespace.
    """

    raw_text, post = _read_authored_post(source_path=source_path, allow_existing_pipeline=False)
    authored_metadata = dict(post.metadata)
    derived_metadata = _derive_page_metadata(source_path=source_path, content=post.content)
    if finalized_later:
        write_utf8_text_file(destination_path, raw_text)
        return StagedAuthoredPage(
            authored_metadata=authored_metadata,
            derived_metadata=derived_metadata,
        )
    stored_metadata = dict(authored_metadata)
    if namespace is not None:
        stored_metadata["pipeline"] = namespace.model_dump(
            mode="json", by_alias=True, exclude_none=True
        )
    destination_path.parent.mkdir(parents=True, exist_ok=True)
    # One blank line after the front matter, as finalize_staged_page writes.
    rendered_post = _frontmatter_post_with_metadata(post.content.lstrip("\n"), stored_metadata)
    write_utf8_text_file(destination_path, frontmatter.dumps(rendered_post))
    return StagedAuthoredPage(
        authored_metadata=authored_metadata,
        derived_metadata=derived_metadata,
    )


def finalize_staged_page(
    *,
    staged_page_path: Path,
    page: PipelinePageFrontMatter,
    component: PipelineComponentFrontMatter | None,
    build_cache: BuildCache | None = None,
    cache_partition: str = SITE_PARTITION,
    cache_key: str | None = None,
) -> None:
    """Rewrite one already staged page with finalized page-local pipeline metadata.

    With a ``build_cache``, the generated front matter of a page whose staged
    front matter and pipeline metadata are unchanged is reused, keyed by
    ``cache_key``, without parsing or serializing YAML. So is a page that is
    already finalized with that front matter, such as one retained by watch;
    it keeps the entry for the authored page.
    """

    raw_text = staged_page_path.read_text(encoding="utf-8")
    namespace = PipelineFrontMatterNamespace(
        component=component,
        page=page,
    ).model_dump(mode="json", by_alias=True, exclude_none=True)
    cache = build_cache if build_cache is not None and build_cache.enabled else None
    input_hash: str | None = None
    namespace_hash: str | None = None
    front_matter: str | None = None
    if cache is not None and cache_key is not None:
        try:
            content = authored_page_content(raw_text)
        except AuthoredPageParseError as exc:
            raise StageIntegrityError(
                f"Could not parse authored page front matter in {staged_page_path}: {exc}"
            ) from exc
        raw_front_matter = raw_text[: len(raw_text) - len(content)]
        input_hash = _serialization_hash(raw_front_matter, namespace)
        namespace_hash = _serialization_hash(namespace)
        match cache.get(cache_partition, FRONT_MATTER_LAYER, cache_key):
            case {"input": str(cached_input), "namespace": str(cached_namespace), "frontMatter": str(cached), **rest} if (
                not rest
                and (
                    cached_input == input_hash
                    or (
                        cached_namespace == namespace_hash
                        and raw_front_matter.rstrip("\n") == _front_matter_block(cached)
                    )
                )
            ):
                front_matter = cached
            case _:
                pass
    if front_matter is None:
        post = _load_authored_post(source_path=staged_page_path, allow_existing_pipeline=True, raw_text=raw_text)
        content = post.content
        metadata = dict(post.metadata)
        metadata["pipeline"] = namespace
        front_matter = _YAML_HANDLER.export(metadata)
        if cache is not None and cache_key is not None:
            cache.put(
                cache_partition,
                FRONT_MATTER_LAYER,
                cache_key,
                {"frontMatter": front_matter, "input": input_hash, "namespace": namespace_hash},
            )
    # The template separates front matter and body with one blank line. Dropping
    # the body's leading newlines keeps finalizing an already finalized page,
    # such as one retained by watch, from adding more.
    write_utf8_text_file(
        staged_page_path,
        DEFAULT_POST_TEMPLATE.format(
            start_delimiter=_YAML_HANDLER.START_DELIMITER,
            metadata=front_matter,
            end_delimiter=_YAML_HANDLER.END_DELIMITER,
            content=content.lstrip("\n"),
        ).strip(),
    )


def _front_matter_block(front_matter: str) -> str:
    """The delimited block ``finalize_staged_page`` writes before the body."""

    return f"{_YAML_HANDLER.START_DELIMITER}\n{front_matter}\n{_YAML_HANDLER.END_DELIMITER}"


def _serialization_hash(*inputs: object) -> str:
    # The serializer version is part of the input: another version may format
    # the same metadata differently.
    payload = json.dumps(
        [yaml.__version__, *inputs],
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def extract_page_translation_key(metadata: Mapping[str, object]) -> str | None:
    """Return one validated translation key from authored page metadata."""

    candidate = (
        metadata.get("translationKey")
        if "translationKey" in metadata
        else metadata.get("translation_key")
    )
    if candidate is None:
        return None
    translation = PageTranslationMetadata.model_validate({"translationKey": candidate})
    return translation.translation_key


def authored_title(metadata: Mapping[str, object]) -> str | None:
    """Return one authored title-like string when present."""

    for key in ("title", "linkTitle", "link_title"):
        value = metadata.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def authored_link_title(metadata: Mapping[str, object]) -> str | None:
    """Return one authored link-title string when present."""

    for key in ("linkTitle", "link_title"):
        value = metadata.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def authored_description(metadata: Mapping[str, object]) -> str | None:
    """Return one authored description string when present."""

    value = metadata.get("description")
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def effective_page_title(page: StagedAuthoredPage) -> str | None:
    """Return the best available page title without mutating authored metadata."""

    return authored_title(page.authored_metadata) or page.derived_metadata.title


def effective_page_description(page: StagedAuthoredPage) -> str | None:
    """Return the best available description without mutating authored metadata."""

    return authored_description(page.authored_metadata) or page.derived_metadata.description


def _derive_page_metadata(*, source_path: Path, content: str) -> _DerivedPageMetadata:
    """Return small body-derived metadata for supported authored page formats."""

    suffix = source_path.suffix.lower()
    if suffix in _MARKDOWN_TITLE_EXTENSIONS:
        return _derive_markdown_page_metadata(content)
    if suffix in _ASCIIDOC_TITLE_EXTENSIONS:
        return _derive_asciidoc_page_metadata(content)
    return _DerivedPageMetadata()


def _derive_markdown_page_metadata(content: str) -> _DerivedPageMetadata:
    """Infer a title and description from simple Markdown heading conventions."""

    lines = content.splitlines()
    title: str | None = None
    body_start = 0
    in_comment = False
    in_fence = False
    for index, line in enumerate(lines[:80]):
        stripped = line.strip()
        if in_comment:
            if "-->" in stripped:
                in_comment = False
            continue
        if stripped.startswith("<!--"):
            if "-->" not in stripped:
                in_comment = True
            continue
        if stripped.startswith(("```", "~~~")):
            in_fence = not in_fence
            continue
        if in_fence or not stripped:
            continue
        title_match = _MARKDOWN_ATX_TITLE_PATTERN.match(line)
        if title_match is not None:
            title = _normalize_extracted_text(title_match.group("title"))
            body_start = index + 1
            break
        if (
            index + 1 < len(lines)
            and stripped
            and _MARKDOWN_SETEXT_TITLE_PATTERN.match(lines[index + 1]) is not None
        ):
            title = _normalize_extracted_text(stripped)
            body_start = index + 2
            break
    if title is None:
        return _DerivedPageMetadata()
    return _DerivedPageMetadata(
        title=title,
        description=_first_markdown_paragraph(lines, start_index=body_start),
    )


def _derive_asciidoc_page_metadata(content: str) -> _DerivedPageMetadata:
    """Infer a title and description from simple AsciiDoc document conventions."""

    lines = content.splitlines()
    title: str | None = None
    body_start = 0
    for index, line in enumerate(lines[:80]):
        stripped = line.strip()
        if not stripped or stripped.startswith("//"):
            continue
        if _ASCIIDOC_ATTRIBUTE_PATTERN.match(stripped) is not None:
            continue
        title_match = _ASCIIDOC_TITLE_PATTERN.match(stripped)
        if title_match is None:
            break
        title = _normalize_extracted_text(title_match.group("title"))
        body_start = index + 1
        break
    if title is None:
        return _DerivedPageMetadata()
    return _DerivedPageMetadata(
        title=title,
        description=_first_asciidoc_paragraph(lines, start_index=body_start),
    )


def _first_markdown_paragraph(lines: list[str], *, start_index: int) -> str | None:
    """Return the first plain-text paragraph after the detected Markdown title."""

    in_comment = False
    in_fence = False
    paragraph: list[str] = []
    for line in lines[start_index:]:
        stripped = line.strip()
        if in_comment:
            if "-->" in stripped:
                in_comment = False
            continue
        if stripped.startswith("<!--"):
            if "-->" not in stripped:
                in_comment = True
            continue
        if stripped.startswith(("```", "~~~")):
            in_fence = not in_fence
            paragraph.clear()
            continue
        if in_fence:
            continue
        if not stripped:
            if paragraph:
                return _normalize_extracted_text(" ".join(paragraph))
            continue
        if _looks_like_markdown_structure(stripped):
            if paragraph:
                return _normalize_extracted_text(" ".join(paragraph))
            continue
        paragraph.append(stripped)
    if not paragraph:
        return None
    return _normalize_extracted_text(" ".join(paragraph))


def _first_asciidoc_paragraph(lines: list[str], *, start_index: int) -> str | None:
    """Return the first plain-text paragraph after the detected AsciiDoc title."""

    paragraph: list[str] = []
    in_block = False
    active_delimiter: str | None = None
    for line in lines[start_index:]:
        stripped = line.strip()
        if in_block:
            if stripped == active_delimiter:
                in_block = False
                active_delimiter = None
            continue
        if not stripped:
            if paragraph:
                return _normalize_extracted_text(" ".join(paragraph))
            continue
        if stripped.startswith("//") or _ASCIIDOC_ATTRIBUTE_PATTERN.match(stripped) is not None:
            continue
        if _ASCIIDOC_BLOCK_DELIMITER_PATTERN.match(stripped) is not None:
            in_block = True
            active_delimiter = stripped
            paragraph.clear()
            continue
        if stripped.startswith("[") and stripped.endswith("]"):
            continue
        if stripped.startswith("="):
            if paragraph:
                return _normalize_extracted_text(" ".join(paragraph))
            continue
        paragraph.append(stripped)
    if not paragraph:
        return None
    return _normalize_extracted_text(" ".join(paragraph))


def _looks_like_markdown_structure(line: str) -> bool:
    """Return whether one Markdown line is structural instead of descriptive prose."""

    return (
        line.startswith(("#", ">", "|", "```", "~~~", "<!--", "- ", "* ", "+ "))
        or line in {"---", "***", "___"}
        or _MARKDOWN_ORDERED_LIST_PATTERN.match(line) is not None
    )


def _normalize_extracted_text(value: str) -> str | None:
    """Collapse internal whitespace and drop empty derived text snippets."""

    normalized = " ".join(value.strip().split())
    return normalized or None


def detect_locale(
    relative_source_path: Path,
    localization: ResolvedLocalizationPolicy | LocalizationWire | None,
) -> tuple[str | None, bool, Path]:
    """Resolve locale and routed relative path for one staged page."""

    if localization is None or localization.default_locale is None:
        return None, False, relative_source_path
    if localization.route_mode is not None and localization.route_mode.value != "path":
        return localization.default_locale, True, relative_source_path
    supported_locales = set(localization.supported_locales or ())
    parts = relative_source_path.parts
    if parts and parts[0] in supported_locales:
        locale = parts[0]
        return (
            locale,
            locale == localization.default_locale,
            Path(*parts[1:]) if len(parts) > 1 else Path(),
        )
    return localization.default_locale, True, relative_source_path


def build_page_front_matter(
    *,
    contribution: StagedPageContributionWire,
    translations: list[TranslationLinkSummary] | None,
) -> PipelinePageFrontMatter:
    """Create finalized page front matter from one staged-page contribution."""

    alternate_urls = None
    if translations:
        alternate_urls = (
            sorted(
                {
                    translation.url
                    for translation in translations
                    if translation.url != contribution.public_url
                }
            )
            or None
        )
    version_context = contribution.version_context or None
    normalized_version_context = None
    if version_context is not None:
        normalized_version_context = dict(version_context)
        normalized_version_context.pop("provider", None)
    page_url = contribution.public_url or contribution.canonical_url
    if page_url is None:
        raise StageIntegrityError(
            f"Staged page contribution is missing a public URL: {contribution.stage_relative_path}"
        )
    component_url = (
        contribution.component_url
        or contribution.public_url
        or contribution.canonical_url
    )
    if component_url is None:
        raise StageIntegrityError(
            f"Staged page contribution is missing a component URL: {contribution.stage_relative_path}",
        )
    return PipelinePageFrontMatter(
        kind=contribution.page_kind,
        section=contribution.section,
        artifact_key=contribution.artifact_key,
        path=contribution.public_path,
        url=page_url,
        canonical_url=contribution.canonical_url,
        alternate_urls=alternate_urls,
        locale=contribution.locale,
        default_locale=contribution.default_locale
        if contribution.locale is not None
        else None,
        translation_key=contribution.translation_key,
        derived_title=contribution.derived_title,
        derived_description=contribution.derived_description,
        translations=translations or None,
        component_path=contribution.component_path,
        component_url=component_url,
        version=VersionContext.model_validate(normalized_version_context)
        if normalized_version_context is not None
        else None,
        provider=_provider_provenance(contribution),
        source=contribution.source,
    )


def build_translation_link(
    contribution: StagedPageContributionWire,
) -> TranslationLinkSummary:
    """Convert one staged-page contribution into one translation sibling link."""

    if contribution.locale is None:
        raise ValueError("Translation links require a locale")
    if contribution.public_url is None:
        raise ValueError("Translation links require a public URL")
    return TranslationLinkSummary(
        locale=contribution.locale,
        path=contribution.public_path,
        url=contribution.public_url,
        title=contribution.title,
    )


def public_page_path(base_path: str, relative_path: Path) -> str:
    """Resolve a route-like public path for one staged page file."""

    normalized_relative = relative_path.as_posix().strip("/")
    stem = relative_path.stem
    if stem in {"index", "_index"}:
        parent = relative_path.parent.as_posix().strip(".")
        return _join_public_path(base_path, parent)
    if strips_suffix_in_pretty_route(relative_path):
        without_suffix = relative_path.with_suffix("").as_posix().strip("/")
        return _join_public_path(base_path, without_suffix)
    return _join_public_path(base_path, normalized_relative)


def public_page_url(
    base_url: str | None, public_path: str, *, route_base_path: str | None = None
) -> str | None:
    """Resolve one fully-qualified page URL when one origin URL is available."""

    if base_url is None:
        return None
    if route_base_path is not None:
        normalized_route_base_path = route_base_path.rstrip("/")
        normalized_public_path = public_path.rstrip("/")
        if normalized_public_path == normalized_route_base_path:
            return base_url.rstrip("/") + "/"
        if normalized_public_path.startswith(f"{normalized_route_base_path}/"):
            suffix = normalized_public_path[len(normalized_route_base_path) :].strip(
                "/"
            )
            return base_url.rstrip("/") + (f"/{suffix}" if suffix else "/")
    return _public_url_for_path(base_url, public_path)


def _read_authored_post(
    *, source_path: Path, allow_existing_pipeline: bool
) -> tuple[str, frontmatter.Post]:
    raw_text = source_path.read_text(encoding="utf-8")
    return raw_text, _load_authored_post(
        source_path=source_path, allow_existing_pipeline=allow_existing_pipeline, raw_text=raw_text
    )


def _load_authored_post(
    *, source_path: Path, allow_existing_pipeline: bool, raw_text: str
) -> frontmatter.Post:
    try:
        parsed = parse_authored_page(raw_text)
    except AuthoredPageParseError as exc:
        raise StageIntegrityError(
            f"Could not parse authored page front matter in {source_path}: {exc}"
        ) from exc
    post = _frontmatter_post_with_metadata(parsed.content, parsed.metadata)
    if not allow_existing_pipeline and "pipeline" in post.metadata:
        raise StageIntegrityError(
            f"Authored page front matter in {source_path} must not define the reserved 'pipeline' namespace",
        )
    return post


def _frontmatter_post_with_metadata(
    content: str, metadata: Mapping[str, object]
) -> frontmatter.Post:
    post = frontmatter.Post(content)
    post.metadata.update(metadata)
    return post


def _artifact_display_name(artifact: ResolvedArtifactConfig) -> str | None:
    return artifact.authored.display_name


def _component_latest_stable(component: ResolvedComponentConfig) -> str | None:
    if len(component.artifacts) != 1:
        return None
    lifecycle = component.artifacts[0].lifecycle
    return lifecycle.latest_stable if lifecycle else None


def _artifact_lifecycle(
    component: ResolvedComponentConfig, *, artifact_key: str | None
) -> ArtifactLifecycleConfig | None:
    if artifact_key is None:
        return None
    for artifact in component.artifacts:
        if artifact.key == artifact_key:
            return artifact.lifecycle
    return None


def _release_line_summaries(
    artifact: ResolvedArtifactConfig,
    selected_contexts: list[SelectedVersionContext],
) -> list[ReleaseLineSummary]:
    lifecycle = artifact.lifecycle
    if lifecycle is None or lifecycle.release_lines is None:
        return []
    head_ref_by_line: dict[str, str] = {}
    for context in selected_contexts:
        provider_record = context.provider_record
        if (
            context.kind.value == "lineHead"
            and provider_record is not None
            and provider_record.release_line is not None
            and context.ref is not None
        ):
            head_ref_by_line.setdefault(provider_record.release_line, context.ref)
    return [
        ReleaseLineSummary(
            key=release_line.key,
            parent=release_line.parent,
            latest=release_line.latest,
            support_status=release_line.support_status,
            head_ref=head_ref_by_line.get(release_line.key),
            aliases=release_line.aliases,
            support_window=release_line.support_window,
        )
        for release_line in lifecycle.release_lines
    ]


def _release_line_config(
    lifecycle: ArtifactLifecycleConfig | None, *, release_line_key: str | None
) -> ReleaseLineConfig | None:
    if lifecycle is None or lifecycle.release_lines is None or release_line_key is None:
        return None
    for release_line in lifecycle.release_lines:
        if release_line.key == release_line_key:
            return release_line
    return None


def _exact_release_config(
    lifecycle: ArtifactLifecycleConfig | None, *, version: str | None
) -> ExactReleaseConfig | None:
    if lifecycle is None or lifecycle.releases is None or version is None:
        return None
    for release in lifecycle.releases:
        if release.version == version:
            return release
    return None


def _provider_provenance(
    contribution: StagedPageContributionWire,
) -> ProviderProvenance | None:
    version_context = contribution.version_context or {}
    provider = version_context.get("provider")
    if not isinstance(provider, Mapping):
        return None
    key = provider.get("key")
    if not isinstance(key, str):
        return None
    return ProviderProvenance(
        key=key,
        external_id=provider.get("externalId")
        if isinstance(provider.get("externalId"), str)
        else provider.get("external_id")
        if isinstance(provider.get("external_id"), str)
        else None,
        external_url=provider.get("externalUrl")
        if isinstance(provider.get("externalUrl"), str)
        else provider.get("external_url")
        if isinstance(provider.get("external_url"), str)
        else None,
    )


def _public_url_for_path(base_url: str, public_path: str) -> str:
    return base_url.rstrip("/") + public_path


def _join_public_path(base_path: str, suffix: str) -> str:
    return join_public_path(base_path, suffix, trailing_slash=False)
