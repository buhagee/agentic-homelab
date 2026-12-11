import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
RULESET = REPO_ROOT / "scripts" / "setup" / "github-main-ruleset.json"
INSTALLER = RULESET.with_name("apply-github-ruleset.sh")
REQUIRED_CHECKS = {
    "tests",
    "compose-config",
    "images",
    "build-changed",
    "renovate-config",
    "secrets",
    "automerge-policy",
    "opencode-smoke",
}


class GithubRulesetTests(unittest.TestCase):
    def setUp(self):
        self.data = json.loads(RULESET.read_text(encoding="utf-8"))

    def test_ruleset_is_active_on_the_default_branch(self):
        self.assertEqual(self.data["target"], "branch")
        self.assertEqual(self.data["enforcement"], "active")
        self.assertEqual(self.data["conditions"]["ref_name"]["include"], ["~DEFAULT_BRANCH"])

    def test_nobody_bypasses_the_ruleset(self):
        self.assertEqual(self.data["bypass_actors"], [])

    def test_pull_request_is_required_without_approvals(self):
        rule = next(r for r in self.data["rules"] if r["type"] == "pull_request")
        params = rule["parameters"]
        self.assertEqual(params["required_approving_review_count"], 0)
        self.assertTrue(params["required_review_thread_resolution"])

    def test_direct_pushes_and_deletion_are_blocked(self):
        types = {rule["type"] for rule in self.data["rules"]}
        self.assertIn("non_fast_forward", types)
        self.assertIn("deletion", types)

    def test_all_pipeline_checks_are_required(self):
        rule = next(r for r in self.data["rules"] if r["type"] == "required_status_checks")
        contexts = {c["context"] for c in rule["parameters"]["required_status_checks"]}
        self.assertEqual(contexts, REQUIRED_CHECKS)
        self.assertTrue(rule["parameters"]["strict_required_status_checks_policy"])


class RulesetInstallerTests(unittest.TestCase):
    repo = "operator/homelab"
    endpoint = f"repos/{repo}/rulesets"
    rule = {"name": "main-protection", "id": 42, "source_type": "Repository",
            "source": repo, "target": "branch"}

    def run_installer(self, *pages, lookup_status=0):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            gh = directory / "gh"
            log = directory / "calls.jsonl"
            gh.write_text(
                "#!/usr/bin/env python3\n"
                "import json, os, sys\n"
                "with open(os.environ['CALL_LOG'], 'a') as log:\n"
                "    print(json.dumps(sys.argv[1:]), file=log)\n"
                "if '--method' not in sys.argv:\n"
                "    print(os.environ['RULESET_PAGES'])\n"
                "    sys.exit(int(os.environ['LOOKUP_STATUS']))\n"
            )
            gh.chmod(0o755)
            result = subprocess.run(
                ["bash", str(INSTALLER), self.repo], capture_output=True, text=True,
                env={**os.environ, "PATH": f"{tmp}{os.pathsep}{os.environ['PATH']}",
                     "CALL_LOG": str(log), "RULESET_PAGES": "\n".join(map(json.dumps, pages)),
                     "LOOKUP_STATUS": str(lookup_status)},
            )
            calls = [json.loads(line) for line in log.read_text().splitlines()]
        self.assertEqual(calls[0], ["api", "--paginate", f"{self.endpoint}?includes_parents=false&per_page=100"])
        return result.returncode, calls[1:]

    def test_updates_existing_rule_on_a_later_page(self):
        status, calls = self.run_installer([dict(self.rule, name="other-rule", id=7)], [self.rule])
        self.assertEqual(status, 0)
        self.assertEqual(calls[0], ["api", "--method", "PUT", f"{self.endpoint}/42", "--input", str(RULESET)])
        self.assertEqual(calls[1][:4], ["api", "--method", "PATCH", f"repos/{self.repo}"])
        self.assertEqual(len(calls), 2)

    def test_creates_rule_when_only_unrelated_rules_exist(self):
        status, calls = self.run_installer([dict(self.rule, name="release-tags", target="tag")])
        self.assertEqual(status, 0)
        self.assertEqual(calls[0], ["api", "--method", "POST", self.endpoint, "--input", str(RULESET)])
        self.assertEqual(calls[1][:4], ["api", "--method", "PATCH", f"repos/{self.repo}"])
        self.assertEqual(len(calls), 2)

    def test_lookup_failure_after_one_page_performs_no_writes(self):
        status, calls = self.run_installer([], lookup_status=1)
        self.assertNotEqual(status, 0)
        self.assertEqual(calls, [])

    def test_ambiguous_unowned_or_malformed_results_perform_no_writes(self):
        for page in ([self.rule, dict(self.rule, id=43)], [dict(self.rule, target="tag")],
                     [dict(self.rule, source_type="Organization", source="operator")], {"message": "error"}, [{}]):
            with self.subTest(page=page):
                status, calls = self.run_installer(page)
                self.assertNotEqual(status, 0)
                self.assertEqual(calls, [])


if __name__ == "__main__":
    unittest.main()
