import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
ORACLE = REPO_ROOT / "scripts" / "deploy" / "oracle-deploy.sh"
REPAIR = REPO_ROOT / "scripts" / "maintenance" / "crowdsec-repair.sh"
PASSTHROUGH = REPO_ROOT / "infrastructure" / "traefik" / "oracle" / "dynamic" / "passthrough.yml"
COMPOSE = REPO_ROOT / "docker-compose.oracle.yml"


class OracleDeployContractTests(unittest.TestCase):
    def test_domain_is_validated_before_containers_are_removed(self):
        text = ORACLE.read_text(encoding="utf-8")
        self.assertLess(
            text.index("QACEY_DOMAIN not set"),
            text.index("Stop any pre-existing"),
            "validate .env.oracle before tearing down the edge",
        )

    def test_passthrough_template_uses_the_domain_variable(self):
        text = PASSTHROUGH.read_text(encoding="utf-8")
        self.assertIn("${QACEY_DOMAIN}", text)

    def test_wildcard_cert_and_home_routes_survive_uptime_kuma_retirement(self):
        text = PASSTHROUGH.read_text(encoding="utf-8")
        wildcard = text.split("    wildcard-cert:\n", 1)[1].split("    home-server:\n", 1)[0]
        self.assertIn('"*.${QACEY_DOMAIN}"', wildcard)
        self.assertIn("service: noop@internal", wildcard)
        self.assertIn("service: home-server-svc", text)
        self.assertNotIn("uptime-kuma", text)
        self.assertNotIn("uptime-kuma", COMPOSE.read_text(encoding="utf-8"))

    def test_repair_renders_the_domain_and_probes_it(self):
        text = REPAIR.read_text(encoding="utf-8")
        self.assertIn("${QACEY_DOMAIN}", text)
        self.assertNotIn("example.com", text)

    def test_public_entrypoint_enforces_the_registered_plugin_without_engine_access(self):
        config = (PASSTHROUGH.parents[1] / "traefik.yml").read_text()
        entrypoint = config.split("  websecure:", 1)[1].split("    transport:", 1)[0]
        self.assertIn("crowdsec-bouncer@file", entrypoint)
        self.assertRegex(config, r"moduleName: github.com/maxlerebourg/crowdsec-bouncer-traefik-plugin\s+version: v\d+\.\d+\.\d+")
        self.assertIn("    crowdsec-bouncer:\n      plugin:\n        bouncer:", PASSTHROUGH.read_text())
        proxy = COMPOSE.read_text().split("  oracle-traefik:", 1)[1].split("  crowdsec-oracle:", 1)[0]
        self.assertNotIn("docker.sock", proxy)

    def test_rendered_home_router_accepts_only_configured_subdomains(self):
        lib = REPO_ROOT / "scripts/lib/render-config.sh"
        domain = "family.lab.example"
        with tempfile.TemporaryDirectory() as tmp:
            rendered = Path(tmp) / "routes.yml"
            subprocess.run(
                ["bash", "-ec", 'source "$1"; render_oracle_dynamic "$2" "$3"', "_",
                 lib, PASSTHROUGH, rendered], check=True,
                env=os.environ | {"QACEY_DOMAIN": domain, "CROWDSEC_ORACLE_LAPI_KEY": "a" * 64})
            text = rendered.read_text()
            self.assertNotIn("${", text)
            rule = re.search(r"HostRegexp\(`([^`]+)`\)", text)[1]
            self.assertRegex("vault." + domain, rule)
            for other in (domain, "vault.familyXlab.example", "vault." + domain + ".invalid"):
                self.assertNotRegex(other, rule)
            self.assertEqual(rendered.stat().st_mode & 0o777, 0o600)

    def test_oracle_env_requires_a_private_regular_file(self):
        lib = REPO_ROOT / "scripts/lib/crowdsec.sh"
        with tempfile.TemporaryDirectory() as tmp:
            env_file = Path(tmp) / "env"
            env_file.touch(mode=0o600)
            linked = Path(tmp) / "link"
            linked.symlink_to(env_file)
            def check(path):
                return subprocess.run(["bash", "-c", 'source "$1"; check_oracle_env "$2"',
                                       "_", lib, path], capture_output=True).returncode
            self.assertEqual(check(env_file), 0)
            self.assertNotEqual(check(linked), 0)
            env_file.chmod(0o644)
            self.assertNotEqual(check(env_file), 0)

    def test_next_steps_use_configured_values(self):
        text = ORACLE.read_text(encoding="utf-8")
        self.assertIn("${QACEY_DOMAIN}", text)
        self.assertNotIn("example.com", text)
        self.assertNotIn("203.0.113.10", text)

    def test_repair_probes_a_live_host(self):
        text = REPAIR.read_text(encoding="utf-8")
        self.assertNotIn("files.${QACEY_DOMAIN}", text)
        self.assertIn("vault.${QACEY_DOMAIN}", text)


if __name__ == "__main__":
    unittest.main()
