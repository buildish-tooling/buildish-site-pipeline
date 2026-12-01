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

"""Tests for sharing repeated values between loaded page contributions."""

from __future__ import annotations

import json
import unittest

from buildish_site_pipeline.staging.worker_protocol import (
    UnitContributionManifestWire,
    page_sharing_context,
)


def _page(name: str, version_context: dict[str, object]) -> dict[str, object]:
    url = f"https://docs.example.org/spark/{name}"
    return {
        "stageRelativePath": f"content/spark/{name}.md",
        "componentSlug": "spark",
        "section": "docs",
        "pageKind": "docs-page",
        "publicPath": f"/spark/{name}",
        "publicUrl": url,
        "canonicalUrl": url,
        "componentPath": "/spark/",
        "originKey": "docs",
        "versionContext": version_context,
        "title": "Same title",
        "derivedTitle": "Same title",
    }


_CONTEXT = {"kind": "released", "label": "1.0", "provider": {"key": "github"}}
_REORDERED = {"label": "1.0", "kind": "released", "provider": {"key": "github"}}
_MANIFEST = json.dumps(
    {"unitId": "component:spark", "pages": [_page("a", _CONTEXT), _page("b", _CONTEXT), _page("c", _REORDERED)]}
)


class PageValueSharingTests(unittest.TestCase):
    def test_loaded_pages_share_equal_values_and_serialize_unchanged(self) -> None:
        plain = UnitContributionManifestWire.model_validate_json(_MANIFEST)
        shared = UnitContributionManifestWire.model_validate_json(_MANIFEST, context=page_sharing_context())
        a, b, c = shared.pages

        self.assertEqual(shared, plain)
        self.assertEqual(shared.model_dump_json(by_alias=True), plain.model_dump_json(by_alias=True))
        self.assertIs(a.version_context, b.version_context)
        self.assertIs(a.component_path, c.component_path)
        # A different key order serializes differently, so it is not merged.
        self.assertIsNot(a.version_context, c.version_context)
        self.assertEqual(list(c.version_context or ()), ["label", "kind", "provider"])

    def test_pages_are_only_shared_within_one_context(self) -> None:
        first = UnitContributionManifestWire.model_validate_json(_MANIFEST, context=page_sharing_context())
        second = UnitContributionManifestWire.model_validate_json(_MANIFEST, context=page_sharing_context())
        unshared = UnitContributionManifestWire.model_validate_json(_MANIFEST)

        self.assertIsNot(first.pages[0].version_context, second.pages[0].version_context)
        self.assertIsNot(unshared.pages[0].version_context, unshared.pages[1].version_context)

    def test_equal_sibling_fields_share_one_value(self) -> None:
        page = UnitContributionManifestWire.model_validate_json(_MANIFEST).pages[0]

        self.assertIs(page.canonical_url, page.public_url)
        self.assertIs(page.derived_title, page.title)


if __name__ == "__main__":
    unittest.main()
