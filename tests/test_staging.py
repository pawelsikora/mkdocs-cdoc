from pathlib import Path
import shutil
import subprocess
import sys
import yaml
import pytest

from cdoc.adapters.cli.staging import stage_project

EXAMPLE = Path(__file__).resolve().parents[1] / 'examples' / 'basic'


@pytest.fixture
def project(tmp_path):
    project = tmp_path / 'source'
    shutil.copytree(EXAMPLE, project)
    return project


def test_stage_yaml_and_preserve_sources(project, tmp_path):
    original = (project / 'docs/index.md').read_bytes()
    config = stage_project(project / 'mkdocs.yml', output=tmp_path / 'stage')
    assert (project / 'docs/index.md').read_bytes() == original
    assert not (project / 'docs/api').exists()
    assert '::: c:' not in (config.parent / 'docs/index.md').read_text()
    assert (config.parent / 'docs/api/math.h.md').exists()
    data = yaml.safe_load(config.read_text())
    assert data['plugins'] == ['search']
    assert data['site_dir'] == 'site'
    assert data['nav'][0] == {'Home': 'index.md'}


def test_stage_toml_and_frontmatter(project, tmp_path):
    doc = project / 'docs/index.md'
    metadata = '---\ntitle: "`add()`"\n---\n'
    doc.write_text(metadata + doc.read_text())
    config = stage_project(project / 'zensical.toml', cdoc_file=project / 'cdoc.toml', output=tmp_path / 'stage')
    text = (config.parent / 'docs/index.md').read_text()
    assert text.startswith(metadata)
    assert 'api/math.h/?h=add#func-add' in text[len(metadata):]


def test_stage_refuses_existing_or_nested_output(project, tmp_path):
    stage = tmp_path / 'stage'
    stage.mkdir()
    marker = stage / 'keep'
    marker.write_text('safe')
    with pytest.raises(FileExistsError):
        stage_project(project / 'mkdocs.yml', output=stage)
    assert marker.read_text() == 'safe'
    with pytest.raises(ValueError, match='inside docs_dir'):
        stage_project(project / 'mkdocs.yml', output=project / 'docs/stage')


def test_stage_refuses_document_collision(project, tmp_path):
    conflict = project / 'docs/api/math.h.md'
    conflict.parent.mkdir()
    conflict.write_text('author-written')
    with pytest.raises(ValueError, match='conflicts'):
        stage_project(project / 'mkdocs.yml', output=tmp_path / 'stage')
    assert conflict.read_text() == 'author-written'
    assert not (tmp_path / 'stage').exists()


def test_stage_copies_assets_and_overrides(project, tmp_path):
    (project / 'docs/style.css').write_text('body {}')
    (project / 'overrides').mkdir()
    (project / 'overrides/main.html').write_text('template')
    config = project / 'mkdocs.yml'
    config.write_text(config.read_text() + '\ntheme:\n  name: material\n  custom_dir: overrides\n')
    generated = stage_project(config, output=tmp_path / 'stage')
    assert (generated.parent / 'docs/style.css').read_text() == 'body {}'
    assert (generated.parent / 'overrides/main.html').read_text() == 'template'


def test_stage_auto_nav_keeps_author_pages(project, tmp_path):
    config = project / 'mkdocs.yml'
    data = yaml.safe_load(config.read_text())
    del data['nav']
    config.write_text(yaml.safe_dump(data))
    generated = stage_project(config, output=tmp_path / 'stage')
    nav = yaml.safe_load(generated.read_text())['nav']
    assert 'index.md' in nav
    assert nav[-1]['API Reference'] == [{'Overview': 'api/index.md'}]


@pytest.mark.parametrize('backend', ['mkdocs', 'zensical'])
def test_real_backend_when_installed(backend, project, tmp_path):
    if shutil.which(backend) is None:
        pytest.skip(f'{backend} is not installed')
    if backend == 'mkdocs':
        # Exercise the actual installed plugin entry point in a native build.
        subprocess.run([backend, 'build', '-f', 'mkdocs.yml'], cwd=project, check=True)
        site = project / 'site'
    else:
        config = stage_project(project / 'zensical.toml', cdoc_file=project / 'cdoc.toml', output=tmp_path / 'stage')
        subprocess.run([backend, 'build', '-f', config.name], cwd=config.parent, check=True)
        site = config.parent / 'site'
    assert (site / 'index.html').is_file()
    assert (site / 'api/math.h/index.html').is_file()
    assert 'func-add' in (site / 'api/math.h/index.html').read_text()


def test_native_toml_fragment_and_config(project, tmp_path):
    import tomllib
    config = project / 'zensical.toml'
    config.write_text(config.read_text() + '\nuse_directory_urls = true\n\n[project.theme]\nfeatures = ["navigation.tabs"]\n')
    original = config.read_bytes()
    generated = stage_project(config, cdoc_file=project / 'cdoc.toml', output=tmp_path / 'stage')
    assert generated.name == 'zensical.toml'
    fragment = tomllib.loads((generated.parent / 'cdoc.nav.toml').read_text())['nav']
    assert fragment == [{'API Reference': [{'Overview': 'api/index.md'}]}]
    result = tomllib.loads(generated.read_text())['project']
    assert result['nav'] == [{'Home': 'index.md'}, *fragment]
    assert result['theme']['features'] == ['navigation.tabs']
    assert result['use_directory_urls'] is True
    assert config.read_bytes() == original


def test_merge_fragment_file(project, tmp_path):
    import tomllib
    from cdoc.adapters.cli.toml_navigation import merge_fragment_file, write_fragment
    fragment = tmp_path / 'nav.toml'
    write_fragment(fragment, [{'API Reference': [{'Overview': 'api/index.md'}, {'Tests': ['api/tests.md']}]}])
    config = project / 'zensical.toml'
    output = project / 'zensical.build.toml'
    original = config.read_bytes()
    merge_fragment_file(config, fragment, output)
    assert tomllib.loads(output.read_text())['project']['nav'] == [
        {'Home': 'index.md'}, {'API Reference': [{'Overview': 'api/index.md'}, {'Tests': ['api/tests.md']}]}]
    assert config.read_bytes() == original
    with pytest.raises(FileExistsError):
        merge_fragment_file(config, fragment, output)
    with pytest.raises(ValueError):
        merge_fragment_file(config, fragment, config)
