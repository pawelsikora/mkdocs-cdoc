"""Parsing orchestration, cache and comment conversion."""

from __future__ import annotations

import logging
import os
from .parser import CLANG_AVAILABLE, parse_file, parse_file_regex, gtkdoc_to_rst

log = logging.getLogger("cdoc")

class ParsingService:
    """Internal engine component; owns parser selection and cache use."""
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

    def _convert_comments(self, docs):
        if not self.config["convert_gtkdoc"]:
            return
        for doc in docs:
            doc.comment = gtkdoc_to_rst(doc.comment)
            for member in doc.members:
                member.comment = gtkdoc_to_rst(member.comment)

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
