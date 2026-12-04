import unittest
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[3]


class ProcessSecretContractTests(unittest.TestCase):
    def test_cloudflared_token_uses_environment(self) -> None:
        compose = (REPO_ROOT / "docker-compose.platform.yml").read_text(encoding="utf-8")
        service = compose[compose.index("  cloudflared:"):compose.index("  paperless-postgres:")]

        self.assertIn('TUNNEL_TOKEN: "${CLOUDFLARE_TUNNEL_TOKEN}"', service)
        self.assertNotIn("--token", service)

    def test_paperless_token_enters_javascript_argv_only(self) -> None:
        entrypoint = (REPO_ROOT / "services/mcp/paperless/entrypoint.sh").read_text(encoding="utf-8")
        launcher = (REPO_ROOT / "services/mcp/paperless/launch-paperless.cjs").read_text(encoding="utf-8")
        dockerfile = (REPO_ROOT / "services/mcp/paperless/Dockerfile").read_text(encoding="utf-8")
        exec_line = next(line for line in entrypoint.splitlines() if line.startswith("exec "))

        self.assertNotIn("PAPERLESS_API_TOKEN", exec_line)
        self.assertIn("COPY launch-paperless.cjs /launch-paperless.cjs", dockerfile)
        self.assertIn("process.argv = [process.execPath, cliPath, baseUrl, apiToken", launcher)
        self.assertIn("Module.runMain()", launcher)

    def test_oauth_curl_secrets_use_descriptors(self) -> None:
        script = (REPO_ROOT / "scripts/setup/setup-oauth.sh").read_text(encoding="utf-8")

        self.assertIn("--header @/dev/fd/3 --data-binary @-", script)
        self.assertIn("json.dumps", script)
        self.assertNotIn('-H "${IMMICH_AUTH_HEADER}"', script)
        self.assertNotIn('-d "${OAUTH_CONFIG}"', script)
        self.assertNotIn('password\\\":\\\"${ADMIN_PASSWORD}', script)

    def test_immich_go_keys_require_environment_support(self) -> None:
        upload = (REPO_ROOT / "scripts/tools/immich-bulk-upload/immich-bulk-upload.sh").read_text(encoding="utf-8")
        recursive = (REPO_ROOT / "scripts/tools/immich-bulk-upload/test-recursive-upload.sh").read_text(encoding="utf-8")
        credentials = (REPO_ROOT / "scripts/tools/immich-bulk-upload/immich-go-credentials.sh").read_text(encoding="utf-8")

        self.assertNotIn('--api-key="$IMMICH_API_KEY"', upload)
        self.assertNotIn('--admin-api-key="$IMMICH_ADMIN_API_KEY"', upload)
        self.assertNotIn('--api-key="$IMMICH_API_KEY"', recursive)
        self.assertIn("immich-go upload from-folder --help", credentials)
        self.assertIn("export IMMICH_API_KEY", credentials)
        self.assertIn("export IMMICH_ADMIN_API_KEY", credentials)
        self.assertIn("return 1", credentials)

    def test_face_plugin_key_enters_python_argv_only(self) -> None:
        script = (REPO_ROOT / "scripts/tools/immich-face-to-album/immich-face-to-album.sh").read_text(encoding="utf-8")
        launcher = (REPO_ROOT / "scripts/tools/immich-face-to-album/run-plugin.py").read_text(encoding="utf-8")

        self.assertNotIn('--key "$api_key"', script)
        self.assertIn('IMMICH_FACE_TO_ALBUM_API_KEY="$api_key" "${cmd[@]}"', script)
        self.assertIn('os.environ.pop("IMMICH_FACE_TO_ALBUM_API_KEY"', launcher)
        self.assertIn('sys.argv = [str(plugin), "--key", api_key, *forwarded_args]', launcher)


if __name__ == "__main__":
    unittest.main()
