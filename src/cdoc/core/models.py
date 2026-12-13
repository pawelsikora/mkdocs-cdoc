"""Documentation data structures shared by all adapters."""

from __future__ import annotations

from dataclasses import dataclass, field
from .parser import SymbolKind, IGTTestMeta

@dataclass
class SymbolEntry:
    """Cross-reference target for a registered symbol."""
    name: str
    kind: SymbolKind
    page_uri: str
    anchor: str
    group_title: str = ""


@dataclass
class SourceGroup:
    """Configuration and discovered content for one source tree."""
    root: str
    nav_title: str = "API Reference"
    output_dir: str = "API Reference"
    extensions: list[str] = field(default_factory=lambda: [".c", ".h"])
    exclude: list[str] = field(default_factory=list)
    clang_args: list[str] = field(default_factory=list)
    generate_index: bool = True
    custom_index_pages: list[str] = field(default_factory=list)
    pages: list[dict] = field(default_factory=list)
    # IGT test options
    test_mode: str = ""
    test_group_by: list[str] = field(default_factory=list)
    test_fields: list[str] = field(default_factory=list)
    extract_test_steps: bool = False
    # Runtime state
    discovered: list[str] = field(default_factory=list)
    generated_pages: dict[str, str] = field(default_factory=dict)
    test_metas: dict[str, IGTTestMeta] = field(default_factory=dict)


@dataclass(frozen=True)
class GeneratedPage:
    """A Markdown page, addressed relative to the documentation root."""
    path: str
    content: str
    include_in_navigation: bool = False


@dataclass(frozen=True)
class BuildResult:
    """Generated pages and navigation, without framework-specific objects."""
    pages: tuple[GeneratedPage, ...]
    navigation: list | None
