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

"""Context-free per-page scan results.

A ``PageScanRecord`` depends only on a page's text and file suffix: it holds
no paths, component identities or diagnostics. Page scan adds that context
afterwards. Keeping the record pure lets it be cached by content and computed
in parallel.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from buildish_site_pipeline.authored_page import (
    AuthoredPageParseError,
    parse_authored_page,
)
from buildish_site_pipeline.models.authored.page_metadata import (
    PageTranslationMetadata,
)

from .link_references import extract_link_references_for_suffix
from .types import ExtractedLinkReference


class FrontMatterProblem(StrEnum):
    """Why a page's front matter could not be parsed."""

    MALFORMED = "malformed"
    NOT_TERMINATED = "not terminated"


@dataclass(frozen=True, slots=True)
class PageScanRecord:
    """Facts scanned from one page's text, before any context is applied."""

    front_matter_problem: FrontMatterProblem | None
    front_matter_problem_reason: str | None
    uses_reserved_namespace: bool
    translation_key: str | None
    translation_key_problem_reason: str | None
    extracted_links: tuple[ExtractedLinkReference, ...]


def scan_page_text(text: str, *, suffix: str) -> PageScanRecord:
    """Scan one page's text; ``suffix`` selects the link syntax (e.g. ``.md``)."""

    try:
        parsed = parse_authored_page(text)
    except AuthoredPageParseError as exc:
        malformed = exc.content is not None
        return PageScanRecord(
            front_matter_problem=(
                FrontMatterProblem.MALFORMED if malformed else FrontMatterProblem.NOT_TERMINATED
            ),
            front_matter_problem_reason=str(exc) if malformed else None,
            uses_reserved_namespace=False,
            translation_key=None,
            translation_key_problem_reason=None,
            extracted_links=(
                extract_link_references_for_suffix(
                    suffix=suffix,
                    text=exc.content,
                    source_line_offset=exc.source_line_offset,
                )
                if exc.content is not None
                else ()
            ),
        )

    translation_key: str | None = None
    translation_key_problem_reason: str | None = None
    if "translationKey" in parsed.metadata:
        try:
            translation = PageTranslationMetadata.model_validate(
                {"translationKey": parsed.metadata["translationKey"]},
                by_alias=True,
                by_name=False,
            )
        except Exception as exc:  # pragma: no cover
            translation_key_problem_reason = str(exc)
        else:
            translation_key = translation.translation_key
    return PageScanRecord(
        front_matter_problem=None,
        front_matter_problem_reason=None,
        uses_reserved_namespace="pipeline" in parsed.metadata,
        translation_key=translation_key,
        translation_key_problem_reason=translation_key_problem_reason,
        extracted_links=extract_link_references_for_suffix(
            suffix=suffix,
            text=parsed.content,
            source_line_offset=parsed.source_line_offset,
        ),
    )
