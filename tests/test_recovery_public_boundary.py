"""Keep the public lifecycle library usable without deployment integrations."""
import ast
from pathlib import Path
import unittest
from tests.test_lab_recovery import Adapter, Coordinator

ROOT = Path(__file__).resolve().parents[1]
PUBLIC = ROOT / 'labdiscoveryengine/recovery'


class PublicBoundary(unittest.TestCase):
    def test_only_component_neutral_modules_are_packaged(self):
        self.assertEqual({p.stem for p in PUBLIC.glob('*.py')}, {
            '__init__', 'contract', 'coordinator', 'state', 'admission',
            'scheduler', 'ownership', 'redis_connection'})

    def test_public_modules_cannot_import_private_or_application_packages(self):
        allowed = {'__future__', 'argparse', 'contextlib', 'fcntl', 'hashlib',
                   'json', 'os', 'pathlib', 're', 'tempfile', 'time', 'typing',
                   'uuid', 'weakref', 'urllib', 'redis', 'stat'}
        for path in PUBLIC.glob('*.py'):
            with self.subTest(path=path.name):
                tree = ast.parse(path.read_text())
                for node in ast.walk(tree):
                    if isinstance(node, ast.Import):
                        for name in node.names:
                            self.assertIn(name.name.split('.')[0], allowed)
                    elif isinstance(node, ast.ImportFrom) and not node.level:
                        self.assertIn(node.module.split('.')[0], allowed)
                for private_detail in ('labsland_recovery', 'll_interface_server',
                        'progdevicels', 'gpio_readback', 'pico_num', 'PDLS',
                        'standard-sysfs-gpio', 'interface_server_checks'):
                    self.assertNotIn(private_detail, path.read_text())

    def test_public_distribution_has_no_private_dependency(self):
        from unittest.mock import patch
        import runpy
        captured = {}
        with patch('setuptools.setup', side_effect=lambda **kw: captured.update(kw)):
            runpy.run_path(str(ROOT/'recovery-runtime/setup.py'))
        self.assertEqual(captured['name'], 'lde-recovery')
        self.assertEqual(captured['packages'], ['lde_recovery'])
        self.assertEqual(captured['install_requires'], ['redis>=3.4,<6'])

    def test_adapter_has_no_required_controller_or_programmer(self):
        import tempfile
        with tempfile.TemporaryDirectory() as directory:
            adapter = Adapter()
            self.assertFalse(hasattr(adapter, 'controller'))
            self.assertFalse(hasattr(adapter, 'topology'))
            state = Coordinator(adapter, directory).step()
            self.assertTrue(all(item['phase'] == 'ready' for item in state['resources'].values()))

    def test_scheduler_journals_do_not_embed_private_device_protocols(self):
        path = ROOT/'labdiscoveryengine/scheduling/serial_recovery.py'
        source = path.read_text()
        for detail in ('pico_protocol', 'deleted_cdc', 'backend_prefixes',
                       'active-user', 'controller_url', 'weblab:index', 'urllib'):
            self.assertNotIn(detail, source)
        functions = {node.name for node in ast.parse(source).body if isinstance(node, ast.FunctionDef)}
        self.assertEqual(functions, {'canonical', 'save', 'read_pending_journals', 'read_probe_journals'})

    def test_published_recovery_docs_are_generic_and_in_navigation(self):
        index = (ROOT/'docs/source/index.rst').read_text()
        for name in ('lab_recovery', 'serial_recovery'):
            self.assertIn('   '+name, index)
            source = (ROOT/('docs/source/'+name+'.rst')).read_text()
            for detail in ('labsland-recovery', 'll-installer', 'Pico', 'CDC', 'by-id'):
                self.assertNotIn(detail, source)
        self.assertIn('lde-recovery', (ROOT/'docs/source/lab_recovery.rst').read_text())
