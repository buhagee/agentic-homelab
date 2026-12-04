import importlib.util
import unittest
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[3]
COMPOSE = REPO_ROOT / "docker-compose.platform.yml"
SERVER = REPO_ROOT / "services" / "mcp" / "crawl4ai" / "server.py"
URL_POLICY = REPO_ROOT / "services" / "mcp" / "crawl4ai" / "url_policy.py"
NETGUARD = REPO_ROOT / "services" / "crawl4ai-netguard" / "apply-egress-policy.sh"
FIRST_TIME_SETUP = REPO_ROOT / "scripts" / "setup" / "first-time-setup.sh"
ENV_EXAMPLE = REPO_ROOT / ".env.example"


def service_block(text, name, next_name):
    return text.split(f"  {name}:\n", 1)[1].split(f"  {next_name}:\n", 1)[0]


class Crawl4AIContractTests(unittest.TestCase):
    def test_bridge_sends_bearer_token(self):
        text = SERVER.read_text(encoding="utf-8")
        self.assertIn("CRAWL4AI_API_TOKEN", text)
        self.assertIn("Authorization", text)
        self.assertIn("Bearer", text)

    def test_both_services_receive_the_token(self):
        text = COMPOSE.read_text(encoding="utf-8")
        crawl_block = text.split("  crawl4ai:\n", 1)[1].split("  mcp-crawl4ai:\n", 1)[0]
        mcp_block = text.split("  mcp-crawl4ai:\n", 1)[1].split("  mcp-academic-papers:\n", 1)[0]
        for block in (crawl_block, mcp_block):
            self.assertIn("CRAWL4AI_API_TOKEN", block)
            self.assertIn("${CRAWL4AI_API_TOKEN}", block)

    def test_first_time_setup_generates_the_token(self):
        text = FIRST_TIME_SETUP.read_text(encoding="utf-8")
        self.assertIn("CRAWL4AI_API_TOKEN", text)
        self.assertIn("CRAWL4AI_API_TOKEN=${CRAWL4AI_API_TOKEN}", text)

    def test_env_example_documents_the_secret(self):
        self.assertIn("CRAWL4AI_API_TOKEN", ENV_EXAMPLE.read_text(encoding="utf-8"))

    def test_all_browser_requests_use_validated_urls(self):
        text = SERVER.read_text(encoding="utf-8")
        self.assertEqual(text.count("validated_url = validate_public_http_url(url)"), 2)
        self.assertEqual(text.count('json={"url": validated_url, "f": "fit"}'), 2)
        self.assertNotIn('json={"url": url, "f": "fit"}', text)

    def test_browser_uses_guarded_network_namespace(self):
        text = COMPOSE.read_text(encoding="utf-8")
        guard_block = service_block(text, "crawl4ai-netguard", "crawl4ai")
        browser_block = service_block(text, "crawl4ai", "mcp-crawl4ai")
        bridge_block = service_block(text, "mcp-crawl4ai", "mcp-academic-papers")
        self.assertIn("- NET_ADMIN", guard_block)
        self.assertIn("crawl4ai-control:", guard_block)
        self.assertIn("crawl4ai-egress: {}", guard_block)
        self.assertIn('network_mode: "service:crawl4ai-netguard"', browser_block)
        self.assertIn("cap_drop:\n      - NET_ADMIN", browser_block)
        self.assertNotIn("qacey-proxy", browser_block)
        self.assertNotIn("qacey-internal", browser_block)
        self.assertIn('HTTP_PROXY: ""', browser_block)
        self.assertIn('http_proxy: ""', browser_block)
        self.assertIn("- crawl4ai-control", bridge_block)

    def test_netguard_covers_private_and_rebinding_destinations(self):
        policy = NETGUARD.read_text(encoding="utf-8")
        established = policy.index("ESTABLISHED,RELATED")
        dns_exception = policy.index("-p udp -d 127.0.0.11 --dport 53 -j ACCEPT")
        loopback_rejection = policy.index("127.0.0.0/8")
        self.assertLess(established, dns_exception)
        self.assertLess(dns_exception, loopback_rejection)
        self.assertNotIn('-o lo -j ACCEPT', policy)
        self.assertIn('iptables -w -A "${IPV4_CHAIN}" -j RETURN', policy)
        for network in (
            "10.0.0.0/8",
            "100.64.0.0/10",
            "127.0.0.0/8",
            "169.254.0.0/16",
            "172.16.0.0/12",
            "192.168.0.0/16",
            "fc00::/7",
            "fe80::/10",
        ):
            self.assertIn(network, policy)
            self.assertLess(established, policy.index(network))
        self.assertIn('-d 2000::/3 -j RETURN', policy)


class Crawl4AIURLPolicyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_file_location("crawl4ai_url_policy", URL_POLICY)
        cls.policy = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.policy)

    def test_public_http_urls_remain_unchanged(self):
        for url in (
            "https://example.com/articles?id=7#summary",
            "http://example.com:8080/",
            "https://[2606:4700:4700::1111]/",
        ):
            self.assertEqual(self.policy.validate_public_http_url(url), url)

    def test_ambiguous_or_non_http_urls_are_rejected(self):
        for url in (
            "file:///etc/passwd",
            "gopher://example.com/",
            " https://example.com/",
            "https://user:secret@example.com/",
            "https://example.com\\@127.0.0.1/",
            "https://example.com:invalid/",
            "https://[fe80::1%25eth0]/",
        ):
            with self.subTest(url=url):
                with self.assertRaises(self.policy.URLPolicyError):
                    self.policy.validate_public_http_url(url)

    def test_non_global_ip_literals_are_rejected(self):
        for url in (
            "http://127.0.0.1/",
            "http://169.254.169.254/latest/meta-data/",
            "http://192.168.1.10/",
            "http://[::1]/",
        ):
            with self.subTest(url=url):
                with self.assertRaises(self.policy.URLPolicyError):
                    self.policy.validate_public_http_url(url)


if __name__ == "__main__":
    unittest.main()
