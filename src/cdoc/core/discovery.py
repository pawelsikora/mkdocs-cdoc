"""Source group normalization, file discovery and page planning."""

from __future__ import annotations

import fnmatch
import logging
import os
from .models import SourceGroup
from .parser import parse_igt_test_file

log = logging.getLogger("cdoc")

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


class SourceDiscovery:
    """Internal engine component; uses the engine configuration and registry."""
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

        total = len(group.discovered)

        for index, relative_path in enumerate(
            group.discovered,
            start=1,
        ):
            log.info(
                "[%s] Parsing [%d/%d]: %s",
                group.nav_title,
                index,
                total,
                relative_path,
            )
            uri = _source_rel_to_md_uri(relative_path, group.output_dir)
            absolute_path = os.path.normpath(os.path.join(group.root, relative_path))
            group.generated_pages[uri] = absolute_path
            self._plan_page(uri, absolute_path, group)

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
            self._plan_page(index_uri, "__INDEX__", group)

        if group.test_mode == "igt" and group.test_group_by:
            for field_name in group.test_group_by:
                slug = field_name.lower().replace(" ", "_").replace("-", "_")
                group_page_uri = f"{group.output_dir}/by-{slug}.md"
                group.generated_pages[group_page_uri] = f"__GROUP__{field_name}"
                self._plan_page(group_page_uri, f"__GROUP__{field_name}", group)
