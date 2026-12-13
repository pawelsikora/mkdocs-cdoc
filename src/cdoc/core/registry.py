"""Register symbols, files, tests and qualified names."""

from __future__ import annotations

import os
from .models import SymbolEntry
from .parser import SymbolKind
from .renderer import anchor_id

class SymbolRegistry:
    """Internal engine component for symbol indexing."""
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
