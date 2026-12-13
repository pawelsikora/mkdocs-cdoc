"""Resolve registered symbols and rewrite documentation links."""

from __future__ import annotations

import os
import re
import posixpath


_RST_XREF_RE = re.compile(
    r":(?:c(?:pp)?:)?(?:func|macro|type|const|var|struct|union|enum|member|data|class|test|subtest|file):`([^`]+)`"
)

_BACKTICK_FUNC_RE = re.compile(r"(?<!\[)`(\w+)\(\)`(?!\])")

_BACKTICK_IDENT_RE = re.compile(r"(?<!\[)`(\w[\w-]*)`(?!\])")

_BACKTICK_FILE_RE = re.compile(
    r"(?<!\[)`([\w][\w.-]*/[\w][\w.-]*\.[\w]+|[\w][\w.-]*\.(?:c|h|cpp|hpp|cc|hh|cxx|hxx))`(?!\])"
)


class CrossReferences:
    """Internal engine component using the completed symbol registry."""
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
                # Work in site-relative POSIX paths, including root index.md.
                def page_directory(uri):
                    if posixpath.basename(uri) == "index.md":
                        return posixpath.dirname(uri) or "."
                    return uri.removesuffix(".md")

                relative_url = posixpath.relpath(
                    page_directory(target), page_directory(current_page_uri)
                ) + "/"
            else:
                from_dir = posixpath.dirname(current_page_uri) or "."
                relative_url = posixpath.relpath(target, from_dir)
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
