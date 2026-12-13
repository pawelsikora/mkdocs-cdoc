"""
MkDocs plugin for generating API documentation from C/C++ source comments.

This is the main plugin module. It hooks into MkDocs' build lifecycle to
discover source files, parse doc comments, build a cross-reference registry,
and render everything as Markdown pages. Also handles IGT GPU Tools test
catalog generation when configured.
"""

from __future__ import annotations

import fnmatch
import logging
import os
import re
from dataclasses import dataclass, field
from mkdocs.config import config_options
from mkdocs.config.base import Config as MkDocsConfig
from mkdocs.plugins import BasePlugin
from mkdocs.structure.files import File, InclusionLevel

from .parser import (
    SymbolKind,
    parse_file,
    parse_file_regex,
    CLANG_AVAILABLE,
    gtkdoc_to_rst,
    IGTTestMeta,
    parse_igt_test_file,
)
from .renderer import (
    RenderConfig,
    render_autodoc,
    render_doc,
    render_docs,
    render_single,
    anchor_id,
)

log = logging.getLogger("mkdocs.plugins.cdoc")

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

_CPP_EXTS = frozenset({".cpp", ".hpp", ".cc", ".hh", ".cxx", ".hxx"})


def _render_steps_html(steps):
    """Render a list of step items (strings or if-tuples) to HTML."""
    parts = ["<ol>"]
    for item in steps:
        if isinstance(item, tuple) and item[0] == "if":
            _, condition, children = item
            if condition == "otherwise":
                parts.append("</ol><p><em>Otherwise, do following steps:</em></p><ol>")
            else:
                parts.append(
                    f"</ol><p><em>If condition (<code>{condition}</code>) is met, "
                    f"do following steps:</em></p><ol>"
                )
            for child in children:
                if isinstance(child, tuple) and child[0] == "if":
                    parts.append(_render_steps_html([child]))
                else:
                    parts.append(f"<li>{child}</li>")
        else:
            parts.append(f"<li>{item}</li>")
    parts.append("</ol>")
    return "".join(parts)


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


_RST_XREF_RE = re.compile(
    r":(?:c(?:pp)?:)?(?:func|macro|type|const|var|struct|union|enum|member|data|class|test|subtest|file):`([^`]+)`"
)
_BACKTICK_FUNC_RE = re.compile(r"(?<!\[)`(\w+)\(\)`(?!\])")
_BACKTICK_IDENT_RE = re.compile(r"(?<!\[)`(\w[\w-]*)`(?!\])")
_BACKTICK_FILE_RE = re.compile(
    r"(?<!\[)`([\w][\w.-]*/[\w][\w.-]*\.[\w]+|[\w][\w.-]*\.(?:c|h|cpp|hpp|cc|hh|cxx|hxx))`(?!\])"
)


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


class CdocConfig(MkDocsConfig):
    """MkDocs configuration schema for the cdoc plugin."""
    source_root = config_options.Type(str, default="")
    clang_args = config_options.Type(list, default=[])
    sources = config_options.Type(list, default=[])
    heading_level = config_options.Type(int, default=2)
    show_source_link = config_options.Type(bool, default=False)
    source_uri = config_options.Type(str, default="")
    members = config_options.Type(bool, default=True)
    signature_style = config_options.Type(str, default="code")
    convert_rst = config_options.Type(bool, default=True)
    convert_gtkdoc = config_options.Type(bool, default=False)
    auto_xref = config_options.Type(bool, default=True)
    language = config_options.Type(str, default="c")
    parser = config_options.Type(str, default="auto")
    fallback_parser = config_options.Type(bool, default=True)
    autodoc = config_options.Type(bool, default=True)
    autodoc_output_dir = config_options.Type(str, default="API Reference")
    autodoc_nav_title = config_options.Type(str, default="API Reference")
    autodoc_extensions = config_options.Type(list, default=[".c", ".h"])
    autodoc_exclude = config_options.Type(list, default=[])
    autodoc_index = config_options.Type(bool, default=True)
    custom_index_pages = config_options.Type(list, default=[])
    autodoc_pages = config_options.Type(list, default=[])
    project_name = config_options.Type(str, default="")
    version_file = config_options.Type(str, default="")
    test_mode = config_options.Type(str, default="")
    test_group_by = config_options.Type(list, default=[])
    test_fields = config_options.Type(list, default=[])
    appendix_code_usages = config_options.Type(bool, default=False)
    extract_test_steps = config_options.Type(bool, default=False)


def _discover_sources(root, extensions, exclude):
    """Find matching source files while respecting exclusion patterns."""
    source_paths = []
    allowed_extensions = [e if e.startswith(".") else f".{e}" for e in extensions]
    for directory, _, filenames in os.walk(root):
        for filename in sorted(filenames):
            _, ext = os.path.splitext(filename)
            if ext.lower() not in allowed_extensions:
                continue
            relative_path = os.path.relpath(os.path.join(directory, filename), root)
            if any(fnmatch.fnmatch(filename, exclude_pattern) or fnmatch.fnmatch(relative_path, exclude_pattern) for exclude_pattern in exclude):
                continue
            source_paths.append(relative_path)
    return source_paths


def _source_rel_to_md_uri(rel, output_dir):
    return f"{output_dir}/{rel.replace(os.sep, '/')}.md"


