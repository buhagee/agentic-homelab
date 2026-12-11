import os
import subprocess
import tempfile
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

    def test_bouncer_key_stays_private_during_registration_and_rendering(self):
        # Mock the cscli raw output and audit argv of every credential-handling subprocess.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            secret = root / "private.env"
            secret.write_text("KEEP=untouched\nCROWDSEC_LAPI_KEY=old\n")
            if os.geteuid() == 0:
                os.chown(secret, 65534, 65534)
            owner = (secret.stat().st_uid, secret.stat().st_gid)
            overlay = root / "overlay.env"
            overlay.symlink_to(secret)
            (root / "middlewares.yml.tmpl").write_text("key: __CROWDSEC_LAPI_KEY__\n")
            log = root / "argv"
            for command in ("docker", "python3", "sed"):
                wrapper = root / command
                action = ('printf "%s" "$FIXTURE_KEY"' if command == "docker"
                          else f'exec /usr/bin/{command} "$@"')
                wrapper.write_text('#!/bin/sh\nprintf "%s\\n" "$@" >> "$FIXTURE_LOG"\n' + action + "\n")
                wrapper.chmod(0o700)
            key = "a" * 41 + "+/"
            result = subprocess.run(
                ["bash", "-ec",
                 'source "$1/scripts/lib/crowdsec.sh"; source "$1/scripts/lib/render-config.sh"; '
                 'register_bouncer crowdsec sample "$2/overlay.env" CROWDSEC_LAPI_KEY; '
                 'mkdir -p "$2/infrastructure/traefik/config/dynamic"; '
                 'cp "$2/middlewares.yml.tmpl" "$2/infrastructure/traefik/config/dynamic/"; '
                 'render_traefik_dynamic "$2"', "_", REPO_ROOT, root],
                env=os.environ | {"PATH": str(root) + ":" + os.environ["PATH"], "FIXTURE_KEY": key,
                                  "FIXTURE_LOG": str(log), "QACEY_DOMAIN": "fixture.example"},
                check=True, text=True, capture_output=True)
            self.assertEqual(secret.read_text(), "KEEP=untouched\nCROWDSEC_LAPI_KEY=" + key + "\n")
            self.assertTrue(overlay.is_symlink())
            self.assertEqual((secret.stat().st_uid, secret.stat().st_gid), owner)
            self.assertEqual(secret.stat().st_mode & 0o777, 0o600)
            self.assertEqual((root / "infrastructure/traefik/config/dynamic/middlewares.yml").read_text(),
                             "key: " + key + "\n")
            self.assertNotIn(key, log.read_text() + result.stdout + result.stderr)

    def test_bouncer_retry_only_rotates_a_rejected_registration(self):
        script = """
source scripts/lib/crowdsec.sh
source scripts/lib/render-config.sh
docker() {
    printf '%s\n' "$5" >> "$EVENTS"
    case "$5" in
      inspect) return 0 ;;
      add) printf '%s' "$NEW_KEY" ;;
      delete) return 0 ;;
      *) return 1 ;;
    esac
}
curl() {
    local header
    IFS= read -r header
    [[ "$header" == "X-Api-Key: $SAVED_KEY" ]] || return 1
    printf '%s' "$STATUS"
}
CROWDSEC_LAPI_KEY="$SAVED_KEY"
ensure_bouncer crowdsec sample "$DEST" CROWDSEC_LAPI_KEY 127.0.0.1
"""
        for status, writable, expected, success in (
                ("200", True, ["inspect"], True),
                ("403", True, ["inspect", "delete", "add"], True),
                ("500", True, ["inspect"], False),
                ("403", False, ["inspect", "delete", "add", "delete"], False)):
            with self.subTest(status=status, writable=writable), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                output = root / "events"
                dest = root / "env" if writable else root / "missing" / "env"
                old = "a" * 64
                new = "b" * 43
                if writable:
                    dest.write_text("CROWDSEC_LAPI_KEY=" + old + "\n")
                result = subprocess.run(["bash", "-c", script], cwd=REPO_ROOT,
                                        env=os.environ | {"EVENTS": str(output), "SAVED_KEY": old,
                                                          "NEW_KEY": new, "STATUS": status, "DEST": str(dest)},
                                        text=True, capture_output=True)
                self.assertEqual(result.returncode == 0, success, result.stderr)
                self.assertEqual(output.read_text().splitlines(), expected)
                if writable:
                    self.assertIn(new if status == "403" else old, dest.read_text())
                self.assertNotIn(new, result.stdout + result.stderr)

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
        self.assertIn("run_immich_upload", upload)
        self.assertIn("run_immich_upload", recursive)
        self.assertIn('immich-go upload from-folder --config="$config"', credentials)
        self.assertIn("umask 077", credentials)

    def test_face_plugin_key_enters_python_argv_only(self) -> None:
        script = (REPO_ROOT / "scripts/tools/immich-face-to-album/immich-face-to-album.sh").read_text(encoding="utf-8")
        launcher = (REPO_ROOT / "scripts/tools/immich-face-to-album/run-plugin.py").read_text(encoding="utf-8")

        self.assertNotIn('--key "$api_key"', script)
        self.assertIn('IMMICH_FACE_TO_ALBUM_API_KEY="$api_key" "${cmd[@]}"', script)
        self.assertIn('os.environ.pop("IMMICH_FACE_TO_ALBUM_API_KEY"', launcher)
        self.assertIn('sys.argv = [str(plugin), "--key", api_key, *forwarded_args]', launcher)


if __name__ == "__main__":
    unittest.main()
