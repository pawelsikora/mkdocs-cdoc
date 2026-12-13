"""Thin MkDocs 1.6+ adapter. All documentation logic lives in cdoc.core."""
from pathlib import Path
from mkdocs.plugins import BasePlugin
from mkdocs.structure.files import File, InclusionLevel
from .config import CdocConfig
from ...core import CdocEngine


class CdocPlugin(BasePlugin[CdocConfig]):
    """Expose the legacy cdoc plugin entry point and configuration."""

    def on_config(self, config, **kwargs):
        config_file = config.get("config_file_path")
        config_dir = Path(config_file).resolve().parent if config_file else Path.cwd()
        self.engine = CdocEngine(self.config)
        self.engine.prepare(config_dir, use_directory_urls=config.get("use_directory_urls", True))
        # Preserve the legacy link-validation behavior for generated site-relative links.
        try:
            config["validation"]["links"]["unrecognized_links"] = 0
        except (KeyError, TypeError):
            pass
        config["nav"] = self.engine.navigation(config.get("nav"))
        return config

    def on_files(self, files, *, config, **kwargs):
        known = {file.src_uri for file in files}
        hidden = self.engine.hidden_page_paths(config["docs_dir"])
        for uri in self.engine.page_paths:
            if uri in known:
                raise ValueError(f"Generated cdoc page conflicts with an existing file: {uri}")
            generated = File.generated(config, uri, content="",
                                       inclusion=InclusionLevel.NOT_IN_NAV)
            generated.edit_uri = None
            files.append(generated)
        for file in files:
            if file.src_uri in hidden:
                file.inclusion = InclusionLevel.NOT_IN_NAV
        return files

    def on_page_markdown(self, markdown, *, page, config, files, **kwargs):
        uri = page.file.src_uri
        if self.engine.is_generated_page(uri):
            return self.engine.render_page(uri)
        return self.engine.transform_markdown(markdown, uri)

    # No post-build cleanup: File.generated uses in-memory content.
