import datetime
import math
import os
import re
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from flask import Flask

from labdiscoveryengine.data import RobotcheckerHealthcheck
from labdiscoveryengine.configuration.exc import InvalidConfigurationValueError
from labdiscoveryengine.configuration.storage import ConfigurationFileNames, get_latest_configuration


class ConfigurationStorageTestCase(unittest.TestCase):
    def test_initial_load_reads_reproducible_epoch_timestamp_files(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            directory = Path(tmpdir)
            self._write_environment_credential_configuration(directory)
            (directory / 'credentials.yml').write_text(
                'administrators: {}\nexternal:\n  tester:\n    password: hash\n    laboratories: [lab-1]\n')
            for path in directory.glob('*.yml'):
                os.utime(path, (0, 0))
            app = Flask(__name__)
            app.config['LABDISCOVERYENGINE_DIRECTORY'] = str(directory)
            with mock.patch.dict(os.environ, {'TEST_RESOURCE_LOGIN':'user', 'TEST_RESOURCE_PASSWORD':'pass'}):
                with app.app_context():
                    config = get_latest_configuration()
                    self.assertEqual(app.config['DEFAULT_MAX_TIME'], 180)
                    self.assertIn('resource-1', config.resources)
                    self.assertIn('lab-1', config.laboratories)
                    self.assertIn('tester', config.external_users)
                    self.assertIs(get_latest_configuration(config), config)

    def _write_environment_credential_configuration(self, deployment_dir):
        (deployment_dir / "configuration.yml").write_text(
            "DEFAULT_MAX_TIME: 180\n",
            encoding="utf-8",
        )
        (deployment_dir / "resources.yml").write_text(
            "\n".join(
                [
                    "resource-1:",
                    "  url: http://example.invalid/lab",
                    "  login_env: TEST_RESOURCE_LOGIN",
                    "  password_env: TEST_RESOURCE_PASSWORD",
                    "",
                ]
            ),
            encoding="utf-8",
        )
        (deployment_dir / "laboratories.yml").write_text(
            "lab-1:\n  resources: [resource-1]\n",
            encoding="utf-8",
        )
        (deployment_dir / "credentials.yml").write_text(
            "administrators: {}\nexternal: {}\n",
            encoding="utf-8",
        )

    def test_get_latest_configuration_resolves_resource_credentials_from_environment(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            deployment_dir = Path(tmpdir)
            self._write_environment_credential_configuration(deployment_dir)
            app = Flask(__name__)
            app.config["LABDISCOVERYENGINE_DIRECTORY"] = str(deployment_dir)

            with mock.patch.dict(
                os.environ,
                {
                    "TEST_RESOURCE_LOGIN": "environment-user",
                    "TEST_RESOURCE_PASSWORD": "environment-pass",
                },
            ):
                with app.app_context():
                    config = get_latest_configuration()

            self.assertEqual("environment-user", config.resources["resource-1"].login)
            self.assertEqual("environment-pass", config.resources["resource-1"].password)

    def test_get_latest_configuration_rejects_missing_resource_credential_environment(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            deployment_dir = Path(tmpdir)
            self._write_environment_credential_configuration(deployment_dir)
            app = Flask(__name__)
            app.config["LABDISCOVERYENGINE_DIRECTORY"] = str(deployment_dir)

            with mock.patch.dict(os.environ, {}, clear=True):
                with app.app_context():
                    with self.assertRaisesRegex(
                        Exception,
                        "TEST_RESOURCE_LOGIN",
                    ):
                        get_latest_configuration()

    def test_get_latest_configuration_uses_defaults_from_configuration_file(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            deployment_dir = Path(tmpdir)
            (deployment_dir / "configuration.yml").write_text(
                "\n".join(
                    [
                        "DEFAULT_MAX_TIME: 180",
                        "DEFAULT_RESOURCE_LOGIN: default-user",
                        "DEFAULT_RESOURCE_PASSWORD: default-pass",
                        "",
                    ]
                ),
                encoding="utf-8",
            )
            (deployment_dir / "resources.yml").write_text(
                "\n".join(
                    [
                        "resource-1:",
                        "  url: http://example.invalid/lab",
                        "  features: ['boolean']",
                        "  healthchecks:",
                        "    checker:",
                        "      type: robotchecker",
                        "      url: https://checker.example/status/robot-1/",
                        "      timeout: 25",
                        "",
                    ]
                ),
                encoding="utf-8",
            )
            (deployment_dir / "laboratories.yml").write_text(
                "\n".join(
                    [
                        "boolean-lab:",
                        "  display_name: Boolean lab",
                        "  bypass_resource_health: true",
                        "  resources:",
                        "    - resource-1",
                        "",
                    ]
                ),
                encoding="utf-8",
            )
            (deployment_dir / "credentials.yml").write_text(
                "\n".join(
                    [
                        "administrators:",
                        "  admin:",
                        "    password: hash",
                        "external:",
                        "  tester:",
                        "    password: hash",
                        "    laboratories: all",
                        "",
                    ]
                ),
                encoding="utf-8",
            )

            app = Flask(__name__)
            app.config["LABDISCOVERYENGINE_DIRECTORY"] = str(deployment_dir)

            with app.app_context():
                config = get_latest_configuration()

            self.assertEqual("default-user", config.resources["resource-1"].login)
            self.assertEqual("default-pass", config.resources["resource-1"].password)
            self.assertEqual(180, config.laboratories["boolean-lab"].max_time)
            self.assertTrue(config.laboratories["boolean-lab"].bypass_resource_health)
            self.assertIsInstance(config.resources["resource-1"].healthchecks[0], RobotcheckerHealthcheck)
            self.assertEqual(25, config.resources["resource-1"].healthchecks[0].timeout)

    def _laboratories(self, configuration, laboratories):
        with tempfile.TemporaryDirectory() as tmpdir:
            directory = Path(tmpdir)
            (directory / "configuration.yml").write_text(configuration, encoding="utf-8")
            (directory / "resources.yml").write_text("resource-1:\n  url: http://example.invalid/lab\n  login: lde\n  password: x\n", encoding="utf-8")
            (directory / "laboratories.yml").write_text(laboratories, encoding="utf-8")
            (directory / "credentials.yml").write_text("administrators: {}\nexternal: {}\n", encoding="utf-8")
            app = Flask(__name__)
            app.config["LABDISCOVERYENGINE_DIRECTORY"] = str(directory)
            with app.app_context():
                return {name: lab.reopen_after for name, lab in get_latest_configuration().laboratories.items()}

    def test_reopen_after_takes_seconds_or_never_with_a_global_default(self):
        labs = "".join(f"{name}:\n  resources: [resource-1]\n{extra}" for name, extra in (
            ("default", ""), ("empty", "  reopen_after:\n"), ("zero", "  reopen_after: 0\n"),
            ("seconds", "  reopen_after: 900\n"), ("never", "  reopen_after: never\n")))
        self.assertEqual(self._laboratories("SECRET_KEY: x\n", labs),
                         dict(default=600, empty=600, zero=0, seconds=900, never=math.inf))
        self.assertEqual(self._laboratories("DEFAULT_REOPEN_AFTER: never\n", labs),
                         dict(default=math.inf, empty=math.inf, zero=0, seconds=900, never=math.inf))
        for wrong in ("-1", "soon", "true"):
            with self.assertRaisesRegex(InvalidConfigurationValueError, "reopen_after"):
                self._laboratories("", f"lab:\n  resources: [resource-1]\n  reopen_after: {wrong}\n")

    def test_a_wait_shorter_than_a_session_only_warns(self):
        resources = "".join(f"{name}:\n  url: http://example.invalid/{name}\n  login: lde\n  password: x\n"
                            for name in ("short", "covered", "never", "shared"))
        # A shared resource waits the longest reopen_after of its laboratories.
        labs = "".join(f"{name}:\n  max_time: {max_time}\n  resources: [{resource}]\n{extra}"
                       for name, max_time, resource, extra in (
                           ("long-session", 2400, "short", ""), ("brief", 60, "covered", ""),
                           ("waits-it-out", 2400, "covered", "  reopen_after: 2700\n"),
                           ("manual", 2400, "never", "  reopen_after: never\n"),
                           ("unreadable", "15min", "never", ""),
                           # A numeric name and a NaN duration still neither stop the load nor hide a warning.
                           (2026, ".nan", "shared", ""), ("normal", 2400, "shared", "")))
        with tempfile.TemporaryDirectory() as tmpdir:
            directory = Path(tmpdir)
            (directory / "configuration.yml").write_text("SECRET_KEY: x\n", encoding="utf-8")
            (directory / "resources.yml").write_text(resources, encoding="utf-8")
            (directory / "laboratories.yml").write_text(labs, encoding="utf-8")
            (directory / "credentials.yml").write_text("administrators: {}\nexternal: {}\n", encoding="utf-8")
            app = Flask(__name__)
            app.config["LABDISCOVERYENGINE_DIRECTORY"] = str(directory)
            with app.app_context(), self.assertLogs('labdiscoveryengine.configuration.storage', 'WARNING') as logs:
                configuration = get_latest_configuration()
        self.assertEqual(len(configuration.laboratories), 7)  # it still loads
        self.assertEqual(logs.output, [
            "WARNING:labdiscoveryengine.configuration.storage:unreadable: max_time '15min' is not a number of "
            "seconds; it is left out of the reopen_after check",
            "WARNING:labdiscoveryengine.configuration.storage:2026: max_time nan is not a number of "
            "seconds; it is left out of the reopen_after check",
            'WARNING:labdiscoveryengine.configuration.storage:short may reopen with an earlier session still open: '
            'it waits 600 s (reopen_after of long-session), but sessions of long-session last up to 2400 s',
            'WARNING:labdiscoveryengine.configuration.storage:shared may reopen with an earlier session still open: '
            'it waits 600 s (reopen_after of 2026, normal), but sessions of normal last up to 2400 s'])

    def test_retired_recovery_settings_refuse_to_load(self):
        check = "  healthchecks:\n    pdls:\n      type: json-success\n      url: http://example.invalid/healthcheck\n"
        for extra, message in (
                ("  recover_rejected_starts: true\n", "resource-1: 'recover_rejected_starts' was retired"),
                ("  expired_session_recovery:\n    grace_seconds: 600\n",
                 "resource-1: 'expired_session_recovery' was retired"),
                (check + "      idle_only: true\n      recovery_only: true\n",
                 "resource-1: healthcheck pdls sets 'recovery_only', the retired native-idle proof"),
                (check + "      recovery_only: false\n",
                 "resource-1: healthcheck pdls sets 'recovery_only'")):
            with self.subTest(extra=extra), tempfile.TemporaryDirectory() as tmpdir:
                directory = Path(tmpdir)
                (directory / "configuration.yml").write_text("SECRET_KEY: x\n", encoding="utf-8")
                (directory / "resources.yml").write_text(
                    "resource-1:\n  url: http://example.invalid/lab\n  login: lde\n  password: x\n" + extra,
                    encoding="utf-8")
                (directory / "laboratories.yml").write_text("lab:\n  resources: [resource-1]\n", encoding="utf-8")
                (directory / "credentials.yml").write_text("administrators: {}\nexternal: {}\n", encoding="utf-8")
                app = Flask(__name__)
                app.config["LABDISCOVERYENGINE_DIRECTORY"] = str(directory)
                with app.app_context(), self.assertRaisesRegex(InvalidConfigurationValueError, re.escape(message)):
                    get_latest_configuration()

    def test_get_latest_configuration_prunes_removed_entries_on_reload(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            deployment_dir = Path(tmpdir)
            (deployment_dir / "configuration.yml").write_text(
                "\n".join(
                    [
                        "DEFAULT_MAX_TIME: 180",
                        "DEFAULT_RESOURCE_LOGIN: default-user",
                        "DEFAULT_RESOURCE_PASSWORD: default-pass",
                        "",
                    ]
                ),
                encoding="utf-8",
            )
            (deployment_dir / "resources.yml").write_text(
                "\n".join(
                    [
                        "resource-1:",
                        "  url: http://example.invalid/lab1",
                        "resource-2:",
                        "  url: http://example.invalid/lab2",
                        "",
                    ]
                ),
                encoding="utf-8",
            )
            (deployment_dir / "laboratories.yml").write_text(
                "\n".join(
                    [
                        "lab-1:",
                        "  resources: [resource-1]",
                        "lab-2:",
                        "  resources: [resource-2]",
                        "",
                    ]
                ),
                encoding="utf-8",
            )
            (deployment_dir / "credentials.yml").write_text(
                "\n".join(
                    [
                        "administrators:",
                        "  admin-1:",
                        "    password: hash",
                        "  admin-2:",
                        "    password: hash",
                        "external:",
                        "  tester-1:",
                        "    password: hash",
                        "    laboratories: [lab-1]",
                        "  tester-2:",
                        "    password: hash",
                        "    laboratories: [lab-2]",
                        "",
                    ]
                ),
                encoding="utf-8",
            )

            app = Flask(__name__)
            app.config["LABDISCOVERYENGINE_DIRECTORY"] = str(deployment_dir)

            with app.app_context():
                config = get_latest_configuration()
                self.assertIn("resource-2", config.resources)
                self.assertIn("lab-2", config.laboratories)
                self.assertIn("admin-2", config.administrators)
                self.assertIn("tester-2", config.external_users)

                (deployment_dir / "resources.yml").write_text(
                    "\n".join(
                        [
                            "resource-1:",
                            "  url: http://example.invalid/lab1",
                            "",
                        ]
                    ),
                    encoding="utf-8",
                )
                (deployment_dir / "laboratories.yml").write_text(
                    "\n".join(
                        [
                            "lab-1:",
                            "  resources: [resource-1]",
                            "",
                        ]
                    ),
                    encoding="utf-8",
                )
                (deployment_dir / "credentials.yml").write_text(
                    "\n".join(
                        [
                            "administrators:",
                            "  admin-1:",
                            "    password: hash",
                            "external:",
                            "  tester-1:",
                            "    password: hash",
                            "    laboratories: [lab-1]",
                            "",
                        ]
                    ),
                    encoding="utf-8",
                )
                for configuration_type in (
                    ConfigurationFileNames.configuration,
                    ConfigurationFileNames.resources,
                    ConfigurationFileNames.credentials,
                    ConfigurationFileNames.laboratories,
                ):
                    config.last_check[configuration_type] = datetime.datetime.utcfromtimestamp(0)

                config = get_latest_configuration(config)

            self.assertNotIn("resource-2", config.resources)
            self.assertNotIn("lab-2", config.laboratories)
            self.assertNotIn("admin-2", config.administrators)
            self.assertNotIn("tester-2", config.external_users)
