"""Build the generated API navigation without framework dependencies."""

from __future__ import annotations

from copy import deepcopy
import os

class NavigationBuilder:
    """Internal engine component for navigation construction."""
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
        """Insert or replace the generated API section in site navigation."""
        top_title = self.config["autodoc_nav_title"]
        output_directory = self.config["autodoc_output_dir"]

        if len(self._groups) == 1:
            source_group = self._groups[0]
            if not source_group.discovered:
                return
            tree = self._build_nav_tree(source_group)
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

    def navigation(self, existing=None):
        """Return a new navigation tree; never mutate the caller's tree."""
        config = {"nav": deepcopy(existing)}
        if self.config["autodoc"]:
            self._inject_nav(config)
        return config["nav"]
