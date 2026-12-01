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

"""Generate a deterministic synthetic workspace for staging benchmarks.

The workspace mirrors the shape of the Buildish site: one catalog, several
components with development docs, per-release copies of those docs under
``docs/releases/<version>/``, and a component provider snapshot per component.
Each release changes only a fraction of the pages, so most release pages are
byte-identical to a page of an earlier release, as in real projects.

All links are valid, so ``site-pipeline check`` on a generated workspace is
expected to pass. The same arguments always produce the same bytes.
"""

from __future__ import annotations

import argparse
import json
import random
import shutil
from dataclasses import dataclass
from pathlib import Path

PRESETS: dict[str, tuple[int, int, int]] = {
    # name: (components, releases per component, pages per docs tree)
    "tiny": (2, 3, 12),
    "small": (5, 5, 50),
    "medium": (20, 10, 100),
    "large": (50, 30, 200),
}

_WORDS = (
    "artifact build cache catalog component configuration dependency docs "
    "generation gradle index layout lineage maven metadata mount page pipeline "
    "provider publication release route schema snapshot source stage static "
    "toolchain validation version watch worker wrapper"
).split()

_LICENSE_COMMENT = """<!--
Copyright 2026 The Buildish Authors

Licensed under the Apache License, Version 2.0 (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at

http://www.apache.org/licenses/LICENSE-2.0

Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
See the License for the specific language governing permissions and
limitations under the License.
-->
"""


