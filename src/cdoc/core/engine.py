"""Public build orchestration. No MkDocs or Zensical imports."""

from __future__ import annotations

import os
import re
import logging
from pathlib import Path, PurePosixPath
from .config import CdocConfig
from .models import GeneratedPage, BuildResult
from .discovery import SourceDiscovery
from .registry import SymbolRegistry
from .crossrefs import CrossReferences
from .navigation import NavigationBuilder
from .parsing import ParsingService
from .directives import DirectiveExpander
from .pages import PageRenderer

log = logging.getLogger("cdoc")

_VERSION_RE = re.compile(
    r"""['"]?(?:version|VERSION|Version)['"]?\s*[:=]\s*['"]?(\d+\.\d+(?:\.\d+)?)['"]?"""
)


def _read_version(filepath):
    try:
        with open(filepath, "r", encoding="utf-8", errors="replace") as version_file:
            for line in version_file:
                version_match = _VERSION_RE.search(line)
                if version_match:
                    return version_match.group(1)
    except OSError as exc:
        log.warning("cdoc: cannot read version file %s: %s", filepath, exc)
    return None


class CdocEngine(SourceDiscovery, SymbolRegistry, CrossReferences, NavigationBuilder,
                 ParsingService, DirectiveExpander, PageRenderer):
    """One build session; components share its state. Create one per project.

    Call prepare before rendering, and again after source/configuration changes.
    No output is written by this class.
    """

    def __init__(self, config=None):
        self.config = CdocConfig.from_mapping(config)
        self._prepared = False
        self._reset()

    def _reset(self):
        self._cache = {}
        self._groups = []
        self._pages = {}
        self._symbols = {}
        self._symbol_names = set()
        self._ambiguous_files = set()
        self._use_dir_urls = True
        self._version = None
        self._config_dir = os.getcwd()

    def prepare(self, config_dir, *, use_directory_urls=True):
        """Discover sources and register every symbol before rendering pages."""
        self._prepared = False
        self._reset()
        self._config_dir = os.path.abspath(config_dir)
        self._use_dir_urls = use_directory_urls
        self._log_parser_configuration()
        self._groups = self._build_groups(self._config_dir)
        version_file = self.config.version_file
        if version_file:
            self._version = _read_version(os.path.join(self._config_dir, version_file))
        if self.config.autodoc:
            for group in self._groups:
                self._discover_and_register(group)
            if len(self._groups) > 1:
                uri = f"{self.config.autodoc_output_dir}/index.md"
                self._plan_page(uri, "__TOP_INDEX__", None)
            for uri in self._pages:
                validate_page_path(uri)
            log.info("cdoc: %d symbols indexed", len(self._symbols))
        self._prepared = True
        return self

    def _plan_page(self, uri, target, group):
        validate_page_path(uri)
        if uri in self._pages:
            raise ValueError(f"Duplicate generated page: {uri}")
        self._pages[uri] = (target, group)

    def _require_prepared(self):
        if not self._prepared:
            raise RuntimeError("Call CdocEngine.prepare() before rendering")

    @property
    def page_paths(self):
        self._require_prepared()
        return tuple(sorted(self._pages))

    def is_generated_page(self, source_uri: str) -> bool:
        self._require_prepared()
        return source_uri in self._pages

    def transform_markdown(self, markdown: str, source_uri: str) -> str:
        self._require_prepared()
        return self._apply_xrefs(self.expand_directives(markdown), source_uri)

    def render_page(self, source_uri: str) -> str:
        self._require_prepared()
        return self._render_generated_page(source_uri)

    def generate(self, existing_navigation=None) -> BuildResult:
        self._require_prepared()
        navigation = self.navigation(existing_navigation)

        def nav_paths(node):
            if isinstance(node, str):
                yield node
            elif isinstance(node, dict):
                for child in node.values():
                    yield from nav_paths(child)
            elif isinstance(node, list):
                for child in node:
                    yield from nav_paths(child)

        included = set(nav_paths(navigation))

        pages = []
        page_paths = self.page_paths

        total = len(page_paths)

        log.info("Generating %d documentation pages", total)

        for index, uri in enumerate(page_paths, start=1):

            log.info("[%d/%d] Rendering: %s", index, total, uri)

            content = self.render_page(uri)

            pages.append(
                GeneratedPage(
                    uri,
                    content,
                    uri in included,
                )
            )

        pages = tuple(pages)

        log.info("Documentation generation completed")

        return BuildResult(pages, navigation)

    def hidden_page_paths(self, docs_dir):
        """Return custom-index pages that should stay out of automatic nav."""
        self._require_prepared()
        root = Path(docs_dir).resolve()
        paths = set(self.config.custom_index_pages)
        for group in self._groups:
            paths.update(group.custom_index_pages)
        result = set()
        for path in paths:
            absolute = (Path(self._config_dir) / path).resolve()
            if absolute.is_relative_to(root):
                result.add(absolute.relative_to(root).as_posix())
        return result


def validate_page_path(uri: str):
    """Reject paths that could escape a documentation staging directory."""
    path = PurePosixPath(uri)
    if (path.is_absolute() or ".." in path.parts or "\\" in uri
            or ":" in uri or path.suffix != ".md" or str(path) != uri):
        raise ValueError(f"Unsafe generated page path: {uri!r}")
    return path
