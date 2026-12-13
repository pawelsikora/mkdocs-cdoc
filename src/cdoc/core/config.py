"""Framework-independent configuration; keeps all legacy cdoc keys."""

from __future__ import annotations

from collections.abc import Mapping, Iterator
from dataclasses import dataclass, field
from copy import deepcopy
from typing import get_type_hints

@dataclass
class CdocConfig(Mapping):
    """Validated top-level options, accessible by attribute or mapping key."""
    source_root: str = ''
    clang_args: list = field(default_factory=list)
    sources: list = field(default_factory=list)
    heading_level: int = 2
    show_source_link: bool = False
    source_uri: str = ''
    members: bool = True
    signature_style: str = 'code'
    convert_rst: bool = True
    convert_gtkdoc: bool = False
    auto_xref: bool = True
    language: str = 'c'
    parser: str = 'auto'
    fallback_parser: bool = True
    autodoc: bool = True
    autodoc_output_dir: str = 'API Reference'
    autodoc_nav_title: str = 'API Reference'
    autodoc_extensions: list = field(default_factory=lambda: ['.c', '.h'])
    autodoc_exclude: list = field(default_factory=list)
    autodoc_index: bool = True
    custom_index_pages: list = field(default_factory=list)
    autodoc_pages: list = field(default_factory=list)
    project_name: str = ''
    version_file: str = ''
    test_mode: str = ''
    test_group_by: list = field(default_factory=list)
    test_fields: list = field(default_factory=list)
    appendix_code_usages: bool = False
    extract_test_steps: bool = False

    def __getitem__(self, key):
        if key not in self.__dataclass_fields__:
            raise KeyError(key)
        return getattr(self, key)

    def __iter__(self) -> Iterator[str]:
        return iter(self.__dataclass_fields__)

    def __len__(self):
        return len(self.__dataclass_fields__)

    @classmethod
    def from_mapping(cls, options: Mapping | None = None):
        """Create an independent configuration and reject unknown or mistyped keys."""
        options = dict(options or {})
        types = get_type_hints(cls)
        for key, value in options.items():
            if key not in types:
                raise ValueError(f"Unknown cdoc option: {key}")
            if type(value) is not types[key]:
                raise ValueError(f"cdoc option {key!r} must be {types[key].__name__}")
        result = cls(**deepcopy(options))
        if result.parser not in ("auto", "clang", "regex"):
            raise ValueError("parser must be auto, clang or regex")
        return result
