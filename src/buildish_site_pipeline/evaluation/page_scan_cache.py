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

"""Scan-record layer of the build cache.

Records are keyed by the page text's hash and file suffix, the only inputs of
``scan_page_text``, so identical pages in different releases share one entry.
Cached values are untrusted: a value that does not decode to a well-formed
record is a miss.
"""

from __future__ import annotations

import hashlib

from buildish_site_pipeline.build_cache import BuildCache

from .page_scan_record import FrontMatterProblem, PageScanRecord, scan_page_text
from .types import ExtractedLinkReference

SCAN_LAYER = "scan"


def scan_page_text_cached(text: str, *, suffix: str, cache: BuildCache, partition: str) -> PageScanRecord:
    """Return the page's scan record, from the cache when possible."""

    return scan_page_text_keyed(text, suffix=suffix, cache=cache, partition=partition)[1]


def scan_page_text_keyed(
    text: str, *, suffix: str, cache: BuildCache, partition: str
) -> tuple[str | None, PageScanRecord]:
    """Return the page's cache key, ``None`` without a cache, and its scan record."""

    if not cache.enabled:
        return None, scan_page_text(text, suffix=suffix)
    key = scan_record_key(text, suffix=suffix)
    cached = cache.get(partition, SCAN_LAYER, key)
    record = decode_scan_record(cached) if cached is not None else None
    if record is None:
        record = scan_page_text(text, suffix=suffix)
        cache.put(partition, SCAN_LAYER, key, encode_scan_record(record))
    return key, record


def reuse_scan_record(
    record: PageScanRecord, *, key: str | None, cache: BuildCache, partition: str
) -> None:
    """Keep the cache entry of a record reused from memory, re-adding it if missing."""

    if key is not None and not cache.touch(partition, SCAN_LAYER, key):
        cache.put(partition, SCAN_LAYER, key, encode_scan_record(record))


def scan_record_key(text: str, *, suffix: str) -> str:
    return f"{hashlib.sha256(text.encode('utf-8')).hexdigest()}{suffix}"


def encode_scan_record(record: PageScanRecord) -> dict[str, object]:
    return {
        "frontMatterProblem": record.front_matter_problem.value if record.front_matter_problem is not None else None,
        "frontMatterProblemReason": record.front_matter_problem_reason,
        "usesReservedNamespace": record.uses_reserved_namespace,
        "translationKey": record.translation_key,
        "translationKeyProblemReason": record.translation_key_problem_reason,
        "links": [
            [link.href, link.occurrence_index, link.source_line, link.source_column, link.approximate_line_column]
            for link in record.extracted_links
        ],
    }


def decode_scan_record(value: object) -> PageScanRecord | None:
    """Rebuild a record from its cached form, or return ``None`` if malformed."""

    if not isinstance(value, dict) or len(value) != 6:
        return None
    match value:
        case {
            "frontMatterProblem": str() | None as problem,
            "frontMatterProblemReason": str() | None as problem_reason,
            "usesReservedNamespace": bool(uses_reserved_namespace),
            "translationKey": str() | None as translation_key,
            "translationKeyProblemReason": str() | None as translation_key_problem_reason,
            "links": list(links),
        }:
            pass
        case _:
            return None
    try:
        front_matter_problem = FrontMatterProblem(problem) if problem is not None else None
    except ValueError:
        return None
    extracted_links = []
    for link in links:
        match link:
            case [
                str(href),
                int(occurrence_index),
                int() | None as source_line,
                int() | None as source_column,
                bool() | None as approximate,
            ] if not any(isinstance(number, bool) for number in (occurrence_index, source_line, source_column)):
                extracted_links.append(
                    ExtractedLinkReference(
                        href=href,
                        occurrence_index=occurrence_index,
                        source_line=source_line,
                        source_column=source_column,
                        approximate_line_column=approximate,
                    )
                )
            case _:
                return None
    return PageScanRecord(
        front_matter_problem=front_matter_problem,
        front_matter_problem_reason=problem_reason,
        uses_reserved_namespace=uses_reserved_namespace,
        translation_key=translation_key,
        translation_key_problem_reason=translation_key_problem_reason,
        extracted_links=tuple(extracted_links),
    )
