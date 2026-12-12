import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO_ROOT / "scripts" / "testing"))
from check_automerge_policy import evaluate


class AutomergePolicyTests(unittest.TestCase):
    def test_renovate_stateless_versions_only_passes(self):
        self.assertIsNone(
            evaluate("renovate[bot]", ["stateless"], ["versions.env"])
        )

    def test_renovate_manual_update_passes(self):
        self.assertIsNone(evaluate("renovate[bot]", [], ["versions.env"]))

    def test_kiro_renovate_pin_changes_only_the_runtime_version(self):
        base = {"version": "0.14.3", "installer_version": "0.14.3", "installer_sha256": "a" * 64}
        candidate = dict(base, version="0.14.4")
        paths = ["infrastructure/kiro-vm/release.json"]
        self.assertIsNone(evaluate("renovate[bot]", [], paths, kiro_base=base, kiro_head=candidate))
        for change in (dict(candidate, installer_sha256="b" * 64), dict(candidate, version="0.14.2")):
            self.assertIsNotNone(evaluate("renovate[bot]", [], paths, kiro_base=base, kiro_head=change))
        self.assertIsNotNone(evaluate("renovate[bot]", [], paths + ["versions.env"],
                                      kiro_base=base, kiro_head=candidate))

    def test_renovate_touching_compose_fails(self):
        self.assertIsNotNone(
            evaluate(
                "renovate[bot]",
                ["stateless"],
                ["versions.env", "docker-compose.platform.yml"],
            )
        )

    def test_renovate_stateful_touching_compose_fails(self):
        self.assertIsNotNone(
            evaluate(
                "renovate[bot]",
                ["stateful"],
                ["versions.env", "docker-compose.platform.yml"],
            )
        )

    def test_human_author_is_not_constrained(self):
        self.assertIsNone(
            evaluate("alice", [], ["docker-compose.platform.yml"])
        )

    def test_renovate_native_runtime_patch_or_minor_passes(self):
        self.assertIsNone(
            evaluate(
                "qacey-renovate[bot]",
                ["native-runtime"],
                [
                    "infrastructure/dev-agent/release.json",
                    "infrastructure/dev-agent/runtime/openchamber/package.json",
                    "infrastructure/dev-agent/runtime/openchamber/package-lock.json",
                ],
            )
        )

    def test_renovate_native_runtime_release_only_passes(self):
        self.assertIsNone(
            evaluate(
                "qacey-renovate[bot]",
                ["native-runtime"],
                ["infrastructure/dev-agent/release.json"],
            )
        )

    def test_renovate_native_runtime_major_passes_for_manual_merge(self):
        self.assertIsNone(
            evaluate(
                "qacey-renovate[bot]",
                ["native-runtime", "major"],
                ["infrastructure/dev-agent/release.json"],
            )
        )

    def test_renovate_cannot_approve_its_own_runtime_probe(self):
        self.assertIsNotNone(evaluate("qacey-renovate[bot]", ["native-runtime"],
            ["infrastructure/dev-agent/release.json", "infrastructure/dev-agent/deployment_probe.py"]))

    def test_renovate_mixing_versions_and_native_runtime_fails(self):
        self.assertIsNotNone(
            evaluate(
                "qacey-renovate[bot]",
                ["native-runtime"],
                ["versions.env", "infrastructure/dev-agent/release.json"],
            )
        )

    def test_renovate_versions_env_major_passes_for_manual_merge(self):
        # Major label on versions.env still passes CI check so maintainer can manually merge it;
        # major native runtime updates fail automerge-policy unless labeled/reviewed or split.
        self.assertIsNone(
            evaluate(
                "qacey-renovate[bot]",
                ["major"],
                ["versions.env"],
            )
        )


if __name__ == "__main__":
    unittest.main()
