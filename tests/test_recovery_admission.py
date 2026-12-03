"""Public coordinator-to-admission contract, without deployment packages."""
import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from tests.test_lab_recovery import Adapter, Coordinator
from recovery_under_test import admission
from recovery_under_test.state import read


class AdmissionContract(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.boot = self.root / 'boot'; self.boot.write_text('boot-a\n')
        self.adapter = Adapter()
        self.coordinator = Coordinator(self.adapter, self.root)
        self.state = self.coordinator.step()
        # Portable tests replace only filesystem ownership validation. The real
        # journal and public coordinator/admission code remain in the path.
        self.reader = patch.object(admission, 'trusted_read', side_effect=read)
        self.reader.start(); self.addCleanup(self.reader.stop)
        self.clients = {name: Mock() for name in self.adapter.gen['stores']}
        for name, client in self.clients.items():
            client.info.return_value = {'run_id': self.adapter.gen['stores'][name]}
        self.urls = {name: 'redis://' + name for name in self.clients}
        clients_by_url = {url: self.clients[name] for name, url in self.urls.items()}
        self.factory = Mock(side_effect=lambda url, **kw: clients_by_url[url])

    def snapshot(self, resource='one'):
        return admission.snapshot(self.coordinator.path, self.urls, resource,
                                  self.factory, self.boot)

    def change(self, mutate):
        state = copy.deepcopy(self.state); mutate(state)
        self.coordinator.path.write_text(json.dumps(state))

    def test_independent_adapter_receipt_admits_and_closes_clients(self):
        self.assertEqual(self.snapshot(), self.state['resources']['one']['epoch'])
        self.assertEqual(self.snapshot(None), self.state)
        for client in self.clients.values(): self.assertEqual(client.close.call_count, 2)

    def test_boot_and_store_configuration_changes_fail_closed(self):
        self.boot.write_text('new-boot')
        with self.assertRaisesRegex(admission.Unavailable, 'host-restarted'): self.snapshot()
        self.factory.assert_not_called()
        self.boot.write_text('boot-a'); self.urls.pop('backend')
        with self.assertRaisesRegex(admission.Unavailable, 'store-configuration'): self.snapshot()
        self.factory.assert_not_called()

    def test_store_restart_and_unreachable_store_close_connection(self):
        client = self.clients['scheduler']
        client.info.return_value = {'run_id': 'new'}
        with self.assertRaisesRegex(admission.Unavailable, 'storage-restarted'): self.snapshot()
        client.close.assert_called_once()
        client.info.side_effect = OSError('offline')
        with self.assertRaisesRegex(admission.Unavailable, 'recovery-state-unavailable'): self.snapshot()
        self.assertEqual(client.close.call_count, 2)

    def test_phase_scheduler_and_resource_gates(self):
        cases = [(lambda s: s.update(phase='fencing'), 'laboratory-recovering'),
                 (lambda s: s.update(version=2), 'recovery-state-unavailable'),
                 (lambda s: s.update(scheduler_identity=None), 'scheduler-starting'),
                 (lambda s: s['resources']['one'].update(phase='recovering'), 'resource-recovering')]
        for mutate, message in cases:
            with self.subTest(message=message):
                self.change(mutate)
                with self.assertRaisesRegex(admission.Unavailable, message): self.snapshot()
        self.change(lambda s: None)
        with self.assertRaisesRegex(admission.Unavailable, 'resource-recovering'): self.snapshot('missing')

    def test_malformed_or_untrusted_receipt_never_admits(self):
        self.coordinator.path.write_text('{')
        with self.assertRaises(admission.Unavailable): self.snapshot()
        with patch.object(admission, 'trusted_read', side_effect=PermissionError):
            with self.assertRaises(admission.Unavailable): self.snapshot()

    def test_invalid_generation_revokes_receipt_before_operations(self):
        for value in ({}, {'boot':'b','stores':{}}, {'boot':'b','stores':{'other':'id'}},
                      {'boot':'b','stores':{'scheduler':None}},
                      {'boot':'b','stores':{'scheduler':'id'},'extra':float('nan')}):
            with self.subTest(value=value):
                self.adapter.trace.clear(); self.adapter.gen = value
                with self.assertRaises(ValueError): self.coordinator.step()
                self.assertEqual(self.adapter.trace, [])
                self.assertEqual(read(self.coordinator.path)['phase'], 'fencing')
                with self.assertRaises(admission.Unavailable): self.snapshot()