class CdocPlugin(BasePlugin[CdocConfig]):

    """Discover, parse, index, and render C/C++ documentation during a MkDocs build."""
    def __init__(self):
        super().__init__()
        self._cache = {}
        self._groups = []
        self._pages = {}
        self._tmpfiles = []
        self._symbols = {}
        self._symbol_names = set()
        self._ambiguous_files = set()
        self._use_dir_urls = True
        self._version = None
        self._render_count = 0

    # ── Symbol registry ──

    def _register_symbols(self, docs, page_uri, group=None):
        """Index documented symbols and their qualified member names."""
        group_title = group.nav_title if group else ""
        for doc in docs:
            symbol_anchor = anchor_id(doc)
            entry = SymbolEntry(
                name=doc.name, kind=doc.kind, page_uri=page_uri, anchor=symbol_anchor, group_title=group_title
            )
            if doc.name not in self._symbols:
                self._symbols[doc.name] = entry
                self._symbol_names.add(doc.name)
            for member in doc.members:
                member_anchor = anchor_id(member)
                member_entry = SymbolEntry(
                    name=member.name,
                    kind=member.kind,
                    page_uri=page_uri,
                    anchor=member_anchor,
                    group_title=group_title,
                )
                qualified = f"{doc.name}.{member.name}"
                if member.name not in self._symbols:
                    self._symbols[member.name] = member_entry
                    self._symbol_names.add(member.name)
                self._symbols[qualified] = member_entry
                self._symbol_names.add(qualified)

    def _resolve_xref(self, name, current_page_uri=None):
        """Resolve a registered name to a page-relative documentation link."""
        clean = name.strip()
        if clean.endswith("()"):
            clean = clean[:-2]

        entry = self._symbols.get(clean)
        if not entry:
            return None

        target = entry.page_uri
        anchor = entry.anchor
        if current_page_uri and target == current_page_uri:
            return f"#{anchor}" if anchor else ""

        if current_page_uri:
            # When use_directory_urls is true, pages are served as
            # foo/bar.c.md -> foo/bar.c/index.html
            # So we need to compute relative paths between directory URLs
            if self._use_dir_urls:
                # Convert .md paths to directory paths for relpath calculation
                # "api/lib/igt_aux.c.md" -> "api/lib/igt_aux.c/"
                target_dir = target.removesuffix(".md") + "/"
                # index.md files are served as the directory root, so
                # "api/core/index.md" is served at "api/core/" not
                # "api/core/index/". Use the containing directory.
                if current_page_uri.endswith("/index.md") or current_page_uri == "index.md":
                    current_dir = os.path.dirname(current_page_uri) + "/"
                else:
                    current_dir = current_page_uri.removesuffix(".md") + "/"
                from_dir = current_dir  # we're "inside" this directory
                relative_url = (
                    os.path.relpath(target_dir.rstrip("/"), from_dir.rstrip("/")).replace(
                        os.sep, "/"
                    )
                    + "/"
                )
            else:
                from_dir = os.path.dirname(current_page_uri)
                relative_url = os.path.relpath(target, from_dir).replace(os.sep, "/")
        else:
            relative_url = target

        # Build the final URL with ?h= highlight parameter and anchor
        if anchor:
            return f"{relative_url}?h={clean}#{anchor}"
        return relative_url

    def _apply_xrefs(self, markdown, current_page_uri=None):
        # Keep example cards safe from cross-reference rewriting
        """Resolve references, preserve example cards, and sanitize rendered output."""
        _EXAMPLE_CARD_RE = re.compile(r'<div class="hm-example">.*?</div>', re.DOTALL)
        protected = {}
        counter = [0]

        def _protect(m):
            key = f"\x00HMEX{counter[0]}\x00"
            protected[key] = m.group(0)
            counter[0] += 1
            return key

        text = _EXAMPLE_CARD_RE.sub(_protect, markdown)

        def replace_rst_ref(m):
            name = m.group(1)
            url = self._resolve_xref(name, current_page_uri)
            display = name.rstrip("()")
            if url:
                return f"[`{display}`]({url})"
            return f"`{display}`"

        text = _RST_XREF_RE.sub(replace_rst_ref, text)

        if self.config["auto_xref"]:
            text = self._auto_xref_backticks(text, current_page_uri)

        # Put the example cards back
        for key, protected_html in protected.items():
            text = text.replace(key, protected_html)

        # MkDocs skips markdown inside raw HTML, so we convert
        # links and backtick spans to proper HTML ourselves
        text = self._md_links_in_html(text)

        # Clean up any leftover C comment artifacts (stray /** or */ lines)
        text = self._sanitize_output(text)

        return text

    # Match markdown links: [text](url)
    _MD_LINK_RE = re.compile(r"\[`?([^]]+?)`?\]\(([^)]+)\)")

    def _md_links_in_html(self, text):
        """Convert markdown links and backtick spans to HTML inside HTML blocks."""
        result = []
        in_html = False
        for line in text.split("\n"):
            stripped = line.strip()
            # Track HTML block context
            if stripped.startswith(
                ("<table", "<thead", "<tbody", "<tr", "<td", "<th", "<div", "<ol", "<ul", "<li")
            ):
                in_html = True
            if stripped.startswith(("</table", "</tbody", "</div>")):
                in_html = True  # still process closing line

            if in_html:
                # Convert [`text`](url) and [text](url) → <a href><code>text</code></a>
                if self._MD_LINK_RE.search(line):
                    line = self._MD_LINK_RE.sub(
                        lambda m: f'<a href="{m.group(2)}"><code>{m.group(1)}</code></a>', line
                    )
                # Convert remaining `text` backtick spans → <code>text</code>
                line = re.sub(r"`([^`]+)`", r"<code>\1</code>", line)

            if stripped.startswith(("</table", "</div>")):
                in_html = False

            result.append(line)
        return "\n".join(result)

    # Regex for lines that are just comment artifacts (not inside code blocks)
    _ARTIFACT_LINE_RE = re.compile(r"^\s*(?:/\*\*|\*\*/|/\*|\*/)\s*$")

    def _sanitize_output(self, text):
        """Remove stray C comment artifacts from rendered markdown."""
        lines = text.split("\n")
        result = []
        in_code = False
        in_html_pre = False
        for line in lines:
            # Leave fenced code blocks alone
            stripped = line.strip()
            if stripped.startswith("```"):
                in_code = not in_code
            if "<pre>" in line or "<code" in line:
                in_html_pre = True
            if "</pre>" in line or "</code>" in line:
                in_html_pre = False

            if not in_code and not in_html_pre:
                # Remove lines that are just /** or **/ or /* or */
                if self._ARTIFACT_LINE_RE.match(line):
                    continue
                # Remove leading /** or **/ at the start of a line that has other content
                line = re.sub(r"^\s*/\*\*\s*$", "", line)
                line = re.sub(r"^\s*\*\*/\s*$", "", line)
            result.append(line)
        return "\n".join(result)

    def _auto_xref_backticks(self, text, current_page_uri=None):
        def replace_file(m):
            name = m.group(1)
            if name not in self._symbol_names:
                return m.group(0)
            url = self._resolve_xref(name, current_page_uri)
            if url:
                return f"[`{name}`]({url})"
            return m.group(0)

        def replace_func(m):
            name = m.group(1)
            url = self._resolve_xref(name, current_page_uri)
            if url:
                return f"[`{name}()`]({url})"
            return m.group(0)

        def replace_ident(m):
            name = m.group(1)
            if name not in self._symbol_names:
                return m.group(0)
            url = self._resolve_xref(name, current_page_uri)
            if url:
                return f"[`{name}`]({url})"
            return m.group(0)

        text = _BACKTICK_FILE_RE.sub(replace_file, text)
        text = _BACKTICK_FUNC_RE.sub(replace_func, text)
        text = _BACKTICK_IDENT_RE.sub(replace_ident, text)
        return text

    # ── Appendix: "Referenced by" code examples ──

    def _extract_code_usages(self, func_name, group, max_results=3):
        """Find up to max_results call sites of func_name across all source groups."""
        usages = []
        call_pattern = re.compile(r"\b" + re.escape(func_name) + r"\s*\(")
        for source_group in self._groups:
            for relative_path in source_group.discovered:
                absolute_path = os.path.join(source_group.root, relative_path)
                try:
                    with open(absolute_path, "r", encoding="utf-8", errors="replace") as source_file:
                        lines = source_file.readlines()
                except OSError:
                    continue

                for call_line_index, line in enumerate(lines):
                    if not call_pattern.search(line):
                        continue
                    stripped = line.strip()

                    # Skip doc comments and comment lines
                    if stripped.startswith(("*", "/*", "//", "/**")):
                        continue
                    # Skip lines inside block comments
                    in_comment = False
                    for previous_index in range(max(0, call_line_index - 5), call_line_index):
                        previous_line = lines[previous_index].strip()
                        if "/*" in previous_line:
                            in_comment = True
                        if "*/" in previous_line:
                            in_comment = False
                    if in_comment:
                        continue

                    # Skip function declarations/definitions (the function itself)
                    if re.match(
                        r"^\s*(?:static\s+|extern\s+|inline\s+|__\w+\s+)*"
                        r"(?:(?:const|unsigned|signed|long|short|struct|enum|union)\s+)*"
                        r"\w[\w\s*]+\b" + re.escape(func_name) + r"\s*\(",
                        stripped,
                    ):
                        continue
                    # Skip #define lines (macro definitions)
                    if stripped.startswith("#"):
                        continue

                    snippet_lines, start_line = self._extract_snippet(lines, call_line_index)
                    if snippet_lines:
                        usages.append((relative_path, start_line + 1, snippet_lines))
                        if len(usages) >= max_results:
                            return usages
        return usages

    def _extract_snippet(self, lines, call_idx, context=12):
        """Extract a code snippet around a function call, bounded by the enclosing block."""
        total = len(lines)

        # Walk backwards to find enclosing function/block start
        start = call_idx
        brace_depth = 0
        for scan_index in range(call_idx, max(-1, call_idx - 80), -1):
            source_line = lines[scan_index]
            brace_depth += source_line.count("}") - source_line.count("{")
            if brace_depth < 0:
                # Found opening brace of enclosing block
                # Look one more line back for the function signature
                if (
                    scan_index > 0
                    and lines[scan_index - 1].strip()
                    and not lines[scan_index - 1].strip().startswith(("/*", "*", "//", "#"))
                ):
                    start = scan_index - 1
                else:
                    start = scan_index
                break
        else:
            start = max(0, call_idx - context)

        # Walk forwards to find end of the statement/block
        end = call_idx
        brace_depth = 0
        for scan_index in range(start, min(total, call_idx + 80)):
            source_line = lines[scan_index]
            brace_depth += source_line.count("{") - source_line.count("}")
            if scan_index > call_idx and brace_depth <= 0:
                end = scan_index
                break
        else:
            end = min(total - 1, call_idx + context)

        # Clamp to reasonable size
        if end - start > 30:
            # Show call_idx in center with context
            start = max(start, call_idx - 15)
            end = min(end, call_idx + 15)

        snippet = [snippet_line.rstrip("\n") for snippet_line in lines[start : end + 1]]
        # Dedent
        if snippet:
            import textwrap

            snippet = textwrap.dedent("\n".join(snippet)).split("\n")
        # Strip leading/trailing blank lines
        while snippet and not snippet[0].strip():
            snippet.pop(0)
            start += 1
        while snippet and not snippet[-1].strip():
            snippet.pop()

        return snippet, start

    def _render_appendix(self, doc_name, group):
        """Build the 'Example usage in code' appendix for a function."""
        code_usages = self._extract_code_usages(doc_name, group) if group else []
        if not code_usages:
            return ""

        parts = ["", "#### Example usage in code", "", '<div class="hm-appendix">', ""]
        for relative_path, line_no, snippet in code_usages:
            code_text = "\n".join(snippet)
            code_text = code_text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            label_text = f"{relative_path}:{line_no}"
            card = (
                f'<div class="hm-example">'
                f'<span class="hm-example-label">{label_text}</span>'
                f'<pre><code class="language-c">{code_text}</code></pre>'
                f"</div>"
            )
            parts += [card, ""]
        parts += ["</div>", ""]
        return "\n".join(parts)

    # ── gtk-doc comment conversion ──

    def _convert_comments(self, docs):
        if not self.config["convert_gtkdoc"]:
            return
        for doc in docs:
            doc.comment = gtkdoc_to_rst(doc.comment)
            for member in doc.members:
                member.comment = gtkdoc_to_rst(member.comment)

    # ── Source group configuration ──

    def _build_groups(self, config_dir):
        """Normalize single-root and multi-root source configuration."""
        source_entries = self.config.get("sources", [])
        if not source_entries:
            root = self.config.get("source_root", "") or "."
            if not os.path.isabs(root):
                root = os.path.normpath(os.path.join(config_dir, root))
            return [
                SourceGroup(
                    root=root,
                    nav_title=self.config["autodoc_nav_title"],
                    output_dir=self.config["autodoc_output_dir"],
                    extensions=self.config["autodoc_extensions"],
                    exclude=self.config["autodoc_exclude"],
                    clang_args=list(self.config["clang_args"]),
                    generate_index=self.config["autodoc_index"],
                    custom_index_pages=list(self.config.get("custom_index_pages", [])),
                    pages=list(self.config.get("autodoc_pages", [])),
                    test_mode=self.config.get("test_mode", ""),
                    test_group_by=list(self.config.get("test_group_by", [])),
                    test_fields=list(self.config.get("test_fields", [])),
                    extract_test_steps=self.config.get("extract_test_steps", False),
                )
            ]

        groups = []
        global_clang = self.config.get("clang_args", [])
        for entry_index, entry in enumerate(source_entries):
            if isinstance(entry, str):
                entry = {"root": entry}
            if not isinstance(entry, dict) or "root" not in entry:
                log.error("cdoc: bad sources[%d], skipping", entry_index)
                continue
            root = entry["root"]
            if not os.path.isabs(root):
                root = os.path.normpath(os.path.join(config_dir, root))
            extra_clang_args = entry.get("clang_args")
            merged_clang_args = list(global_clang) + (list(extra_clang_args) if extra_clang_args else [])
            basename = os.path.basename(root.rstrip("/").rstrip(os.sep)) or "src"

            # IGT config: support both nested "igt:" and flat "test_*" keys
            igt = entry.get("igt", {})
            if igt:
                test_mode = "igt"
            else:
                test_mode = entry.get("test_mode", "")

            igt_group_by = list(igt.get("group_by", entry.get("test_group_by", [])))
            igt_fields = list(igt.get("fields", entry.get("test_fields", [])))
            # Default fields to group_by if not specified
            if not igt_fields and igt_group_by:
                igt_fields = list(igt_group_by)

            groups.append(
                SourceGroup(
                    root=root,
                    nav_title=entry.get("nav_title", f"API ({basename})"),
                    output_dir=entry.get("output_dir", f"api/{basename}"),
                    extensions=entry.get("extensions", self.config["autodoc_extensions"]),
                    exclude=entry.get("exclude", self.config["autodoc_exclude"]),
                    clang_args=merged_clang_args,
                    generate_index=entry.get("index", self.config["autodoc_index"]),
                    custom_index_pages=list(entry.get("custom_index_pages", [])),
                    pages=list(entry.get("pages", [])),
                    test_mode=test_mode,
                    test_group_by=igt_group_by,
                    test_fields=igt_fields,
                    extract_test_steps=igt.get(
                        "extract_steps",
                        entry.get(
                            "extract_test_steps", self.config.get("extract_test_steps", False)
                        ),
                    ),
                )
            )
        return groups

    def _discover_and_register(self, group):
        """Discover a source group, register its symbols, and plan generated pages."""
        group.discovered = []
        group.generated_pages = {}
        if not os.path.isdir(group.root):
            log.error("cdoc: source root missing: %s", group.root)
            return
        group.discovered = _discover_sources(group.root, group.extensions, group.exclude)
        log.info("cdoc: [%s] %d files in %s", group.nav_title, len(group.discovered), group.root)

        for relative_path in group.discovered:
            uri = _source_rel_to_md_uri(relative_path, group.output_dir)
            absolute_path = os.path.normpath(os.path.join(group.root, relative_path))
            group.generated_pages[uri] = absolute_path
            self._pages[uri] = (absolute_path, group)

            docs = self._parse(absolute_path, group)
            self._register_file_symbol(relative_path, uri, group)

            if group.test_mode == "igt":
                test_metadata = parse_igt_test_file(absolute_path, extract_steps=group.extract_test_steps)
                group.test_metas[relative_path] = test_metadata
                self._register_test_symbols(test_metadata, uri, group)
                # Only register parsed symbols (functions, structs, etc.)
                # when there is no test metadata — _mk_test_page skips
                # rendering them when tmeta exists, so the anchors
                # would not exist on the page and cause 404s.
                if not test_metadata:
                    self._register_symbols(docs, uri, group)
            else:
                self._register_symbols(docs, uri, group)

        if group.generate_index and group.discovered:
            index_uri = f"{group.output_dir}/index.md"
            group.generated_pages[index_uri] = "__INDEX__"
            self._pages[index_uri] = ("__INDEX__", group)

        if group.test_mode == "igt" and group.test_group_by:
            for field_name in group.test_group_by:
                slug = field_name.lower().replace(" ", "_").replace("-", "_")
                group_page_uri = f"{group.output_dir}/by-{slug}.md"
                group.generated_pages[group_page_uri] = f"__GROUP__{field_name}"
                self._pages[group_page_uri] = (f"__GROUP__{field_name}", group)

    def _register_test_symbols(self, tmeta, page_uri, group):
        """Register IGT tests and qualified subtest references."""
        group_title = group.nav_title if group else ""
        test_anchor = f"test-{tmeta.name}"
        test_entry = SymbolEntry(
            name=tmeta.name,
            kind=SymbolKind.TEST,
            page_uri=page_uri,
            anchor=test_anchor,
            group_title=group_title,
        )
        if tmeta.name not in self._symbols:
            self._symbols[tmeta.name] = test_entry
            self._symbol_names.add(tmeta.name)

        for sub in tmeta.subtests:
            subtest_anchor = f"subtest-{sub.name}"
            qualified = f"{tmeta.name}@{sub.name}"
            subtest_entry = SymbolEntry(
                name=sub.name,
                kind=SymbolKind.SUBTEST,
                page_uri=page_uri,
                anchor=subtest_anchor,
                group_title=group_title,
            )
            self._symbols[qualified] = subtest_entry
            self._symbol_names.add(qualified)
            if sub.name not in self._symbols:
                self._symbols[sub.name] = subtest_entry
                self._symbol_names.add(sub.name)

    def _register_file_symbol(self, rel, page_uri, group):
        """Index file names and suppress ambiguous unqualified references."""
        group_title = group.nav_title if group else ""
        basename = os.path.basename(rel)
        # Qualified form: group_output_dir_basename/filename e.g. "core/engine.h"
        # Use the last component of output_dir as the group qualifier
        group_slug = os.path.basename(group.output_dir.rstrip("/"))
        qualified = f"{group_slug}/{basename}"
        entry = SymbolEntry(
            name=basename, kind=SymbolKind.FILE, page_uri=page_uri, anchor="", group_title=group_title
        )
        # Always register qualified form
        self._symbols[qualified] = entry
        self._symbol_names.add(qualified)
        # Register bare name only if unique and not already ambiguous
        if basename in self._ambiguous_files:
            pass
        elif basename not in self._symbols:
            self._symbols[basename] = entry
            self._symbol_names.add(basename)
        else:
            existing = self._symbols[basename]
            if existing.kind == SymbolKind.FILE and existing.page_uri != page_uri:
                # Ambiguous — remove bare name so only qualified works
                del self._symbols[basename]
                self._symbol_names.discard(basename)
                # Mark as ambiguous so we don't re-add later
                self._ambiguous_files.add(basename)

    def _build_nav_tree(self, group):
        """Build navigation entries for one source group."""
        nav = []
        if group.generate_index:
            nav.append({"Overview": f"{group.output_dir}/index.md"})
        if group.test_mode == "igt" and group.test_group_by:
            for field_name in group.test_group_by:
                slug = field_name.lower().replace(" ", "_").replace("-", "_")
                label = field_name.replace("_", " ").title()
                nav.append({f"By {label}": f"{group.output_dir}/by-{slug}.md"})
        for page_entry in group.pages:
            if isinstance(page_entry, dict):
                nav.append(page_entry)
            elif isinstance(page_entry, str):
                nav.append(page_entry)
        return nav

    def _inject_nav(self, config):
        """Insert or replace the generated API section in MkDocs navigation."""
        top_title = self.config["autodoc_nav_title"]
        output_directory = self.config["autodoc_output_dir"]

        if len(self._groups) == 1:
            source_group = self._groups[0]
            if not source_group.discovered:
                return
            tree = self._build_nav_tree(source_group)
            if self._version or self.config.get("project_name"):
                tree.insert(0, {"Overview": f"{output_directory}/index.md"})
            section = {top_title: tree}
        else:
            children = [{"Overview": f"{output_directory}/index.md"}]
            for source_group in self._groups:
                if not source_group.discovered:
                    continue
                children.append({source_group.nav_title: self._build_nav_tree(source_group)})
            if len(children) <= 1:
                return
            section = {top_title: children}

        nav = config.get("nav")
        if nav is None:
            config["nav"] = [section]
            return
        for nav_index, item in enumerate(nav):
            if isinstance(item, dict) and top_title in item:
                nav[nav_index] = section
                return
        nav.append(section)

    # ── MkDocs lifecycle hooks ──

    def _log_parser_configuration(self):
        """Report which parsing backend is configured and available."""
        parser_mode = self.config.get("parser", "auto")
        # Log parser configuration up front
        clang_status = "available" if CLANG_AVAILABLE else "not installed"
        log.info("cdoc: libclang %s, parser: %s", clang_status, parser_mode)
        if parser_mode == "clang" and not CLANG_AVAILABLE:
            log.error(
                "cdoc: parser set to 'clang' but libclang is not installed, "
                "build will fail or produce incomplete results"
            )
        elif parser_mode == "auto" and CLANG_AVAILABLE:
            log.info("cdoc: using libclang for parsing")
        elif parser_mode == "auto" and not CLANG_AVAILABLE:
            if self.config["fallback_parser"]:
                log.warning("cdoc: clang not found, falling back to regex parser")
            else:
                log.error("cdoc: clang not found and fallback_parser is disabled")
        elif parser_mode == "regex":
            log.info("cdoc: using regex parser (clang skipped)")

    def on_config(self, config, **kwargs):
        """Reset build state, discover sources, and prepare the navigation."""
        config_dir = os.path.dirname(config.get("config_file_path", "")) or os.getcwd()
        self._log_parser_configuration()

        self._cache.clear()
        self._pages.clear()
        self._tmpfiles.clear()
        self._symbols.clear()
        self._symbol_names.clear()
        self._ambiguous_files.clear()
        self._render_count = 0
        self._groups = self._build_groups(config_dir)
        self._config_dir = config_dir

        self._use_dir_urls = config.get("use_directory_urls", True)

        # Our cross-reference links use directory-style URLs that MkDocs
        # cannot validate against .md source files, so we silence those
        try:
            config["validation"]["links"]["unrecognized_links"] = 0
        except (KeyError, TypeError):
            pass

        self._version = None
        version_file = self.config.get("version_file", "")
        if version_file:
            if not os.path.isabs(version_file):
                version_file = os.path.normpath(os.path.join(config_dir, version_file))
            self._version = _read_version(version_file)
            if self._version:
                log.info("cdoc: project version %s (from %s)", self._version, version_file)

        if not self.config["autodoc"]:
            return config

        for source_group in self._groups:
            self._discover_and_register(source_group)

        if len(self._groups) > 1:
            top_uri = f"{self.config['autodoc_output_dir']}/index.md"
            self._pages[top_uri] = ("__TOP_INDEX__", None)

        self._inject_nav(config)

        symbol_count = len(self._symbols)
        if symbol_count:
            log.info("cdoc: symbol registry built, %d symbols indexed", symbol_count)

        return config

    def on_files(self, files, *, config, **kwargs):
        """Expose generated pages to MkDocs and hide embedded custom index pages."""
        for uri in sorted(self._pages):
            try:
                generated_file = File.generated(config, uri, content="", inclusion=InclusionLevel.NOT_IN_NAV)
            except (AttributeError, TypeError):
                generated_file = File(
                    uri,
                    config["docs_dir"],
                    config["site_dir"],
                    config.get("use_directory_urls", True),
                    inclusion=InclusionLevel.NOT_IN_NAV,
                )
                destination = os.path.join(config["docs_dir"], uri)
                os.makedirs(os.path.dirname(destination), exist_ok=True)
                open(destination, "w").close()
                self._tmpfiles.append(destination)
            generated_file.edit_uri = None
            files.append(generated_file)

        # Mark custom_index_pages files as NOT_IN_NAV so MkDocs
        # doesn't warn about them missing from the nav config
        custom_pages = set()
        docs_dir = config["docs_dir"]
        for source_group in self._groups:
            for page_path in source_group.custom_index_pages:
                custom_pages.add(page_path)
        for page_path in self.config.get("custom_index_pages", []):
            custom_pages.add(page_path)
        if custom_pages:
            # Normalize to paths relative to docs_dir for matching
            normalized = set()
            for page_path in custom_pages:
                absolute_path = page_path
                if not os.path.isabs(absolute_path):
                    absolute_path = os.path.normpath(os.path.join(self._config_dir, page_path))
                # If the file is inside docs_dir, compute relative path
                try:
                    relative_path = os.path.relpath(absolute_path, docs_dir)
                    if not relative_path.startswith(".."):
                        normalized.add(relative_path.replace(os.sep, "/"))
                except ValueError:
                    pass
            for generated_file in files:
                source_path = (getattr(generated_file, "src_path", None) or "").replace(os.sep, "/")
                if source_path in normalized:
                    generated_file.inclusion = InclusionLevel.NOT_IN_NAV

        return files

    def on_page_markdown(self, markdown, *, page, config, files, **kwargs):
        """Render generated pages or expand directives in user-authored pages."""
        src_uri = getattr(page.file, "src_uri", None) or page.file.src_path

        if src_uri in self._pages:
            self._render_count += 1
            total = len(self._pages)
            # Log progress at first page, every 50 pages, and at the last page
            if (
                self._render_count == 1
                or self._render_count % 50 == 0
                or self._render_count == total
            ):
                if self._render_count == total:
                    log.info(
                        "cdoc: rendering complete, %d pages",
                        total,
                    )
                else:
                    log.info(
                        "cdoc: rendering pages... (%d/%d)",
                        self._render_count,
                        total,
                    )

            return self._render_generated_page(src_uri)

        markdown_text = _DIRECTIVE_RE.sub(lambda m: self._handle_directive(m, page), markdown)
        return self._apply_xrefs(markdown_text, src_uri)

    def _render_generated_page(self, src_uri):
        """Dispatch a generated page to its renderer and resolve cross-references."""
        target, group = self._pages[src_uri]
        if target == "__TOP_INDEX__":
            markdown_text = self._mk_top_index()
            return self._apply_xrefs(markdown_text, src_uri)
        if target == "__INDEX__":
            markdown_text = self._mk_index(group)
            return self._apply_xrefs(markdown_text, src_uri)
        if isinstance(target, str) and target.startswith("__GROUP__"):
            field_name = target[len("__GROUP__") :]
            markdown_text = self._mk_group_page(group, field_name, src_uri)
            return self._apply_xrefs(markdown_text, src_uri)
        if group.test_mode == "igt":
            relative_path = os.path.relpath(target, group.root)
            test_metadata = group.test_metas.get(relative_path)
            markdown_text = self._mk_test_page(target, group, test_metadata)
        else:
            markdown_text = self._mk_page(target, group)
        return self._apply_xrefs(markdown_text, src_uri)

    def on_post_build(self, *, config, **kwargs):
        """Remove temporary source files used with older MkDocs versions."""
        docs_dir = config["docs_dir"]
        for temporary_path in self._tmpfiles:
            try:
                os.remove(temporary_path)
            except OSError:
                pass
            directory = os.path.dirname(temporary_path)
            while directory != docs_dir:
                try:
                    os.rmdir(directory)
                except OSError:
                    break
                directory = os.path.dirname(directory)

    # ── A–Z navigation bar ──

    _AZ_CSS = """<style>
.hm-idx{position:sticky;top:var(--md-header-height,0);z-index:2;
background:var(--md-default-bg-color,#fff);border-bottom:1px solid rgba(128,128,128,.2);
padding:8px .8rem;margin:0 -.8rem 16px;text-align:center;
font-family:ui-monospace,SFMono-Regular,monospace;font-size:13px;letter-spacing:1px}
.hm-idx a{display:inline-block;min-width:28px;height:28px;line-height:28px;
text-align:center;text-decoration:none;border-radius:4px;
color:var(--md-typeset-a-color,#1a73e8);transition:background .15s}
.hm-idx a:hover{background:rgba(128,128,128,.12)}
.hm-idx .x{display:inline-block;min-width:28px;height:28px;line-height:28px;
text-align:center;opacity:.2}
.hm-example{position:relative;
background:var(--md-code-bg-color,#f5f5f5);
border:1px solid rgba(128,128,128,.2);border-radius:6px;
margin:0 0 16px;overflow:hidden}
.hm-example-label{display:block;padding:6px 12px;
font-size:11px;font-weight:600;text-transform:uppercase;letter-spacing:.5px;
color:var(--md-default-fg-color--light,#666);
border-bottom:1px solid rgba(128,128,128,.15);
background:rgba(128,128,128,.06)}
.hm-example pre{margin:0!important;border:0!important;border-radius:0!important;
background:transparent!important}
.hm-example code{font-size:12.5px!important;line-height:1.5!important}
.hm-appendix .hm-example{float:none;width:100%;margin:0 0 12px}
@media(min-width:960px){
.hm-example{float:right;clear:right;width:45%;margin:0 0 16px 24px}
}
@media(max-width:959px){
.hm-example{width:100%}
}
.hm-tc-table{width:100%;border-collapse:collapse;margin:16px 0}
.hm-tc-table th{background:var(--md-default-fg-color--lightest,#f0f0f0);
padding:10px 14px;text-align:left;font-size:13px;font-weight:600;
text-transform:uppercase;letter-spacing:.5px;
border-bottom:2px solid var(--md-typeset-a-color,#1a73e8)}
.hm-tc-table td{padding:10px 14px;border-bottom:1px solid rgba(128,128,128,.15);
vertical-align:top;font-size:13.5px;line-height:1.6}
.hm-tc-table tr:hover td{background:rgba(128,128,128,.04)}
.hm-tc-table td:first-child{width:30%;white-space:nowrap}
.hm-tc-table ol{margin:0;padding-left:1.4em}
.hm-tc-table ol li{margin:2px 0}
.hm-tc-table code{font-size:12px;padding:1px 4px;
background:var(--md-code-bg-color,#f5f5f5);border-radius:3px}
.hm-tc-table strong{color:var(--md-typeset-a-color,#1a73e8)}
</style>"""

    def _group_symbols(self, group):
        return {symbol_name: symbol_entry for symbol_name, symbol_entry in self._symbols.items() if symbol_entry.group_title == group.nav_title}

    def _active_letters(self, group):
        symbols = self._group_symbols(group)
        letters = set()
        for symbol_name, symbol_entry in symbols.items():
            if not symbol_name or "@" in symbol_name or "/" in symbol_name or symbol_entry.kind == SymbolKind.FILE:
                continue
            sort_name = symbol_name.lstrip("_")
            if sort_name and sort_name[0].isalpha():
                letters.add(sort_name[0].upper())
        return letters

    def _az_bar(self, group, index_uri=None, current_uri=None, use_directory_urls=True):
        active = self._active_letters(group)
        parts = []
        for letter in "ABCDEFGHIJKLMNOPQRSTUVWXYZ":
            if letter in active:
                if index_uri and current_uri and current_uri != index_uri:
                    if use_directory_urls:
                        current_html_directory = os.path.dirname(current_uri).replace(os.sep, "/")
                        current_html_directory += "/" + os.path.splitext(os.path.basename(current_uri))[0]
                        index_html_directory = os.path.dirname(index_uri).replace(os.sep, "/")
                        relative_url = os.path.relpath(index_html_directory, current_html_directory).replace(os.sep, "/")
                        if not relative_url.endswith("/"):
                            relative_url += "/"
                    else:
                        target_html = index_uri.replace(".md", ".html")
                        current_directory = os.path.dirname(current_uri)
                        relative_url = os.path.relpath(target_html, current_directory).replace(os.sep, "/")
                    parts.append(f'<a href="{relative_url}#{letter}">{letter}</a>')
                else:
                    parts.append(f'<a href="#{letter}">{letter}</a>')
            else:
                parts.append(f'<span class="x">{letter}</span>')
        return self._AZ_CSS + '\n<div class="hm-idx">\n' + "\n".join(parts) + "\n</div>\n\n"

    # ── Page rendering ──

    def _rcfg(self, domain="c"):
        return RenderConfig(
            heading_level=self.config["heading_level"],
            show_source_link=self.config["show_source_link"],
            source_uri=self.config["source_uri"],
            members=self.config["members"],
            signature_style=self.config["signature_style"],
            convert_rst=self.config["convert_rst"],
            language="cpp" if domain == "cpp" else "c",
        )

    def _mk_page(self, abspath, group):
        """Build an API page for one source file."""
        relative_path = os.path.relpath(abspath, group.root)
        docs = self._parse(abspath, group)
        extension = os.path.splitext(abspath)[1]
        render_config = self._rcfg("cpp" if extension.lower() in _CPP_EXTS else "c")
        render_config.heading_level = 2

        page_uri = None
        for uri, (path, _) in self._pages.items():
            if path == abspath:
                page_uri = uri
                break
        index_uri = f"{group.output_dir}/index.md"
        bar = self._az_bar(
            group, index_uri=index_uri, current_uri=page_uri, use_directory_urls=self._use_dir_urls
        )

        header = f"# {os.path.basename(relative_path)}\n\nSource file: `{relative_path.replace(os.sep, '/')}`\n\n"
        if not docs:
            return header + bar + "---\n\n_No documented symbols found in this file._"

        # Render each doc with optional appendix
        rendered_parts = []
        for doc in docs:
            rendered_parts.append(self._render_symbol_with_appendix(doc, render_config, group))

        return header + bar + "---\n\n" + "\n---\n\n".join(rendered_parts)

    def _render_symbol_with_appendix(self, doc, cfg, group):
        """Render a symbol and combine its optional comment and usage appendices."""
        rendered = render_doc(doc, cfg)
        if doc.kind in (SymbolKind.FUNCTION, SymbolKind.MACRO_FUNCTION):
            # Check if renderer already emitted HowTo/Notes from comment
            has_comment_appendix = "<!-- APPENDIX_RENDER_START -->" in rendered
            code_appendix = ""
            if self.config["appendix_code_usages"]:
                code_appendix = self._render_appendix(doc.name, group)

            if has_comment_appendix or code_appendix:
                # Build unified Appendix heading
                appendix_parts = ["", "### Appendix", ""]

                # Extract HowTo/Notes from rendered markdown
                if has_comment_appendix:
                    _, _, rest = rendered.partition("<!-- APPENDIX_RENDER_START -->")
                    comment_appendix, _, after = rest.partition("<!-- APPENDIX_RENDER_END -->")
                    # Remove markers from rendered
                    rendered = (
                        rendered[: rendered.index("<!-- APPENDIX_RENDER_START -->")] + after
                    )
                    appendix_parts.append(comment_appendix.strip())
                    appendix_parts.append("")

                # Add code usages between HowTo and Notes if both exist
                if code_appendix:
                    appendix_parts.append(code_appendix)

                rendered += "\n".join(appendix_parts)

        return rendered

    def _mk_top_index(self):
        """Build the project-level overview across all source groups."""
        top_title = self.config["autodoc_nav_title"]
        project_name = self.config.get("project_name", "") or top_title
        lines = [f"# API Reference for {project_name}", ""]

        if self._version:
            lines += [
                '<div style="padding:12px 16px;border-left:4px solid var(--md-typeset-a-color,#1a73e8);'
                "background:var(--md-admonition-bg-color,rgba(68,138,255,.1));"
                'border-radius:4px;margin-bottom:16px">',
                f"<strong>Version {self._version}</strong>",
                "</div>",
                "",
            ]

        symbol_count = len(self._symbols)
        group_count = sum(1 for source_group in self._groups if source_group.discovered)
        lines += [
            f"This reference covers {symbol_count} documented symbols "
            f"across {group_count} source {'group' if group_count == 1 else 'groups'}.",
            "",
        ]

        lines += ["## Sources", ""]
        for source_group in self._groups:
            if not source_group.discovered:
                continue
            file_count = len(source_group.discovered)
            index_uri = f"{source_group.output_dir}/index.md"
            top_uri = f"{self.config['autodoc_output_dir']}/index.md"
            link = os.path.relpath(index_uri, os.path.dirname(top_uri)).replace(os.sep, "/")
            description = ""
            if source_group.test_mode == "igt":
                test_count = len(source_group.test_metas)
                subtest_count = sum(len(test_metadata.subtests) for test_metadata in source_group.test_metas.values())
                description = f" — {test_count} tests, {subtest_count} subtests"
            else:
                symbols = {symbol_name: symbol_entry for symbol_name, symbol_entry in self._symbols.items() if symbol_entry.group_title == source_group.nav_title}
                description = f" — {len(symbols)} symbols"
            lines.append(f"- **[{source_group.nav_title}]({link})** — {file_count} files{description}")
        lines.append("")

        # Embed markdown content from top-level custom_index_pages
        top_pages = list(self.config.get("custom_index_pages", []))
        if top_pages:
            for page_path in top_pages:
                absolute_path = page_path
                if not os.path.isabs(absolute_path):
                    candidate = os.path.normpath(os.path.join(self._config_dir, page_path))
                    if os.path.isfile(candidate):
                        absolute_path = candidate
                if os.path.isfile(absolute_path):
                    with open(absolute_path, "r", encoding="utf-8", errors="replace") as source_file:
                        content = source_file.read().strip()
                    if content:
                        lines += ["---", "", content, ""]
                else:
                    log.warning("cdoc: custom_index_pages file not found: %s", page_path)

        return "\n".join(lines)

    def _mk_index(self, group):
        """Build a source-group overview and alphabetical symbol index."""
        index_uri = f"{group.output_dir}/index.md"
        bar = self._az_bar(
            group, index_uri=index_uri, current_uri=index_uri, use_directory_urls=self._use_dir_urls
        )

        lines = [f"# {group.nav_title}", ""]

        if self._version:
            lines += [
                '<div style="padding:12px 16px;border-left:4px solid var(--md-typeset-a-color,#1a73e8);'
                "background:var(--md-admonition-bg-color,rgba(68,138,255,.1));"
                'border-radius:4px;margin-bottom:16px">',
                f"<strong>Version {self._version}</strong>",
                "</div>",
                "",
            ]

        if group.test_mode == "igt":
            total_tests = len(group.test_metas)
            total_subtests = sum(len(test_metadata.subtests) for test_metadata in group.test_metas.values())
            lines += [
                f"Test documentation generated from C/C++ sources. "
                f"{total_tests} tests, {total_subtests} subtests.",
                "",
            ]
        else:
            file_count = len(group.discovered)
            symbols = self._group_symbols(group)
            symbol_count = len({symbol_name for symbol_name in symbols if "@" not in symbol_name})
            lines += [f"{file_count} source files, {symbol_count} documented symbols.", ""]

        lines.append(bar)

        # Embed markdown content from custom_index_pages (before Source Files)
        if group.custom_index_pages:
            for page_path in group.custom_index_pages:
                absolute_path = page_path
                if not os.path.isabs(absolute_path):
                    # Try relative to config dir (project root) first
                    candidate = os.path.normpath(os.path.join(self._config_dir, page_path))
                    if os.path.isfile(candidate):
                        absolute_path = candidate
                    else:
                        # Try relative to source group root
                        candidate = os.path.normpath(os.path.join(group.root, page_path))
                        if os.path.isfile(candidate):
                            absolute_path = candidate
                        else:
                            absolute_path = candidate  # will fail below
                if os.path.isfile(absolute_path):
                    with open(absolute_path, "r", encoding="utf-8", errors="replace") as source_file:
                        content = source_file.read().strip()
                    if content:
                        lines += ["", content, "", "---", ""]
                else:
                    log.warning("cdoc: custom_index_pages file not found: %s", page_path)

        self._append_source_file_index(lines, group)
        self._append_symbol_index(lines, group)

        return "\n".join(lines)

    def _append_source_file_index(self, lines, group):
        """Append source file tables grouped by their relative directories."""
        by_dir = {}
        for relative_path in sorted(group.discovered):
            directory = os.path.dirname(relative_path).replace(os.sep, "/") or ""
            by_dir.setdefault(directory, []).append(relative_path)
        lines += ["## Source Files", ""]
        for directory in sorted(by_dir):
            if directory:
                lines += [f"### {directory}/", ""]
            if group.test_mode == "igt":
                lines.append("| File | Test | Subtests | Description |")
                lines.append("|------|------|----------|-------------|")
            else:
                lines.append("| File | Symbols |")
                lines.append("|------|---------|")
            for relative_path in by_dir[directory]:
                uri = _source_rel_to_md_uri(relative_path, group.output_dir)
                link = uri[len(group.output_dir) + 1 :]
                filename = os.path.basename(relative_path)
                if group.test_mode == "igt":
                    test_metadata = group.test_metas.get(relative_path)
                    test_name = test_metadata.name if test_metadata else filename
                    subtest_count = len(test_metadata.subtests) if test_metadata else 0
                    description = test_metadata.fields.get("description", "") if test_metadata else ""
                    if len(description) > 50:
                        description = description[:47] + "..."
                    lines.append(f"| [{filename}]({link}) | {test_name} | {subtest_count} | {description} |")
                else:
                    absolute_source_path = os.path.normpath(os.path.join(group.root, relative_path))
                    symbol_count = len(self._parse(absolute_source_path, group))
                    lines.append(
                        f"| [{filename}]({link}) | {symbol_count} documented symbol{'s' if symbol_count != 1 else ''} |"
                    )
            lines.append("")

    def _append_symbol_index(self, lines, group):
        """Append the alphabetical index of documented symbols."""
        lines += ["---", "", "## Symbol Index", ""]
        symbols = self._group_symbols(group)
        by_letter = {}
        for name, entry in sorted(symbols.items()):
            if not name:
                continue
            if "@" in name or "/" in name:
                continue
            if entry.kind == SymbolKind.FILE:
                continue
            # Sort key: strip leading underscores to determine letter
            sort_name = name.lstrip("_")
            if not sort_name or not sort_name[0].isalpha():
                continue
            letter = sort_name[0].upper()
            by_letter.setdefault(letter, []).append((name, entry))

        from .renderer import _KIND_LABELS

        for ch in "ABCDEFGHIJKLMNOPQRSTUVWXYZ":
            entries = by_letter.get(ch, [])
            lines.append(f'<a id="{ch}"></a>')
            lines.append("")
            lines.append(f"### {ch}")
            lines.append("")
            if not entries:
                lines += ["*No symbols.*", ""]
                continue
            for name, entry in sorted(entries, key=lambda x: x[0].lstrip("_").lower()):
                kind_label = _KIND_LABELS.get(entry.kind, "")
                page_link = entry.page_uri[len(group.output_dir) + 1 :]
                display = (
                    f"{name}()"
                    if entry.kind in (SymbolKind.FUNCTION, SymbolKind.MACRO_FUNCTION)
                    else name
                )
                lines.append(f"- [`{display}`]({page_link}#{entry.anchor}) — {kind_label}")
            lines.append("")

    def _mk_test_page(self, abspath, group, tmeta):
        """Render IGT test metadata and subtest details for one source file."""
        relative_path = os.path.relpath(abspath, group.root)
        docs = self._parse(abspath, group)
        extension = os.path.splitext(abspath)[1]
        render_config = self._rcfg("cpp" if extension.lower() in _CPP_EXTS else "c")
        render_config.heading_level = 3

        page_uri = None
        for uri, (path, _) in self._pages.items():
            if path == abspath:
                page_uri = uri
                break
        index_uri = f"{group.output_dir}/index.md"
        bar = self._az_bar(
            group, index_uri=index_uri, current_uri=page_uri, use_directory_urls=self._use_dir_urls
        )

        lines = []

        if tmeta:
            lines.append(f'<a id="test-{tmeta.name}"></a>')
            lines.append("")
            lines.append(f"# {tmeta.name}")
            lines.append("")
            desc = tmeta.fields.get("description", "")
            if desc:
                lines += [desc, ""]

            show_fields = group.test_fields or [field_name for field_name in tmeta.fields if field_name != "description"]
            if show_fields:
                lines.append("| Field | Value |")
                lines.append("|-------|-------|")
                for fk in show_fields:
                    fv = self._get_field(tmeta.fields, fk, "")
                    if fv and fk != "description":
                        label = fk.replace("_", " ").title()
                        lines.append(f"| {label} | {fv} |")
                lines.append("")

            lines.append(f"Source file: `{relative_path.replace(os.sep, '/')}`")
            lines.append("")
            lines.append(bar)
            lines.append("---")
            lines.append("")

            if tmeta.subtests:
                lines.append(f"## Subtests ({len(tmeta.subtests)})")
                lines.append("")
                show_steps = group.extract_test_steps
                # Build HTML table
                lines.append('<table class="hm-tc-table">')
                col2_header = "Steps" if show_steps else "Description"
                lines.append(
                    "<thead><tr>" "<th>TC (Subtest)</th>" f"<th>{col2_header}</th>" "</tr></thead>"
                )
                lines.append("<tbody>")
                for subtest in sorted(tmeta.subtests, key=lambda item: item.name.lower()):
                    lines.append(self._render_subtest_row(subtest, show_steps))

                lines.append("</tbody></table>")
                lines.append("")
                lines.append("")
        else:
            lines.append(f"# {os.path.basename(relative_path)}")
            lines.append("")
            lines.append(f"Source file: `{relative_path.replace(os.sep, '/')}`")
            lines.append("")
            lines.append(bar)
            lines.append("---")
            lines.append("")

        if docs and not tmeta:
            lines.append("## Functions & Symbols")
            lines.append("")
            lines.append(render_docs(docs, render_config))

        return "\n".join(lines)

    def _render_subtest_row(self, subtest, show_steps):
        """Render the test-case cell and its steps or description cell."""
        subtest_description = subtest.fields.get("description", "")
        is_dynamic = subtest.fields.get("dynamic") == "true"
        extra = {
            field_name: field_value for field_name, field_value in subtest.fields.items() if field_name not in ("description", "dynamic")
        }

        # TC cell: name + extra fields
        test_case_parts = [f'<a id="subtest-{subtest.name}"></a>', f"<strong>{subtest.name}</strong>"]
        if show_steps and subtest_description:
            test_case_parts.append(f"<br><em>{subtest_description}</em>")
        for field_name, field_value in extra.items():
            label = field_name.replace("_", " ").title()
            test_case_parts.append(f"<br><small><strong>{label}:</strong> {field_value}</small>")
        if is_dynamic:
            test_case_parts.append(
                "<br><small><em>Dynamic subtest — names generated at runtime.</em></small>"
            )
        test_case_html = "".join(test_case_parts)

        # Col2 cell: steps or description
        if show_steps:
            if subtest.steps:
                details_html = _render_steps_html(subtest.steps)
            elif subtest_description:
                details_html = f"<ol><li>{subtest_description}</li></ol>"
            else:
                details_html = "<em>No steps extracted.</em>"
        else:
            details_html = subtest_description if subtest_description else "<em>No description.</em>"

        return f"<tr><td>{test_case_html}</td><td>{details_html}</td></tr>"

    def _mk_group_page(self, group, field_name, current_uri):
        index_uri = f"{group.output_dir}/index.md"
        bar = self._az_bar(
            group,
            index_uri=index_uri,
            current_uri=current_uri,
            use_directory_urls=self._use_dir_urls,
        )

        label = field_name.replace("_", " ").title()
        lines = [f"# {group.nav_title} — By {label}", ""]
        lines.append(bar)

        # Check if this field exists at test level or subtest level
        is_subtest_field = self._is_subtest_field(group, field_name)

        if is_subtest_field:
            lines += self._render_subtest_group_page(group, field_name)
        else:
            lines += self._render_test_group_page(group, field_name)

        return "\n".join(lines)

    @staticmethod
    def _get_field(fields, name, default=None):
        """Look up a field with flexible name matching (underscore/hyphen/space)."""
        if name in fields:
            return fields[name]
        # Try alternate forms: sub_category <-> sub-category <-> Sub category
        alt_hyphen = name.replace("_", "-")
        if alt_hyphen in fields:
            return fields[alt_hyphen]
        alt_under = name.replace("-", "_")
        if alt_under in fields:
            return fields[alt_under]
        alt_space = name.replace("_", " ")
        if alt_space in fields:
            return fields[alt_space]
        alt_space2 = name.replace("-", " ")
        if alt_space2 in fields:
            return fields[alt_space2]
        return default

    def _is_subtest_field(self, group, field_name):
        """Check if field_name is primarily a subtest-level field."""
        test_hits = 0
        subtest_hits = 0
        for relative_path, test_metadata in group.test_metas.items():
            if self._get_field(test_metadata.fields, field_name) is not None:
                test_hits += 1
            for sub in test_metadata.subtests:
                if self._get_field(sub.fields, field_name) is not None:
                    subtest_hits += 1
        return subtest_hits > test_hits

    def _render_test_group_page(self, group, field_name):
        """Group page where field is at the test level (category, mega_feature, etc.)."""
        lines = []
        grouped = {}
        total_tests = 0
        total_subtests = 0
        for relative_path, tmeta in group.test_metas.items():
            value = self._get_field(tmeta.fields, field_name, "Uncategorized")
            grouped.setdefault(value, []).append((relative_path, tmeta))
            total_tests += 1
            total_subtests += len(tmeta.subtests)

        lines += [f"{total_tests} tests, {total_subtests} subtests.", "", "---", ""]

        for value in sorted(grouped.keys()):
            entries = grouped[value]
            sub_count = sum(len(t.subtests) for _, t in entries)
            lines.append(f"## {value}")
            lines.append("")
            lines.append(f"*{len(entries)} tests, {sub_count} subtests*")
            lines.append("")
            for relative_path, tmeta in sorted(entries, key=lambda x: x[1].name.lower()):
                uri = _source_rel_to_md_uri(relative_path, group.output_dir)
                link = uri[len(group.output_dir) + 1 :]
                test_desc = self._get_field(tmeta.fields, "description", "")
                lines.append(f"### [{tmeta.name}]({link}#test-{tmeta.name})")
                lines.append("")
                if test_desc:
                    lines.append(f"*{test_desc}*")
                    lines.append("")
                if tmeta.subtests:
                    lines.append("| Subtest | Description |")
                    lines.append("|---------|-------------|")
                    for sub in sorted(tmeta.subtests, key=lambda subtest: subtest.name.lower()):
                        subtest_description = sub.fields.get("description", "")
                        if len(subtest_description) > 80:
                            subtest_description = subtest_description[:77] + "..."
                        lines.append(f"| [{sub.name}]({link}#subtest-{sub.name})" f" | {subtest_description} |")
                    lines.append("")
                else:
                    lines.append("*No subtests.*")
                    lines.append("")

        return lines

    def _render_subtest_group_page(self, group, field_name):
        """Group page where field is at the subtest level (functionality, etc.)."""
        lines = []
        grouped = {}
        total_subtests = 0
        for relative_path, test_metadata in group.test_metas.items():
            for sub in test_metadata.subtests:
                value = self._get_field(sub.fields, field_name, "Uncategorized")
                grouped.setdefault(value, []).append((relative_path, test_metadata, sub))
                total_subtests += 1

        total_groups = len(grouped)
        lines += [f"{total_groups} groups, {total_subtests} subtests.", "", "---", ""]

        for value in sorted(grouped.keys()):
            entries = grouped[value]
            lines.append(f"## {value}")
            lines.append("")
            lines.append(f"*{len(entries)} subtests*")
            lines.append("")
            # Group entries by test
            by_test = {}
            for relative_path, test_metadata, sub in entries:
                by_test.setdefault((relative_path, test_metadata.name), (test_metadata, []))[1].append(sub)
            for (relative_path, test_name), (test_metadata, subtests) in sorted(
                by_test.items(), key=lambda x: x[0][1].lower()
            ):
                uri = _source_rel_to_md_uri(relative_path, group.output_dir)
                link = uri[len(group.output_dir) + 1 :]
                lines.append(f"### [{test_metadata.name}]({link}#test-{test_metadata.name})")
                lines.append("")
                lines.append("| Subtest | Description |")
                lines.append("|---------|-------------|")
                for sub in sorted(subtests, key=lambda subtest: subtest.name.lower()):
                    description = sub.fields.get("description", "")
                    if len(description) > 80:
                        description = description[:77] + "..."
                    lines.append(f"| [{sub.name}]({link}#subtest-{sub.name})" f" | {description} |")
                lines.append("")

        return lines

    def _parse(self, filepath, group=None):
        """Read cached documentation or parse the file with the configured backend."""
        absolute_path = os.path.normpath(filepath)
        if absolute_path in self._cache:
            return self._cache[absolute_path]
        if not os.path.isfile(absolute_path):
            log.error("cdoc: file not found: %s", absolute_path)
            return []

        clang_args = group.clang_args if group else self.config["clang_args"]

        docs = []
        parser_mode = self.config.get("parser", "auto")
        use_clang = CLANG_AVAILABLE and parser_mode in ("auto", "clang")
        use_regex = parser_mode == "regex" or (not use_clang and self.config["fallback_parser"])
        need_fallback = not use_clang

        if use_clang:
            try:
                docs = parse_file(absolute_path, clang_args=clang_args)
            except Exception as exc:
                if self.config["fallback_parser"]:
                    log.debug(
                        "cdoc: clang failed on %s (%s), trying regex",
                        absolute_path,
                        exc,
                    )
                    need_fallback = True
                else:
                    log.error("cdoc: parse error %s: %s", absolute_path, exc)

        if need_fallback and (use_regex or self.config["fallback_parser"]):
            try:
                docs = parse_file_regex(absolute_path)
            except Exception as exc:
                log.error("cdoc: regex fallback failed for %s: %s", absolute_path, exc)
                docs = []

        self._convert_comments(docs)
        self._cache[absolute_path] = docs
        return docs

    def _resolve_file(self, path):
        """Resolve a configured source path against the source roots."""
        if os.path.isabs(path):
            return path
        for source_group in self._groups:
            full = os.path.normpath(os.path.join(source_group.root, path))
            if os.path.isfile(full):
                return full
        if self._groups:
            return os.path.normpath(os.path.join(self._groups[0].root, path))
        return os.path.normpath(path)

    def _handle_directive(self, match, page):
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
