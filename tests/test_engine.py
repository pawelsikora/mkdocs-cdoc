from pathlib import Path
import sys

import pytest
from cdoc import CdocConfig, CdocEngine
from cdoc.core.parser import parse_file_regex
from cdoc.core.renderer import render_docs

HEADER = '''/**
 * Add two integers.
 *
 * :param a: First integer.
 * :param b: Second integer.
 * :return: Sum of a and b.
 */
int add(int a, int b);

/**
 * Double an integer using :c:func:`add`.
 */
int twice(int a);
'''


@pytest.fixture
def project(tmp_path):
    src = tmp_path / 'csrc'
    src.mkdir()
    (src / 'math.h').write_text(HEADER)
    return tmp_path


def engine(project, **overrides):
    return CdocEngine({'source_root': 'csrc', 'parser': 'regex',
                       'autodoc_output_dir': 'api', **overrides}).prepare(project)


def test_standalone_import():
    assert 'mkdocs' not in sys.modules
    assert 'zensical' not in sys.modules


def test_config_defaults_and_validation():
    one, two = CdocConfig(), CdocConfig()
    one.autodoc_extensions.append('.cpp')
    assert two.autodoc_extensions == ['.c', '.h']
    assert len(dict(two)) == 29
    with pytest.raises(ValueError, match='Unknown'):
        CdocConfig.from_mapping({'bad': True})
    with pytest.raises(ValueError, match='must be bool'):
        CdocConfig.from_mapping({'autodoc': 1})


def test_generation_and_navigation(project):
    e = engine(project)
    nav = [{'Home': 'index.md'}]
    result = e.generate(nav)
    pages = {p.path: p for p in result.pages}
    assert set(pages) == {'api/index.md', 'api/math.h.md'}
    assert 'func-add' in pages['api/math.h.md'].content
    assert 'func-twice' in pages['api/math.h.md'].content
    assert 'func-add' in pages['api/index.md'].content
    assert pages['api/index.md'].include_in_navigation
    assert not pages['api/math.h.md'].include_in_navigation
    assert nav == [{'Home': 'index.md'}]
    assert result.navigation[-1] == {'API Reference': [{'Overview': 'api/index.md'}]}
    assert e.generate(nav) == result


def test_crossrefs_at_root_nested_and_flat(project):
    e = engine(project)
    assert '(api/math.h/?h=add#func-add)' in e.transform_markdown('`add()`', 'index.md')
    assert '(../../api/math.h/?h=add#func-add)' in e.transform_markdown('`add()`', 'guide/page.md')
    assert '(#func-add)' in e.transform_markdown('`add()`', 'api/math.h.md')
    e.prepare(project, use_directory_urls=False)
    assert '(api/math.h.md?h=add#func-add)' in e.transform_markdown('`add()`', 'index.md')


def test_directives_without_autodoc(project):
    e = engine(project, autodoc=False)
    text = '::: c:autofunction\n    :file: math.h\n    :name: add\n'
    output = e.transform_markdown(text, 'index.md')
    assert '::: c:' not in output
    assert 'int add(int a, int b)' in output
    assert e.page_paths == ()


def test_rebuild_resets_state(project):
    e = engine(project)
    (project / 'csrc' / 'math.h').unlink()
    e.prepare(project)
    assert e.page_paths == ()
    assert e.transform_markdown('`add()`', 'index.md') == '`add()`'


def test_igt_groups(project):
    src = project / 'igt'
    src.mkdir()
    (src / 'demo.c').write_text('''/**
 * TEST: Example test
 * Category: Core
 * SUBTEST: smoke
 * Description: Smoke test
 */
void demo(void) { igt_subtest("smoke") { } }
''')
    e = engine(project, sources=[{'root': 'csrc', 'output_dir': 'api/core'},
                                 {'root': 'igt', 'output_dir': 'api/tests',
                                  'igt': {'group_by': ['Category'], 'extract_steps': True}}])
    result = e.generate()
    pages = {p.path: p.content for p in result.pages}
    assert 'api/index.md' in pages
    assert 'api/tests/by-category.md' in pages
    assert 'smoke' in pages['api/tests/demo.c.md']
    assert 'api/core/math.h.md' in pages


def test_source_output_collision_and_traversal(project):
    with pytest.raises(ValueError, match='Unsafe'):
        engine(project, autodoc_output_dir='../escape')
    with pytest.raises(ValueError, match='Duplicate'):
        engine(project, sources=[{'root': 'csrc', 'output_dir': 'api/a'},
                                 {'root': 'csrc', 'output_dir': 'api/a'}])


def test_legacy_parser_import():
    from mkdocs_cdoc.parser import parse_file_regex as legacy
    assert legacy is parse_file_regex
