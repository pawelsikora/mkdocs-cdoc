# Standalone Cdoc and Zensical

Cdoc can generate C/C++ API documentation and IGT test catalogs before the site generator runs. Use this workflow with Zensical instead of registering Cdoc as a MkDocs plugin. The existing MkDocs integration remains available.

## Installation

Use Python 3.11 or newer. Install from a checkout containing the standalone CLI (older MkDocs-only releases do not provide it):

```bash
cd /path/to/mkdocs-cdoc
python3.11 -m venv .venv
source .venv/bin/activate
python -m pip install -e '.[zensical,clang]'
cdoc generate --help
```

The `clang` extra is optional for regex parsing. Install any additional Markdown extensions required by your site in the same environment.

## Configure the source project

Run subsequent commands from the root of the C/C++ repository, with the environment still active. Keep the site and generator configuration separate:

```text
project/
├── docs/
│   └── index.md
├── src/
├── cdoc.toml
└── zensical.toml
```

Create `cdoc.toml`:

```toml
[cdoc]
source_root = "src"
parser = "auto"
autodoc = true
autodoc_output_dir = "api_reference"
autodoc_nav_title = "API Reference"
convert_rst = true
convert_gtkdoc = true
```

Keep your existing `zensical.toml`. If you define explicit navigation, reserve a top-level entry with the same title as `autodoc_nav_title`. For example:

```toml
[project]
site_name = "My Project"
docs_dir = "docs"
site_dir = "site"
nav = [
    { "Home" = "index.md" },
    { "API Reference" = [] },
]
```

Merge these settings into your existing `[project]` table; do not declare that table twice. Remove any legacy Cdoc plugin registration when using standalone generation. Cdoc options belong in `[cdoc]`, not `[project]`. Source paths are relative to the directory containing the site configuration.

## Generate, build and preview

Choose a new output directory outside `docs/`:

```bash
cdoc generate \
    --config zensical.toml \
    --cdoc-config cdoc.toml \
    --output .build/igt-docs
```

On success, Cdoc prints the path to the generated configuration. The build directory contains:

```text
.build/igt-docs/
├── cdoc.nav.toml
├── zensical.toml
└── docs/
    ├── index.md
    └── api_reference/
        └── index.md
```

Build or preview using that configuration, **not the original one**:

```bash
zensical build -f .build/igt-docs/zensical.toml
zensical serve -f .build/igt-docs/zensical.toml
```

Open <http://localhost:8000/>. The built HTML is in `.build/igt-docs/site/`.

Alternatively, generate and build in one command (use a fresh output directory):

```bash
cdoc build \
    --backend zensical \
    --config zensical.toml \
    --cdoc-config cdoc.toml \
    --output .build/igt-docs
```

To regenerate after changing source comments, stop the preview server and remove the previous **generated** stage only, or choose another output directory:

```bash
rm -rf -- .build/igt-docs
cdoc generate --config zensical.toml --cdoc-config cdoc.toml --output .build/igt-docs
zensical serve -f .build/igt-docs/zensical.toml
```

Do not put manually maintained files in the stage. Zensical's preview watches staged files, not the original C/C++ inputs; regenerate when those inputs change. Without `--output`, Cdoc uses a temporary directory and prints its path.

## Navigation fragments

`cdoc.nav.toml` contains the generated navigation section. Cdoc merges it into a copy of the main site configuration automatically. It does not modify the source `zensical.toml` or the original Markdown files. The fragment is not a native Zensical include directive.

For an independent configuration merge:

```bash
cdoc merge-nav \
    --config zensical.toml \
    --nav .build/igt-docs/cdoc.nav.toml \
    --output zensical.build.toml
```

This command merges navigation only; it does not copy or generate Markdown. The merged configuration must point to a `docs_dir` containing the generated pages. For a normal build, use the staged configuration instead. Keep relative paths valid for the location of the merged file.

## IGT GPU Tools example

A multi-source `cdoc.toml` equivalent to the corresponding MkDocs plugin options:

```toml
[cdoc]
project_name = "igt-gpu-tools"
version_file = "meson.build"
parser = "clang"
clang_args = ["-Ilib", "-Itests", "-Iinclude"]
autodoc = true
autodoc_output_dir = "api_reference"
autodoc_nav_title = "API Reference"
appendix_code_usages = false
custom_index_pages = ["docs/api-intro.md"]
convert_rst = true
convert_gtkdoc = true

[[cdoc.sources]]
root = "lib"
nav_title = "Core API"
output_dir = "api_reference/lib"
custom_index_pages = ["docs/lib-intro.md"]

[[cdoc.sources]]
root = "tests"
nav_title = "Tests API"
output_dir = "api_reference/tests"
extensions = [".c"]
custom_index_pages = ["docs/tests-intro.md"]

[cdoc.sources.igt]
group_by = ["category", "mega_feature", "sub_category", "functionality"]
```

The three introduction files must exist if configured. Ensure libclang and the project's required include paths are available. The final nested `igt` table belongs to the `tests` group. Global settings must precede the array-of-tables declarations.

## Troubleshooting

| Symptom | Resolution |
| --- | --- |
| `cdoc: command not found` | Activate the installation environment and verify that the installed checkout exposes the standalone CLI. |
| `No module named 'tomllib'` | Recreate the environment with Python 3.11 or later. |
| `No module named 'mdx_linkify'` | Install `mdx-linkify` if required by the site, or replace its configuration with `[project.markdown_extensions."pymdownx.magiclink"]` and check link behavior. |
| API reference returns 404 | Verify that generation succeeded and serve the staged `zensical.toml`. |
| `.build/` is empty | Check the generation exit status. Failed staging may be removed; without explicit `--output`, the stage is temporary. |
| Output directory already exists | Choose a fresh directory or remove only the previous generated stage. |
| `Symlink in source tree is not supported` | Older standalone builds reject symbolic links. Use a revision with internal file-symlink support, or prepare a regular-file documentation tree. Inspect links with `find docs -type l -printf '%p -> %l\n'`. Do not bypass repository-boundary checks. |

To diagnose generation failures in Bash:

```bash
cdoc generate --config zensical.toml --cdoc-config cdoc.toml \
    --output .build/igt-docs 2>&1 | tee cdoc-build.log
status=${PIPESTATUS[0]}
printf 'Cdoc exit code: %s\n' "$status"
```

After a successful run, verify the expected index files:

```bash
find .build/igt-docs/docs/api_reference -name index.md
```

After building with Zensical (with directory URLs enabled):

```bash
find .build/igt-docs/site/api_reference -name index.html
```

For conventional MkDocs integration, see the [MkDocs quick start](quickstart.md).
