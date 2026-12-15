"""Focused generator tests; no installed SONiC platform or YANG engine required."""

import ast
import copy
import importlib.util
import logging
from pathlib import Path
import shutil
import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

import pytest


ROOT = Path(__file__).resolve().parents[1]
TEMPLATES = ROOT / 'sonic-utilities-data/templates/sonic-cli-gen'
PAYLOAD = '"""\n__cli_gen_injected__()\n#\'\\\r\nUnicode: 雪\x00'


@pytest.fixture
def generator():
    # Isolate the platform-dependent parser import, not Jinja or the templates.
    parser_module = ModuleType('sonic_cli_gen.yang_parser')
    parser_module.YangParser = Mock()
    spec = importlib.util.spec_from_file_location('generator_under_test', ROOT / 'sonic_cli_gen/generator.py')
    module = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, {'sonic_cli_gen.yang_parser': parser_module}):
        spec.loader.exec_module(module)
    return module


@pytest.fixture
def output_dir(generator, monkeypatch):
    directory = ROOT / f'.cli-gen-tests-{uuid4().hex}'
    directory.mkdir()
    monkeypatch.setattr(generator, 'pkgutil', SimpleNamespace(
        get_loader=Mock(return_value=SimpleNamespace(path=str(directory / '__init__.py')))
    ))
    yield directory
    shutil.rmtree(directory)


@pytest.fixture
def metadata():
    def attr(name, leaf_list=False):
        return {'name': name, 'description': 'description', 'is-mandatory': not leaf_list,
                'is-leaf-list': leaf_list, 'group': ''}

    def obj(name):
        return {'name': name, 'description': 'description', 'keys': [{'name': 'entry_key'}],
                'attrs': [attr('value'), attr('members', True)]}

    return {'tables': [
        {'name': 'STATIC_TABLE', 'description': 'description', 'static-objects': [
            {'name': 'localhost', 'description': 'description', 'attrs': [attr('value')]}]},
        {'name': 'DYNAMIC_TABLE', 'description': 'description', 'dynamic-objects': [obj('ENTRY_LIST')]},
        {'name': 'MULTI_TABLE', 'description': 'description', 'dynamic-objects': [
            obj('FIRST_LIST'), obj('SECOND_LIST')]},
    ]}


def generate(generator, output_dir, metadata, group):
    """Render the installed templates through the public generator boundary."""
    generator.YangParser.return_value.parse_yang_model.return_value = metadata
    generator.CliGenerator(logging.getLogger(__name__)).generate_cli_plugin(
        group, 'sonic-test-model', templates_path=str(TEMPLATES)
    )
    source = (output_dir / 'sonic-test-model_yang.py').read_text()
    return source, ast.parse(source)


def normalized_ast(tree):
    """Ignore literal values to detect any added executable syntax."""
    tree = copy.deepcopy(tree)
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            node.value = ''
    return ast.dump(tree, include_attributes=False)


@pytest.mark.parametrize('group', ['config', 'show'])
@pytest.mark.parametrize('text', [
    PAYLOAD,
    '"); __cli_gen_injected__(); #',
    "operator's \"quoted\" description\nsecond line\\path {value}",
])
def test_metadata_remains_literal(generator, output_dir, metadata, group, text):
    for table in metadata['tables']:
        for obj in table.get('static-objects', table.get('dynamic-objects', [])):
            for attr in obj['attrs']:
                attr['group'] = 'safe_group'
    _, baseline = generate(generator, output_dir, metadata, group)
    metadata['source_template'] = text
    metadata['source_yang_module'] = text
    for table in metadata['tables']:
        table['description'] = text
        for obj in table.get('static-objects', table.get('dynamic-objects', [])):
            obj['description'] = text
            for attr in obj['attrs']:
                attr['description'] = text
                attr['group'] = text
    _, tree = generate(generator, output_dir, metadata, group)
    assert normalized_ast(tree) == normalized_ast(baseline)
    module_doc = ast.get_docstring(tree, clean=False)
    assert f'Source template: {text}\n' in module_doc
    assert f'Source YANG module: {text}\n' in module_doc
    functions = {node.name: node for node in tree.body if isinstance(node, ast.FunctionDef)}
    assert ast.get_docstring(functions['STATIC_TABLE'], clean=False) == f' {text} '
    assert ast.get_docstring(functions['STATIC_TABLE_localhost'], clean=False) == f' {text} '
    if group == 'config':
        assert ast.get_docstring(functions['STATIC_TABLE_localhost_value'], clean=False) == f' {text} '
        help_values = [ast.literal_eval(node.value) for node in ast.walk(tree)
                       if isinstance(node, ast.keyword) and node.arg == 'help']
        assert set(help_values) == {text, text + '[mandatory]'}
    else:
        # Safely evaluate only literal AST nodes, never execute a payload-bearing module.
        headers = [ast.literal_eval(node.value) for node in ast.walk(tree)
                   if isinstance(node, ast.Assign) and isinstance(node.value, ast.List)
                   and any(isinstance(target, ast.Name) and target.id == 'header' for target in node.targets)]
        assert any(text.upper().replace('_', ' ').replace('-', ' ') in header for header in headers)


