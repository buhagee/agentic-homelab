#!/usr/bin/env python3
"""Exercise the actual Envoy allow/deny chain with a disposable RSA issuer and Unix upstream."""
import base64
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler
import json
import os
from pathlib import Path
import re
import socketserver
import subprocess
import tempfile
import threading
import time

ROOT = Path(__file__).resolve().parents[2]
FIXTURE = dict(KIRO_HOSTNAME="kiro.example.test", KIRO_ALLOWED_EMAIL="owner@example.test",
               KIRO_ACCESS_TEAM="issuer.example.test", KIRO_ACCESS_AUD="fixture-audience",
               KIRO_SOCKET_GID="1000")


def run(*args, **kwargs):
    return subprocess.check_output(args, **kwargs)


def b64(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def token(key, **claims):
    header = b64(b'{"alg":"RS256","kid":"fixture"}')
    payload = dict(iss="https://" + FIXTURE["KIRO_ACCESS_TEAM"], aud=FIXTURE["KIRO_ACCESS_AUD"],
                   email=FIXTURE["KIRO_ALLOWED_EMAIL"], exp=int(time.time()) + 300)
    data = f"{header}.{b64(json.dumps({**payload, **claims}).encode())}".encode()
    signature = run("openssl", "dgst", "-sha256", "-sign", key, input=data)
    return data.decode() + "." + b64(signature)


class Backend(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(204)
        self.end_headers()

    def log_message(self, *args):
        pass


def main():
    compose = run("docker", "compose", "--env-file", "versions.env", "-f",
                  "infrastructure/kiro-crew/compose.yaml", "config", "--format", "json",
                  cwd=ROOT, env={**os.environ, **FIXTURE})
    service = json.loads(compose)["services"]["verifier"]
    assert not service.get("ports") and service["labels"]["traefik.http.routers.kiro-crew.rule"] == (
        "Host(`kiro.example.test`)")
    config = service["environment"]["KIRO_ENVOY_CONFIG"]
    with tempfile.TemporaryDirectory() as temp:
        path = Path(temp)
        configfile = path / "envoy.yaml"
        configfile.write_text(config)
        cmd = ["docker", "run", "--rm", "-v", f"{path}:/fixture:ro", "--user", f"{os.getuid()}:{os.getgid()}",
               "--entrypoint", "/usr/local/bin/envoy"]
        envoy = [service["image"], "-c", "/fixture/envoy.yaml", "--concurrency", "1"]
        run(*cmd, *envoy, "--mode", "validate")
        # Keep the production policy and filters. Supply the fixture issuer's public key locally.
        key = path / "signer"
        run("openssl", "genrsa", "-out", key, "2048")
        modulus = run("openssl", "rsa", "-in", key, "-modulus", "-noout").decode().strip().split("=")[1]
        jwks = {"keys": [dict(kty="RSA", alg="RS256", kid="fixture", e="AQAB", n=b64(bytes.fromhex(modulus)))]}
        keyfile = path / "public.jwks"
        keyfile.write_text(json.dumps(jwks))
        keydata = key.read_bytes()
        key.unlink()  # The container receives only the fixture public key.
        config, count = re.subn(r"(?m)^( +)remote_jwks:\n(?:\1 +[^\n]+\n)+",
                                r"\1local_jwks: {filename: /fixture/public.jwks}\n", config)
        assert count == 1
        configfile.write_text(config.replace("/run/kiro-ingress/gateway.sock", "/fixture/backend.sock"))
        with tempfile.NamedTemporaryFile() as private, socketserver.UnixStreamServer(
                str(path / "backend.sock"), Backend) as upstream:
            private.write(keydata)
            private.flush()
            threading.Thread(target=upstream.serve_forever, daemon=True).start()
            container = run(*cmd, "-d", "-p", "127.0.0.1::8080", *envoy).decode().strip()
            try:
                port = int(run("docker", "port", container, "8080/tcp").decode().strip().rsplit(":", 1)[1])

                def status(assertion=None):
                    headers = {"Host": FIXTURE["KIRO_HOSTNAME"]}
                    if assertion:
                        headers["cf-access-jwt-assertion"] = assertion
                    conn = HTTPConnection("127.0.0.1", port, timeout=3)
                    try:
                        conn.request("GET", "/api/sessions", headers=headers)
                        return conn.getresponse().status
                    finally:
                        conn.close()

                for _ in range(100):
                    try:
                        if status() == 401:
                            break
                    except OSError:
                        pass
                    time.sleep(.1)
                assert status() == 401
                for claims, expected in [({"email": "other@example.test"}, 403), ({"aud": "other"}, 403),
                                         ({"iss": "https://other.example.test"}, 401), ({"exp": 1}, 401), ({}, 204)]:
                    actual = status(token(private.name, **claims))
                    assert actual == expected, (claims, expected, actual)
            finally:
                subprocess.run(["docker", "rm", "-f", container], check=False)
                upstream.shutdown()


if __name__ == "__main__":
    main()
