"""Preapproved shell destinations are exact and project consent is external."""

import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from wippen.config import ConfigError, load_config
from wippen.safety.network_consents import approved_destinations
from wippen.safety.outbound_policy import Destination


class ProjectNetworkTests(unittest.TestCase):
    def test_project_list_is_ignored_until_consented_and_changes_require_fresh_consent(self):
        with TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            project = root / "project"
            user = root / "config" / "wippen"
            project_settings = project / ".wippen"
            user.mkdir(parents=True)
            project_settings.mkdir(parents=True)
            (user / "config.json").write_text('{"network_allow": ["packages.test:443", "[::1]:8080"]}')
            config = project_settings / "config.json"
            config.write_text('{"network_allow": ["mirror.test:443"]}')
            ask = Mock(return_value=True)
            with patch.dict(os.environ, {"XDG_CONFIG_HOME": str(user.parent)}):
                initial = load_config(project, {})
                assert not (user / "network-consents").exists()
                self.assertEqual(approved_destinations(initial.network_allow, initial.project_network_allow, user),
                                 frozenset({Destination("packages.test", 443), Destination("::1", 8080)}))
                allowed = approved_destinations(initial.network_allow, initial.project_network_allow, user, ask)
                self.assertIn(Destination("mirror.test", 443), allowed)
                ask.assert_called_once_with(project, (Destination("mirror.test", 443),))
                self.assertEqual(approved_destinations(initial.network_allow, initial.project_network_allow, user), allowed)
                self.assertEqual(len(list((user / "network-consents").iterdir())), 1)
                self.assertFalse((project / "network-consents").exists())
                config.write_text(json.dumps({"network_allow": ["mirror.test:444"]}))
                changed = load_config(project, {})
                self.assertEqual(approved_destinations(changed.network_allow, changed.project_network_allow, user),
                                 frozenset(initial.network_allow))

    def test_rejects_wildcards_and_origins_instead_of_hosts_with_ports(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            user = root / "config" / "wippen"
            user.mkdir(parents=True)
            with patch.dict(os.environ, {"XDG_CONFIG_HOME": str(user.parent)}):
                for value in ("*.example.test:443", "https://example.test:443", "example.test", "[::1]:0"):
                    with self.subTest(value=value):
                        (user / "config.json").write_text(json.dumps({"network_allow": [value]}))
                        with self.assertRaisesRegex(ConfigError, "exact host:port"):
                            load_config(root, {})