@pytest.mark.parametrize('group', ['config', 'show'])
@pytest.mark.parametrize('field', ['table', 'object', 'attribute', 'key'])
def test_identifier_injection_rejected_before_write(generator, output_dir, metadata, group, field):
    table = metadata['tables'][0 if field != 'key' else 1]
    obj = table.get('static-objects', table.get('dynamic-objects'))[0]
    target = {'table': table, 'object': obj, 'attribute': obj['attrs'][0],
              'key': obj.get('keys', [{}])[0]}[field]
    target['name'] = 'name):\n    __cli_gen_injected__()\n#'
    if group == 'show' and field in ('attribute', 'key'):
        # Show-only field names never become identifiers.
        _, tree = generate(generator, output_dir, metadata, group)
        expected = target['name'] if field == 'attribute' else target['name'].upper().replace('_', ' ').replace('-', ' ')
        assert any(isinstance(node, ast.Constant) and node.value == expected
                   for node in ast.walk(tree))
    else:
        existing = output_dir / 'sonic-test-model_yang.py'
        existing.write_text('# original\n')
        with pytest.raises(ValueError, match='Invalid Python identifier'):
            generate(generator, output_dir, metadata, group)
        assert existing.read_text() == '# original\n'


@pytest.mark.parametrize('group,name', [
    ('../show', 'model'), ('config/../show', 'model'), ('show.plugins', 'model'),
    ('clear', 'model'), ('show', '../escape'), ('config', '/escape'),
    ('show', r'..\escape'), ('config', '..'),
])
def test_path_traversal_rejected(generator, group, name):
    cli = generator.CliGenerator(Mock())
    with pytest.raises(ValueError):
        cli.generate_cli_plugin(group, name, templates_path=str(TEMPLATES))
    with pytest.raises(ValueError):
        cli.remove_cli_plugin(group, name)
    with pytest.raises(ValueError):
        generator.get_cli_plugin_path(group, name)
    generator.YangParser.assert_not_called()


def test_output_symlink_escape_rejected(generator, output_dir):
    target = output_dir / 'sonic-test-model_yang.py'
    target.symlink_to(output_dir.parent / 'outside_yang.py')
    cli = generator.CliGenerator(Mock())
    with pytest.raises(ValueError, match='escapes auto package'):
        cli.generate_cli_plugin('show', 'sonic-test-model', templates_path=str(TEMPLATES))
    with pytest.raises(ValueError, match='escapes auto package'):
        cli.remove_cli_plugin('show', 'sonic-test-model')
    generator.YangParser.assert_not_called()


def test_missing_template_is_explicit(generator, output_dir, metadata):
    generator.YangParser.return_value.parse_yang_model.return_value = metadata
    logger = Mock()
    with pytest.raises(generator.jinja2.TemplateNotFound):
        generator.CliGenerator(logger).generate_cli_plugin(
            'config', 'sonic-test-model', templates_path=str(output_dir)
        )
    logger.error.assert_called_once()
    assert not (output_dir / 'sonic-test-model_yang.py').exists()


@pytest.mark.parametrize('name', ['class', '1invalid'])
def test_invalid_parameter_identifier(generator, output_dir, metadata, name):
    metadata['tables'][1]['dynamic-objects'][0]['keys'][0]['name'] = name
    with pytest.raises(ValueError, match='Invalid Python identifier'):
        generate(generator, output_dir, metadata, 'config')
    assert not (output_dir / 'sonic-test-model_yang.py').exists()


