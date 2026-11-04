"""A stale service invocation must fail instead of pretending to inspect."""
from pathlib import Path
import subprocess
import sys
import unittest


class RetiredCLI(unittest.TestCase):
    def test_old_cli_fails_with_migration_guidance(self):
        result = subprocess.run([sys.executable, '-m',
            'labdiscoveryengine.scheduling.serial_recovery', '--inspect',
            '--config', '/nonexistent/recovery.json'],
            cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('moved to a deployment adapter', result.stderr)
        self.assertNotIn('Traceback', result.stderr)
