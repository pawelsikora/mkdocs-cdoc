"""Expand cdoc Markdown directives independently of any page object."""

from __future__ import annotations

import re
from .parser import SymbolKind
from .renderer import render_autodoc, render_single

_DIRECTIVE_RE = re.compile(
    r"^(?P<indent>[ \t]*):::[ \t]+(?P<domain>c|cpp):"
    r"(?P<directive>autodoc|autofunction|autostruct|autounion|autoenum|automacro|autovar|autotype)\s*\n"
    r"(?P<body>(?:(?P=indent)[ \t]+:\w+:.*\n)*)",
    re.MULTILINE,
)

_OPTION_RE = re.compile(r"^\s+:(\w+):\s*(.+)$", re.MULTILINE)

_DIRECTIVE_KIND_MAP = {
    "autofunction": SymbolKind.FUNCTION,
    "autostruct": SymbolKind.STRUCT,
    "autounion": SymbolKind.UNION,
    "autoenum": SymbolKind.ENUM,
    "automacro": SymbolKind.MACRO,
    "autovar": SymbolKind.VARIABLE,
    "autotype": SymbolKind.TYPEDEF,
}


class DirectiveExpander:
    """Internal engine component for author-written Markdown."""
    def _handle_directive(self, match):
        """Expand one cdoc directive into generated Markdown."""
        domain = match.group("domain")
        directive = match.group("directive")
        options = {}
        for option_match in _OPTION_RE.finditer(match.group("body")):
            options[option_match.group(1)] = option_match.group(2).strip()
        file_path = options.get("file", "")
        if not file_path:
            return f"<!-- cdoc: missing :file: for {domain}:{directive} -->\n"
        docs = self._parse(self._resolve_file(file_path))
        render_config = self._rcfg(domain)
        if "heading_level" in options:
            try:
                render_config.heading_level = int(options["heading_level"])
            except ValueError:
                pass
        if "members" in options:
            render_config.members = options["members"].lower() in ("true", "yes", "1")
        if directive == "autodoc":
            return render_autodoc(docs, render_config, title=options.get("title"))
        name = options.get("name", "")
        if not name:
            return f"<!-- cdoc: missing :name: for {domain}:{directive} -->\n"
        return render_single(docs, name, kind=_DIRECTIVE_KIND_MAP.get(directive), cfg=render_config)

    def expand_directives(self, markdown: str) -> str:
        return _DIRECTIVE_RE.sub(self._handle_directive, markdown)
