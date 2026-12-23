from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

import yaml


ROOT = Path(__file__).resolve().parents[2]


class DeployPreflightTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        shutil.copy(ROOT / "docker-deploy.sh", self.root)
        (self.root / "config.yaml").write_text("deploy_mode: internal\n")
        (self.root / ".env").write_text(
            "MIS_USERNAME=sample\nMIS_PASSWORD=sample\n"
            "WEB_ADMIN_PASSWORD=sample-admin-password\n"
            "WEB_CONFIG_KEY=sample\nWEB_SESSION_SECRET=sample\n"
        )
        (self.root / "bin").mkdir()
        docker = self.root / "bin/docker"
        docker.write_text('#!/bin/sh\nprintf "%s\\n" "$*" >> "$DOCKER_CALLS"\n')
        docker.chmod(0o755)
        self.env = dict(os.environ)
        self.env["PATH"] = str(self.root / "bin") + os.pathsep + os.environ["PATH"]
        self.env["DOCKER_CALLS"] = str(self.root / "docker-calls.txt")

    def deploy(self):
        return subprocess.run(
            ["bash", str(self.root / "docker-deploy.sh")],
            env=self.env,
            capture_output=True,
            text=True,
            timeout=10,
        )

    def test_missing_company_profile_stops_before_starting_containers(self):
        result = self.deploy()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("CusMade.ovpn", result.stdout + result.stderr)
        self.assertNotIn("up -d", (self.root / "docker-calls.txt").read_text())

    def test_invalid_vpn_credentials_are_rejected_without_printing_password(self):
        (self.root / "vpn").mkdir()
        (self.root / "vpn/CusMade.ovpn").write_text("client\n")
        for content in ("", "Smart.Gao\n", "CusMade\\Smart.Gao\nprivate-test-value\n"):
            with self.subTest(content=bool(content)):
                (self.root / "vpn/auth.txt").write_text(content)
                result = self.deploy()
                output = result.stdout + result.stderr
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("vpn/auth.txt", output)
                self.assertNotIn("private-test-value", output)
                self.assertNotIn("up -d", (self.root / "docker-calls.txt").read_text())

    def test_valid_domain_account_starts_services_without_changing_profile(self):
        (self.root / "vpn").mkdir()
        profile = self.root / "vpn/CusMade.ovpn"
        original = b"client\ndev tun\nauth-user-pass\n"
        profile.write_bytes(original)
        (self.root / "vpn/auth.txt").write_text("Smart.Gao\nprivate-test-value\n")
        result = self.deploy()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        calls = (self.root / "docker-calls.txt").read_text()
        self.assertIn("--wait", calls)
        self.assertEqual(profile.read_bytes(), original)
        self.assertNotIn("private-test-value", result.stdout + result.stderr + calls)

    def test_existing_web_settings_do_not_require_plaintext_mis_password(self):
        (self.root / "vpn").mkdir()
        (self.root / "vpn/CusMade.ovpn").write_text("client\n")
        (self.root / "vpn/auth.txt").write_text("Smart.Gao\nvpn-test-password\n")
        (self.root / "data").mkdir()
        (self.root / "data/settings.enc").write_bytes(b"existing-encrypted-settings")
        env_file = self.root / ".env"
        env_file.write_text(
            env_file.read_text().replace("MIS_USERNAME=sample", "MIS_USERNAME=")
            .replace("MIS_PASSWORD=sample", "MIS_PASSWORD=")
        )
        result = self.deploy()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


class ComposeDeploymentTests(unittest.TestCase):
    def test_application_uses_vpn_network_without_host_proxy_or_admin_capability(self):
        compose = yaml.safe_load((ROOT / "compose.yaml").read_text())
        app = compose["services"]["mis-auto-approve"]
        self.assertEqual(app["network_mode"], "service:openvpn")
        self.assertEqual(app["depends_on"]["openvpn"]["condition"], "service_healthy")
        self.assertEqual(app["environment"]["MIS_HTTP_PROXY"], "")
        self.assertNotIn("NET_ADMIN", app.get("cap_add", []))
        self.assertNotIn("ports", app)
        vpn = compose["services"]["openvpn"]
        self.assertIn("${WEB_PORT:-3011}:8080", vpn["ports"])
        self.assertIn("NET_ADMIN", vpn["cap_add"])
        self.assertIn("openvpn_auth", vpn["secrets"])


if __name__ == "__main__":
    unittest.main()