@dataclass(frozen=True, slots=True)
class CorpusSpec:
    """Shape of one generated benchmark workspace."""

    components: int
    releases: int
    pages: int
    churn: float = 0.3
    seed: int = 1

    @property
    def sections(self) -> int:
        """Return the number of docs sections per docs tree."""

        return max(1, self.pages // 10)


@dataclass(frozen=True, slots=True)
class CorpusSummary:
    """Counts describing a generated workspace."""

    components: int
    releases: int
    development_pages: int
    release_pages: int
    unique_release_pages: int


def generate_corpus(output_dir: Path, spec: CorpusSpec) -> CorpusSummary:
    """Write a fresh benchmark workspace to ``output_dir``."""

    if spec.components < 1 or spec.releases < 0 or spec.pages < 1:
        raise ValueError("components and pages must be positive, releases non-negative")
    if not 0.0 <= spec.churn <= 1.0:
        raise ValueError("churn must be between 0 and 1")
    if output_dir.exists():
        shutil.rmtree(output_dir)
    output_dir.mkdir(parents=True)

    slugs = tuple(f"comp-{index:03d}" for index in range(spec.components))
    _write_catalog(output_dir, slugs)
    _write_site_pages(output_dir, slugs)

    development_pages = 0
    release_pages = 0
    release_texts: set[str] = set()
    for component_index, slug in enumerate(slugs):
        rng = random.Random(f"{spec.seed}:{slug}")  # noqa: S311 - reproducible content, not security
        component_root = output_dir / "components" / slug
        _write_component_metadata(component_root, slug)
        pages = _initial_pages(rng, spec, slug, slugs)
        versions = tuple(f"1.{minor}.0" for minor in range(spec.releases))
        for version in versions:
            release_root = component_root / "docs" / "releases" / version
            for relative_path, text in pages.items():
                _write(release_root / relative_path, text)
                release_texts.add(text)
            release_pages += len(pages)
            pages = _evolve(rng, pages, spec.churn, label=version)
        _write_provider_snapshot(component_root, slug, versions, component_index)
        for relative_path, text in pages.items():
            _write(component_root / "docs" / relative_path, text)
        development_pages += len(pages)

    return CorpusSummary(
        components=spec.components,
        releases=spec.components * spec.releases,
        development_pages=development_pages,
        release_pages=release_pages,
        unique_release_pages=len(release_texts),
    )


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _write_catalog(output_dir: Path, slugs: tuple[str, ...]) -> None:
    lines = [
        "schemaVersion: 1",
        "defaults:",
        "  metadataFile: site/component.yaml",
        "  pagesRoot: site/pages",
        "  docsRoot: docs",
        "  publication:",
        "    origin: docs",
        "site:",
        "  pagesRoot: site/content",
        "origins:",
        "  docs:",
        "    baseUrl: https://bench.example.org/",
        "    canonical: true",
        "sources:",
    ]
    for slug in slugs:
        lines += [f"  {slug}:", f"    localDir: components/{slug}"]
    lines.append("components:")
    for index, slug in enumerate(slugs):
        lines += [
            f"  - slug: {slug}",
            "    publicationSelection:",
            "      releases:",
            "        mode: allKnown",
            "    content:",
            f"      source: {slug}",
            f"    weight: {(index + 1) * 10}",
            "    publication:",
            f"      mountPath: /components/{slug}/",
            "    providerSnapshot:",
            f"      source: {slug}",
            "      path: docs/releases/provider-snapshot.json",
            "      requirement: publication",
        ]
    lines += [
        "validation:",
        "  linkChecks:",
        "    enabled: true",
        "    mode: directory",
        "    checkRootAbsolute: true",
        "    internalPrefixes:",
        "      - /components/",
    ]
    _write(output_dir / "site" / "catalog.yaml", "\n".join(lines) + "\n")


def _write_site_pages(output_dir: Path, slugs: tuple[str, ...]) -> None:
    links = "\n".join(f"- [{slug}](/components/{slug}/)" for slug in slugs)
    _write(
        output_dir / "site" / "content" / "_index.md",
        f"---\ntitle: Benchmark site\n---\n\n{_LICENSE_COMMENT}\n# Components\n\n{links}\n",
    )


def _write_component_metadata(component_root: Path, slug: str) -> None:
    _write(
        component_root / "site" / "component.yaml",
        "\n".join(
            [
                "schemaVersion: 1",
                "component:",
                f"  slug: {slug}",
                f"  displayName: Component {slug}",
                "content:",
                "  docsRoot: docs",
                "artifacts:",
                f"  - key: {slug}",
                "    versioning:",
                "      developmentRef: main",
                "      tagPattern: '^v(0|[1-9][0-9]*)\\.(0|[1-9][0-9]*)\\.(0|[1-9][0-9]*)$'",
            ]
        )
        + "\n",
    )
    _write(
        component_root / "site" / "pages" / "_index.md",
        f"---\ntitle: Component {slug}\n---\n\n{_LICENSE_COMMENT}\n"
        f"# Component {slug}\n\nSynthetic benchmark component.\n",
    )


def _write_provider_snapshot(
    component_root: Path, slug: str, versions: tuple[str, ...], component_index: int
) -> None:
    provider = f"{slug}-tags"
    records = [
        {
            "provider": provider,
            "kind": "released",
            "componentSlug": slug,
            "artifactKey": slug,
            "version": version,
            "tag": f"v{version}",
            "releaseLine": version.rsplit(".", 1)[0],
            "publicationState": "published",
            "publishedAt": f"2026-01-{(index % 28) + 1:02d}T00:00:00Z",
        }
        for index, version in enumerate(versions)
    ]
    snapshot: dict[str, object] = {
        "schemaVersion": 1,
        "providers": [
            {
                "key": provider,
                "type": "git-tags",
                "fetchedAt": f"2026-02-01T00:00:{component_index % 60:02d}Z",
            }
        ],
        "records": records,
    }
    if versions:
        snapshot["artifacts"] = [
            {
                "componentSlug": slug,
                "artifactKey": slug,
                "latestStable": versions[-1],
                "releaseLines": [
                    {"key": version.rsplit(".", 1)[0], "latest": version}
                    for version in versions
                ],
            }
        ]
    _write(
        component_root / "docs" / "releases" / "provider-snapshot.json",
        json.dumps(snapshot, indent=2, sort_keys=True) + "\n",
    )


def _initial_pages(
    rng: random.Random, spec: CorpusSpec, slug: str, slugs: tuple[str, ...]
) -> dict[str, str]:
    """Return one docs tree as {docs-relative path: file text}."""

    sections = tuple(f"section-{index:02d}" for index in range(spec.sections))
    layout: dict[str, list[str]] = {section: [] for section in sections}
    for page_index in range(spec.pages):
        layout[sections[page_index % len(sections)]].append(f"page-{page_index:04d}")

    pages = {
        "_index.md": _index_page(
            rng,
            title=f"{slug} documentation",
            weight=1,
            children=[f"{section}/" for section in sections],
        )
    }
    for section_index, section in enumerate(sections):
        names = layout[section]
        pages[f"{section}/_index.md"] = _index_page(
            rng,
            title=f"Section {section_index}",
            weight=section_index + 1,
            children=[f"{name}/" for name in names],
        )
        for name_index, name in enumerate(names):
            links = [f"../{rng.choice(names)}/" for _ in range(3)]
            links.append(f"../../{rng.choice(sections)}/")
            links.append(f"/components/{rng.choice(slugs)}/")
            links.append("https://example.org/reference")
            # Mostly ~7 KB pages, with a long tail like real docs.
            paragraphs = 70 if rng.random() > 0.9 else rng.randint(16, 32)
            pages[f"{section}/{name}.md"] = _page(
                rng,
                title=f"{section} {name}",
                weight=name_index + 1,
                links=links,
                paragraphs=paragraphs,
            )
    return pages


# Per-paragraph rates measured on the Buildish site docs (2026-12): 12% of
# paragraphs hold links (1.7 on average), 49% hold inline code, and pages have
# ~9 headings, ~2 code blocks and ~2 tables per ~24 paragraphs.
_LINKED_PARAGRAPH_RATE = 0.12
_INLINE_CODE_RATE = 0.5
_HEADING_RATE = 0.36
_CODE_BLOCK_RATE = 0.09
_TABLE_RATE = 0.09
_TABLE_ROW_LINK_RATE = 0.3


def _front_matter(rng: random.Random, *, title: str, weight: int) -> list[str]:
    return [
        "---",
        f"title: {title}",
        f"weight: {weight}",
        f"description: Synthetic page about {' '.join(rng.sample(_WORDS, 4))}.",
        "---",
        "",
        _LICENSE_COMMENT,
        f"# {title}",
        "",
    ]


def _index_page(rng: random.Random, *, title: str, weight: int, children: list[str]) -> str:
    parts = _front_matter(rng, title=title, weight=weight)
    parts += [_sentence(rng, rng.randint(24, 36)), ""]
    parts += [f"- [{child.rstrip('/')}]({child})" for child in children]
    return "\n".join([*parts, ""])


def _sentence(rng: random.Random, word_count: int) -> str:
    return " ".join(rng.choice(_WORDS) for _ in range(word_count)) + "."


def _page(
    rng: random.Random, *, title: str, weight: int, links: list[str], paragraphs: int
) -> str:
    parts = _front_matter(rng, title=title, weight=weight)
    link_cycle = 0
    for _ in range(paragraphs):
        if rng.random() < _HEADING_RATE:
            parts += [f"## {rng.choice(_WORDS).capitalize()} {rng.choice(_WORDS)}", ""]
        words = [rng.choice(_WORDS) for _ in range(rng.randint(24, 36))]
        if rng.random() < _LINKED_PARAGRAPH_RATE:
            for _ in range(1 if rng.random() < 0.3 else 2):
                target = links[link_cycle % len(links)]
                link_cycle += 1
                words.insert(rng.randrange(len(words)), f"[{rng.choice(_WORDS)}]({target})")
        if rng.random() < _INLINE_CODE_RATE:
            words.insert(rng.randrange(len(words)), f"`{rng.choice(_WORDS)}`")
        parts += [" ".join(words) + ".", ""]
        if rng.random() < _CODE_BLOCK_RATE:
            # Link-like text in code must not count as a link.
            parts += ["```text", "[not a link](missing-target/)", "```", ""]
        if rng.random() < _TABLE_RATE:
            parts += ["| Name | Detail | Notes |", "| ---- | ------ | ----- |"]
            for _ in range(rng.randint(3, 5)):
                first = rng.choice(_WORDS)
                if rng.random() < _TABLE_ROW_LINK_RATE:
                    first = f"[{first}]({links[link_cycle % len(links)]})"
                    link_cycle += 1
                parts.append(f"| {first} | {rng.choice(_WORDS)} | {rng.choice(_WORDS)} |")
            parts.append("")
    return "\n".join(parts)


def _evolve(
    rng: random.Random, pages: dict[str, str], churn: float, *, label: str
) -> dict[str, str]:
    """Return the next docs tree, changing about ``churn`` of the pages."""

    changed = dict(pages)
    candidates = sorted(path for path in pages if not path.endswith("_index.md"))
    for path in rng.sample(candidates, round(len(candidates) * churn)):
        changed[path] = (
            pages[path] + f"\nChanged after {label}: {' '.join(rng.sample(_WORDS, 12))}.\n"
        )
    return changed


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--output", type=Path, required=True, help="Workspace directory; replaced if present.")
    parser.add_argument("--preset", choices=sorted(PRESETS), default="small", help="Corpus size (default: %(default)s).")
    parser.add_argument("--components", type=int, help="Override the preset's component count.")
    parser.add_argument("--releases", type=int, help="Override the preset's releases per component.")
    parser.add_argument("--pages", type=int, help="Override the preset's pages per docs tree.")
    parser.add_argument("--churn", type=float, default=0.3, help="Fraction of pages changed per release (default: %(default)s).")
    parser.add_argument("--seed", type=int, default=1, help="Random seed (default: %(default)s).")
    return parser


def main(argv: list[str] | None = None) -> int:
    """Generate a corpus and print its size."""

    args = _build_parser().parse_args(argv)
    components, releases, pages = PRESETS[args.preset]
    spec = CorpusSpec(
        components=args.components if args.components is not None else components,
        releases=args.releases if args.releases is not None else releases,
        pages=args.pages if args.pages is not None else pages,
        churn=args.churn,
        seed=args.seed,
    )
    summary = generate_corpus(args.output, spec)
    print(  # noqa: T201
        f"components={summary.components} releases={summary.releases} "
        f"development_pages={summary.development_pages} "
        f"release_pages={summary.release_pages} "
        f"unique_release_pages={summary.unique_release_pages}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