def test_compile_failure_preserves_plugin(generator, output_dir, metadata):
    # Distinct metadata names can normalize to duplicate function parameters.
    metadata['tables'][1]['dynamic-objects'][0]['attrs'][0]['name'] = 'entry-key'
    existing = output_dir / 'sonic-test-model_yang.py'
    existing.write_text('# original\n')
    with pytest.raises(SyntaxError, match='duplicate argument'):
        generate(generator, output_dir, metadata, 'config')
    assert existing.read_text() == '# original\n'


@pytest.mark.parametrize('group', ['config', 'show'])
def test_generated_cli_compatibility(generator, output_dir, metadata, group):
    import click
    from click.testing import CliRunner

    metadata['tables'][1]['dynamic-objects'][0]['attrs'][0]['name'] = 'peer-value'
    metadata['tables'][1]['dynamic-objects'][0]['keys'][0]['name'] = 'entry-key'
    source, _ = generate(generator, output_dir, metadata, group)
    cli_module = ModuleType('utilities_common.cli')
    cli_module.AliasedGroup = click.Group
    cli_module.pass_db = click.pass_obj
    common = ModuleType('utilities_common')
    common.cli = cli_module
    general = ModuleType('utilities_common.general')
    general.load_module_from_source = Mock()
    common.general = general
    config = ModuleType('config')
    config.config_mgmt = ModuleType('config.config_mgmt')
    namespace = {}
    with patch.dict(sys.modules, {
        'utilities_common': common, 'utilities_common.cli': cli_module,
        'utilities_common.general': general, 'config': config,
        'config.config_mgmt': config.config_mgmt,
    }):
        exec(compile(source, '<generated-cli>', 'exec'), namespace)
    root = click.Group()
    namespace['register'](root)
    assert set(root.commands) == {'static-table', 'dynamic-table', 'multi-table'}
    runner = CliRunner()
    db = SimpleNamespace(cfgdb=Mock())
    if group == 'config':
        update = Mock()
        namespace['update_entry_validated'] = update
        result = runner.invoke(root, ['static-table', 'localhost', 'value', 'new'], obj=db)
        assert result.exit_code == 0, result.output
        update.assert_called_once_with(db.cfgdb, 'STATIC_TABLE', 'localhost', {'value': 'new'},
                                       create_if_not_exists=True)
        add = Mock()
        namespace['add_entry_validated'] = add
        result = runner.invoke(root, ['dynamic-table', 'add', 'key', '--peer-value', 'v', '--members', 'a,b'], obj=db)
        assert result.exit_code == 0, result.output
        add.assert_called_once_with(db.cfgdb, 'DYNAMIC_TABLE', 'key', {'peer-value': 'v', 'members': ['a', 'b']})
        update.reset_mock()
        result = runner.invoke(root, ['dynamic-table', 'update', 'key', '--peer-value', 'changed'], obj=db)
        assert result.exit_code == 0, result.output
        update.assert_called_once_with(db.cfgdb, 'DYNAMIC_TABLE', 'key', {'peer-value': 'changed'})
        delete = Mock()
        namespace['del_entry_validated'] = delete
        result = runner.invoke(root, ['dynamic-table', 'delete', 'key'], obj=db)
        assert result.exit_code == 0, result.output
        delete.assert_called_once_with(db.cfgdb, 'DYNAMIC_TABLE', 'key')
        add_list = Mock()
        namespace['add_list_entry_validated'] = add_list
        result = runner.invoke(root, ['dynamic-table', 'members', 'add', 'key', 'a', 'b'], obj=db)
        assert result.exit_code == 0, result.output
        add_list.assert_called_once_with(db.cfgdb, 'DYNAMIC_TABLE', 'key', 'members', ('a', 'b'))
        assert set(root.commands['multi-table'].commands) == {'first-list', 'second-list'}
    else:
        db.cfgdb.get_table.return_value = {'localhost': {'value': 'stored'}}
        result = runner.invoke(root, ['static-table', 'localhost'], obj=db)
        assert result.exit_code == 0, result.output
        assert 'VALUE' in result.output and 'stored' in result.output
        db.cfgdb.get_table.assert_called_with('STATIC_TABLE')
        db.cfgdb.get_table.return_value = {'key': {'peer-value': 'v', 'members': ['a', 'b']}}
        result = runner.invoke(root, ['dynamic-table'], obj=db)
        assert result.exit_code == 0, result.output
        assert 'ENTRY KEY' in result.output and 'MEMBERS' in result.output
        assert all(value in result.output for value in ['key', 'v', 'a', 'b'])
