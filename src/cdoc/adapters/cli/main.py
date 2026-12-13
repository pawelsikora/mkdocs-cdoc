"""Command line for framework-independent generation and external site builds."""
from __future__ import annotations

import argparse
import logging
import shutil
import subprocess
import sys

from .staging import stage_project
from .toml_navigation import merge_fragment_file


def main(argv=None):
    parser = argparse.ArgumentParser(prog="cdoc", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("generate", "build"):
        command = commands.add_parser(name, help="Stage Markdown" if name == "generate" else "Stage and build a site")
        command.add_argument("--config", default="mkdocs.yml", help="MkDocs YAML or Zensical TOML project")
        command.add_argument("--cdoc-config", help="Optional separate cdoc.toml; replaces embedded cdoc options")
        command.add_argument("--output", help="New staging directory; default: unique temporary directory")
        if name == "build":
            command.add_argument("--backend", choices=("zensical", "mkdocs"), default="zensical")
            command.add_argument("--strict", action="store_true")
    merge = commands.add_parser("merge-nav", help="Merge a generated TOML navigation fragment")
    merge.add_argument("--config", default="zensical.toml")
    merge.add_argument("--nav", required=True)
    merge.add_argument("--output", required=True)
    parser.add_argument("-v", "--verbose", action="store_true", help="Enable detailed progress logging",)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    try:
        if args.command == "merge-nav":
            print(merge_fragment_file(args.config, args.nav, args.output))
            return 0
        if args.command == "build" and shutil.which(args.backend) is None:
            parser.error(f"{args.backend} executable not installed; install the corresponding extra")
        config = stage_project(args.config, cdoc_file=args.cdoc_config, output=args.output)
        print(config, flush=True)
        if args.command == "build":
            command = [args.backend, "build", "-f", config.name]
            if args.strict:
                command.append("--strict")
            return subprocess.run(command, cwd=config.parent, check=False).returncode
        return 0
    except (OSError, ValueError, TypeError, RuntimeError) as exc:
        print(f"cdoc: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        # Preserve a traceback for unexpected implementation/configuration errors.
        logging.exception("cdoc generation failed: %s", exc)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
