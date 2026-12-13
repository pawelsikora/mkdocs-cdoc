"""Materialize the engine's output as an isolated, buildable documentation tree."""
from __future__ import annotations

from copy import deepcopy
import logging
import re
from pathlib import Path
import shutil
import tempfile
import tomllib

import yaml

from .toml_navigation import merge_navigation, write_fragment, write_project

from ...core import CdocEngine
from ...core.engine import validate_page_path

log = logging.getLogger("cdoc")


def load_project(path: Path) -> dict:
    """Read a plain MkDocs YAML configuration or Zensical project TOML."""
    with path.open("rb") as stream:
        if path.suffix == ".toml":
            config = tomllib.load(stream).get("project")
        else:
            config = yaml.safe_load(stream)
    if not isinstance(config, dict) or not config.get("site_name"):
        raise ValueError(f"Expected a project configuration with site_name: {path}")
    if "INHERIT" in config:
        raise ValueError("Flatten MkDocs INHERIT before staging; inherited paths are ambiguous")
    if config.get("hooks"):
        raise ValueError("Project hooks are not supported by the standalone staging adapter")
    return config


def extract_plugin(config: dict) -> dict:
    """Remove only cdoc from the copied site config; retain the other plugins."""
    plugins = config.get("plugins")
    options = None
    if isinstance(plugins, dict):
        options = plugins.pop("cdoc", None)
    elif isinstance(plugins, list):
        remaining = []
        for entry in plugins:
            if entry == "cdoc":
                options = {}
            elif isinstance(entry, dict) and "cdoc" in entry:
                options = entry["cdoc"] or {}
                others = {key: value for key, value in entry.items() if key != "cdoc"}
                if others:
                    remaining.append(others)
            else:
                remaining.append(entry)
        config["plugins"] = remaining
    elif plugins is not None:
        raise ValueError("plugins must be a list or mapping")
    if options is not None and not isinstance(options, dict):
        raise ValueError("cdoc plugin options must be a mapping")
    return options or {}


def read_cdoc_config(path: Path) -> dict:
    with path.open("rb") as stream:
        options = tomllib.load(stream).get("cdoc")
    if not isinstance(options, dict):
        raise ValueError(f"Expected a [cdoc] table in {path}")
    return options

def copy_tree(
    source: Path,
    destination: Path,
    *,
    allowed_root: Path | None = None,
):
    """Copy files and resolve internal file symlinks."""

    source = source.resolve()
    allowed_root = (allowed_root or source).resolve()

    if not source.is_relative_to(allowed_root):
        raise ValueError(
            f"Source directory points outside allowed root: {source}"
        )

    if not source.is_dir():
        raise ValueError(f"Directory not found: {source}")

    for path in source.rglob("*"):
        if path.is_symlink():
            target = path.resolve(strict=True)

            if not target.is_relative_to(allowed_root):
                raise ValueError(
                    f"Symlink points outside project: {path} -> {target}"
                )

            if not target.is_file():
                raise ValueError(
                    f"Unsupported symlink target: {path} -> {target}"
                )

            log.info(
                "Resolving symlink: %s -> %s",
                path,
                target,
            )

        elif not (path.is_dir() or path.is_file()):
            raise ValueError(
                f"Unsupported filesystem entry: {path}"
            )

    shutil.copytree(
        source,
        destination,
        symlinks=False,
    )

def transform_document(engine, markdown: str, uri: str) -> str:
    """Leave leading YAML metadata alone, as MkDocs does before its page hook."""
    match = re.match(r"\A---[ \t]*\r?\n.*?^(?:---|\.\.\.)[ \t]*(?:\r?\n|$)",
                     markdown, flags=re.MULTILINE | re.DOTALL)
    if match:
        return match.group(0) + engine.transform_markdown(markdown[match.end():], uri)
    return engine.transform_markdown(markdown, uri)


def stage_project(project_file, *, cdoc_file=None, output=None) -> Path:
    """Return a generated site config in a fresh directory, without editing inputs.

    Paths in plugin options resolve relative to the project file, even when
    a separate cdoc.toml overrides those options. The stage owns its site/.
    """
    project_file = Path(project_file).resolve()
    root = project_file.parent
    config = deepcopy(load_project(project_file))
    options = extract_plugin(config)
    if cdoc_file is not None:
        options = read_cdoc_config(Path(cdoc_file))
    docs = (root / config.get("docs_dir", "docs")).resolve()
    if not docs.is_dir():
        raise ValueError(f"Documentation directory not found: {docs}")
    if docs == root or root.is_relative_to(docs):
        raise ValueError("docs_dir must not contain the project configuration")
    engine = CdocEngine(options).prepare(root, use_directory_urls=config.get("use_directory_urls", True))
    hidden = engine.hidden_page_paths(docs)
    if config.get("nav") is None and engine.page_paths:
        # Preserve author-written pages when introducing an explicit API nav.
        config["nav"] = [p.relative_to(docs).as_posix() for p in sorted(docs.rglob("*.md"))
                         if p.relative_to(docs).as_posix() not in hidden]
    fragment = engine.navigation() or []
    result = engine.generate(config.get("nav"))
    if project_file.suffix == ".toml" and config.get("nav") is not None:
        # Compose the same fragment that is exported to disk.
        merged_nav = merge_navigation(config["nav"], fragment)
    else:
        merged_nav = result.navigation
    for page in result.pages:
        if (docs / validate_page_path(page.path)).exists():
            raise ValueError(f"Generated page conflicts with an existing file: {page.path}")
    if output is None:
        stage = Path(tempfile.mkdtemp(prefix="cdoc-build-"))
    else:
        stage = Path(output).resolve()
        if stage.is_relative_to(docs):
            raise ValueError("Staging directory cannot be inside docs_dir")
        stage.mkdir(parents=True, exist_ok=False)
    try:
        target_docs = stage / "docs"
        copy_tree(
            docs,
            target_docs,
            allowed_root=root,
        )
        for path in sorted(target_docs.rglob("*.md")):
            uri = path.relative_to(target_docs).as_posix()
            markdown = path.read_text(encoding="utf-8")
            path.write_text(transform_document(engine, markdown, uri), encoding="utf-8")
        total = len(result.pages)

        for index, page in enumerate(result.pages, start=1):
        
            log.info(
                "Writing [%d/%d]: %s",
                index,
                total,
                page.path,
            )
        
            target = target_docs / validate_page_path(page.path)
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("x", encoding="utf-8") as stream:
                stream.write(page.content)
        if merged_nav is not None:
            config["nav"] = merged_nav
        # All build outputs live inside the new stage, not the original site/.
        config["docs_dir"] = "docs"
        config["site_dir"] = "site"
        theme = config.get("theme")
        if isinstance(theme, dict) and theme.get("custom_dir"):
            custom_dir = (root / theme["custom_dir"]).resolve()

            copy_tree(
                custom_dir,
                stage / "overrides",
                allowed_root=root,
            )
            theme["custom_dir"] = "overrides"
        if project_file.suffix == ".toml":
            write_fragment(stage / "cdoc.nav.toml", fragment)
            destination = stage / "zensical.toml"
            write_project(destination, project_file, config)
        else:
            destination = stage / "mkdocs.yml"
            destination.write_text(yaml.safe_dump(config, sort_keys=False, allow_unicode=True), encoding="utf-8")
        log.info("Staged %d generated pages in %s", len(result.pages), stage)
        return destination
    except BaseException:
        shutil.rmtree(stage)
        raise
