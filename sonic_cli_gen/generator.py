#!/usr/bin/env python

import keyword
import os
import pkgutil
import re

import jinja2

from sonic_cli_gen.yang_parser import YangParser

templates_path_switch = '/usr/share/sonic/templates/sonic-cli-gen/'


def python_identifier(name):
    """Validate metadata used as a Python identifier, rather than a literal."""
    if not isinstance(name, str) or not name.isidentifier() or keyword.iskeyword(name):
        raise ValueError(f'Invalid Python identifier: {name!r}')
    return name


def _validate_plugin_names(cli_group, plugin_name):
    if cli_group not in ('show', 'config'):
        raise ValueError(f'Unsupported CLI group: {cli_group!r}')
    if not isinstance(plugin_name, str) or not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_.-]*', plugin_name):
        raise ValueError(f'Invalid CLI plugin name: {plugin_name!r}')


class CliGenerator:
    """ SONiC CLI generator. This class provides public API
    for sonic-cli-gen python library. It can generate config,
    show CLI plugins.

        Attributes:
            logger: logger
    """

    def __init__(self, logger):
        """ Initialize CliGenerator. """

        self.logger = logger


    def generate_cli_plugin(
        self,
        cli_group,
        plugin_name,
        config_db_path='configDB',
        templates_path='/usr/share/sonic/templates/sonic-cli-gen/'
    ):
        """ Generate click CLI plugin and put it to:
            /usr/local/lib/<python>/dist-packages/<CLI group>/plugins/auto/

            templates_path selects trusted templates, not a sandbox.
            Only show/config templates and a single plugin filename are allowed.
            Invalid source or missing templates leave existing plugins unchanged.
        """

        _validate_plugin_names(cli_group, plugin_name)
        plugin_path = get_cli_plugin_path(cli_group, plugin_name + '_yang.py')

        parser = YangParser(
            yang_model_name=plugin_name,
            config_db_path=config_db_path,
            allow_tbl_without_yang=True,
            debug=False
        )
        # yang_dict will be used as an input for templates located in
        # /usr/share/sonic/templates/sonic-cli-gen/
        yang_dict = parser.parse_yang_model()

        loader = jinja2.FileSystemLoader(templates_path)
        j2_env = jinja2.Environment(loader=loader)
        j2_env.filters['py_literal'] = repr
        j2_env.filters['py_identifier'] = python_identifier
        try:
            template = j2_env.get_template(cli_group + '.py.j2')
        except jinja2.exceptions.TemplateNotFound:
            self.logger.error(' Templates for auto-generation does NOT exist in folder {}'.format(templates_path))
            raise

        # Render and check the whole module before replacing an existing plugin.
        source = template.render(yang_dict)
        compile(source, plugin_path, 'exec')

        with open(plugin_path, 'w') as plugin_py:
            plugin_py.write(source)
            self.logger.info(' Auto-generation successful! Location: {}'.format(plugin_path))


    def remove_cli_plugin(self, cli_group, plugin_name):
        """ Remove CLI plugin from directory:
            /usr/local/lib/<python>/dist-packages/<CLI group>/plugins/auto/
        """

        _validate_plugin_names(cli_group, plugin_name)
        plugin_path = get_cli_plugin_path(cli_group, plugin_name + '_yang.py')

        if os.path.exists(plugin_path):
            os.remove(plugin_path)
            self.logger.info(' {} was removed.'.format(plugin_path))
        else:
            self.logger.warning(' Path {} doest NOT exist!'.format(plugin_path))


def get_cli_plugin_path(command, plugin_name):
    """Return a plugin path confined to the supported CLI's auto package."""
    _validate_plugin_names(command, plugin_name)
    pkg_loader = pkgutil.get_loader(f'{command}.plugins.auto')
    if pkg_loader is None:
        raise Exception(f'Failed to get plugins path for {command} CLI')
    plugins_pkg_path = os.path.dirname(pkg_loader.path)

    plugin_path = os.path.join(plugins_pkg_path, plugin_name)
    if os.path.dirname(os.path.realpath(plugin_path)) != os.path.realpath(plugins_pkg_path):
        raise ValueError(f'CLI plugin path escapes auto package: {plugin_name!r}')
    return plugin_path

