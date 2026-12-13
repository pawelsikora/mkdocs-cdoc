"""Render API pages, indices, IGT catalogs, examples and appendices."""

from __future__ import annotations

import os
import re
import logging
from .parser import SymbolKind
from .renderer import RenderConfig, render_autodoc, render_doc, render_docs, render_single, anchor_id
from .discovery import _source_rel_to_md_uri

log = logging.getLogger("cdoc")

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


class PageRenderer:
    """Internal engine component for complete Markdown page rendering."""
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
