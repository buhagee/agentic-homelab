import importlib.util
import unittest
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[3]
AUTHORIZATION = (
    REPO_ROOT / "services" / "mcp" / "intervals" / "authorization.py"
)
SERVER = REPO_ROOT / "services" / "mcp" / "intervals" / "run.py"


def load_authorization_module():
    spec = importlib.util.spec_from_file_location(
        "intervals_mcp_authorization", AUTHORIZATION
    )
    if spec is None or spec.loader is None:
        raise AssertionError("unable to load Intervals authorization parser")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class IntervalsMCPContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.authorization = load_authorization_module()
        cls.server_source = SERVER.read_text(encoding="utf-8")

    def test_raw_api_key_is_preserved(self):
        self.assertEqual(
            self.authorization.api_key_from_authorization("personal-api-key"),
            "personal-api-key",
        )

    def test_bearer_api_key_is_unwrapped(self):
        self.assertEqual(
            self.authorization.api_key_from_authorization("Bearer personal-api-key"),
            "personal-api-key",
        )

    def test_missing_and_malformed_credentials_are_rejected(self):
        for value in ("", "   ", "Bearer", "Basic personal-api-key", "key extra"):
            with self.subTest(value=value):
                self.assertIsNone(
                    self.authorization.api_key_from_authorization(value)
                )

    def test_middleware_rejects_before_dispatch(self):
        self.assertIn(
            'request.headers.getlist("Authorization")', self.server_source
        )
        self.assertIn("len(authorization_values) != 1", self.server_source)
        self.assertLess(
            self.server_source.index("return _unauthorized()"),
            self.server_source.index("return await call_next(request)"),
        )


if __name__ == "__main__":
    unittest.main()
