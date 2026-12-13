#!/usr/bin/env python3
"""
Batch convert gtk-doc markup to reST in C/C++ doc comments.

Usage:
    python -m mkdocs_cdoc.convert src/
    python -m mkdocs_cdoc.convert src/engine.h --dry-run
    python -m mkdocs_cdoc.convert src/ --ext .c .h --backup
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import sys

from ...core.parser import gtkdoc_to_rst

_BLOCK_COMMENT_RE = re.compile(r"(/\*\*.*?\*/)", re.DOTALL)


def _convert_doc_comment(match: re.Match[str]) -> str:
    """Convert the comment body while keeping the C comment delimiters."""
    full_comment = match.group(1)
    if not full_comment.startswith("/**"):
        return full_comment

    opening = full_comment[:3]
    closing = full_comment[-2:]
    body = full_comment[3:-2]
    return opening + gtkdoc_to_rst(body) + closing


def convert_file(path, dry_run: bool = False, backup: bool = False) -> bool:
    """Convert one file; return whether its content changes (even in dry-run)."""
    with open(path, "r", encoding="utf-8", errors="replace") as source_file:
        original = source_file.read()

    converted = _BLOCK_COMMENT_RE.sub(_convert_doc_comment, original)
    if converted == original:
        return False
    if dry_run:
        return True

    if backup:
        shutil.copy2(path, path + ".bak")
    with open(path, "w", encoding="utf-8") as source_file:
        source_file.write(converted)
    return True


def _build_argument_parser() -> argparse.ArgumentParser:
    """Define the command-line interface for batch conversion."""
    parser = argparse.ArgumentParser(
        description="Convert gtk-doc markup to reST in C/C++ doc comments"
    )
    parser.add_argument("path", help="File or directory to convert")
    parser.add_argument(
        "--ext",
        nargs="+",
        default=[".c", ".h", ".cpp", ".hpp"],
        help="File extensions to process (default: .c .h .cpp .hpp)",
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="Show what would change without modifying files"
    )
    parser.add_argument("--backup", action="store_true", help="Create .bak files before modifying")
    return parser


def _collect_source_files(target: str, extensions: list[str]) -> list[str]:
    """Collect matching directory entries, or accept an explicitly named file."""
    allowed_extensions = {
        extension if extension.startswith(".") else f".{extension}"
        for extension in extensions
    }
    if os.path.isfile(target):
        return [target]
    if not os.path.isdir(target):
        print(f"error: {target} not found", file=sys.stderr)
        sys.exit(1)

    source_files = []
    for directory, _, filenames in os.walk(target):
        for filename in sorted(filenames):
            _, extension = os.path.splitext(filename)
            if extension.lower() in allowed_extensions:
                source_files.append(os.path.join(directory, filename))
    return source_files


def main() -> None:
    """Run the requested conversion and report the number of changed files."""
    args = _build_argument_parser().parse_args()
    source_files = _collect_source_files(args.path, args.ext)
    changed_count = 0

    for source_path in source_files:
        if convert_file(source_path, dry_run=args.dry_run, backup=args.backup):
            changed_count += 1
            prefix = "[dry-run] " if args.dry_run else ""
            print(f"{prefix}converted: {source_path}")

    status = "would be " if args.dry_run else ""
    print(f"\n{changed_count}/{len(source_files)} files {status}modified")


if __name__ == "__main__":
    main()
