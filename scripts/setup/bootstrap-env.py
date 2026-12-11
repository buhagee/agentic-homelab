"""Prepare and validate both first-time setup dotenv files before publishing them."""
import getpass
import os
import re
import secrets
import subprocess
import sys
import tempfile
from contextlib import ExitStack
from pathlib import Path


# These may be supplied in the public example before the first setup.
PRIVATE = set("""
    ADMIN_PASSWORD B2_ACCOUNT_KEY CF_DNS_API_TOKEN CLOUDFLARE_TUNNEL_TOKEN
    CROWDSEC_ENROLLMENT_TOKEN CROWDSEC_LAPI_KEY DESEC_TOKEN GOOGLE_CLIENT_SECRET
    HA_LONG_LIVED_TOKEN IMMICH_API_KEY IMMICH_DB_PASSWORD PAPERLESS_API_TOKEN
    PAPERLESS_DB_PASSWORD PAPERLESS_SECRET_KEY PAPER_SEARCH_MCP_CORE_API_KEY
    PAPER_SEARCH_MCP_DOAJ_API_KEY PAPER_SEARCH_MCP_GOOGLE_SCHOLAR_PROXY_URL
    PAPER_SEARCH_MCP_SEMANTIC_SCHOLAR_API_KEY PAPER_SEARCH_MCP_ZENODO_ACCESS_TOKEN
    RESTIC_PASSWORD SMTP_PASSWORD VAULTWARDEN_ADMIN_TOKEN WIREGUARD_HOME_PRIVATE_KEY
""".split())


def compose(root, files, options, model=None):
    args = ["docker", "compose", "--project-name", "qacey-platform",
            "-f", "-" if model else str(root / "docker-compose.platform.yml")]
    for file in files:
        args.extend(["--env-file", str(file)])
    # Shell exports would otherwise silently override settings being validated.
    env = {key: os.environ[key] for key in ("HOME", "PATH", "DOCKER_CONFIG") if key in os.environ}
    result = subprocess.run([*args, "config", *options], cwd=root, env=env,
                            input=model, capture_output=True, text=True)
    if result.returncode:
        raise ValueError("Docker Compose could not parse the configuration. Check the dotenv syntax and Compose inputs.")
    return result.stdout


def prompt(settings, key, default=""):
    current = settings.get(key, "") or default
    if current.startswith("CHANGE_ME"):
        current = default
    private = key in PRIVATE
    hint = (" [keep existing]" if private else f" [{current}]") if current else ""
    message = f"  {key}{hint}: "
    while True:
        response = getpass.getpass(message) if private and sys.stdin.isatty() else input(message)
        value = response or current
        if value:
            return value
        print(f"{key} is required.", file=sys.stderr)


def collect(root, settings):
    updates = {"PLATFORM_DIR": str(root)}
    updates["QACEY_DOMAIN"] = prompt(settings, "QACEY_DOMAIN", "example.com")
    default_resolver = "cloudflare" if "example.com" in updates["QACEY_DOMAIN"] else "letsencrypt"
    resolver = settings.get("CERT_RESOLVER") or default_resolver
    if resolver not in {"cloudflare", "letsencrypt"}:
        raise ValueError("CERT_RESOLVER must be cloudflare or letsencrypt.")
    updates["CERT_RESOLVER"] = resolver
    credentials = ("CLOUDFLARE_TUNNEL_TOKEN", "CF_DNS_API_TOKEN") if resolver == "cloudflare" else ("DESEC_TOKEN",)
    for key in credentials:
        updates[key] = prompt(settings, key)
    updates["ACME_EMAIL"] = prompt(settings, "ACME_EMAIL")
    updates["ADMIN_USER"] = prompt(settings, "ADMIN_USER", "admin")
    updates["ADMIN_EMAIL"] = prompt(settings, "ADMIN_EMAIL")
    while True:
        password = prompt(settings, "ADMIN_PASSWORD")
        if (len(password) >= 8 and re.search("[a-z]", password)
                and re.search("[A-Z]", password) and re.search(r"[0-9!@#$%^&*()_+=-]", password)):
            updates["ADMIN_PASSWORD"] = password
            break
        print("Use at least eight characters with upper case, lower case and a digit or symbol.", file=sys.stderr)
    for key in ("ALERT_EMAIL_TO", "ALERT_EMAIL_FROM", "SMTP_USER", "SMTP_PASSWORD"):
        updates[key] = prompt(settings, key)
    for key, default in (("SMTP_HOST", "smtp.gmail.com"), ("SMTP_PORT", "587"), ("SMTP_ENCRYPTION", "starttls")):
        if not settings.get(key):
            updates[key] = default
    for key in ("IMMICH_DB_PASSWORD", "CROWDSEC_LAPI_KEY", "VAULTWARDEN_ADMIN_TOKEN",
                "PAPERLESS_DB_PASSWORD", "PAPERLESS_SECRET_KEY"):
        if not settings.get(key):
            updates[key] = secrets.token_hex(32)
    return updates


def encode(value):
    if any(ch in value for ch in ("\n", "\r", "`", "$(")):
        raise ValueError("A setting contains syntax unsupported by the platform dotenv loader.")
    if re.fullmatch(r"[A-Za-z0-9_./:@%+=,-]+", value):
        return value
    escaped = value.replace("\\", "\\\\").replace('"', '\\"').replace("$", "\\$")
    return f'"{escaped}"'


def merged(public, private, updates):
    public_lines, private_lines = [], []
    private_keys = {line.partition("=")[0] for line in private.splitlines() if "=" in line}
    for source, destination in ((public, public_lines), (private, private_lines)):
        for line in source.splitlines():
            key, sep, _ = line.partition("=")
            if sep and key in updates:
                continue
            if destination is public_lines and key in PRIVATE and key in private_keys:
                continue
            (private_lines if sep and key in PRIVATE else destination).append(line)
    for key, value in updates.items():
        (private_lines if key in PRIVATE else public_lines).append(f"{key}={encode(value)}")
    return ("\n".join(public_lines) + "\n", "\n".join(private_lines) + "\n")


def stage(stack, target, content):
    with tempfile.NamedTemporaryFile(dir=target.parent, prefix=".bootstrap-", suffix=".env",
                                     mode="w", encoding="utf-8", delete=False) as handle:
        path = Path(handle.name)
        stack.callback(path.unlink, missing_ok=True)
        if target.exists():
            previous = target.stat()
            temporary = os.fstat(handle.fileno())
            if (previous.st_uid, previous.st_gid) != (temporary.st_uid, temporary.st_gid):
                os.fchown(handle.fileno(), previous.st_uid, previous.st_gid)
        handle.write(content)
    return path


def configure(root):
    public = (root / ".env").resolve()
    private = (root / "secrets/.env").resolve()
    if private == public:
        raise ValueError("Public and private dotenv paths must have separate targets.")
    for path in (public, private):
        if path.exists() and not path.is_file():
            raise ValueError(f"Expected a regular dotenv file at {path}")
    originals = {path: path.read_text() for path in (public, private) if path.exists()}
    private.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with ExitStack() as stack:
        sources, inputs = [], {}
        for path, original in originals.items():
            # The example documents empty settings as KEY=   # comment. Bash
            # reads these as empty; Compose otherwise treats the comment as data.
            content = re.sub(r"^([A-Z_][A-Z0-9_]*)=[ \t]+(#[^\n]*)$", r"\2\n\1=", original, flags=re.M)
            if re.search(r"^[A-Z_][A-Z0-9_]*=.*(`|\$\()", content, re.M):
                raise ValueError(f"Unsupported substitution in {path}")
            inputs[path] = content
            sources.append(stage(stack, path, content) if content != original else path)
        # Use Compose's dotenv quoting and overlay precedence for prompt defaults.
        environment = compose(root, sources or [os.devnull], ["--environment"],
                              model="services:\n  dotenv:\n    image: busybox\n")
        settings = dict(line.split("=", 1) for line in environment.splitlines() if "=" in line)
        updates = collect(root, settings)
        new_public, new_private = merged(inputs.get(public, ""), inputs.get(private, ""), updates)
        staged_public = stage(stack, public, new_public)
        staged_private = stage(stack, private, new_private)
        compose(root, [root / "versions.env", staged_public, staged_private], ["--quiet"])
        # Install secrets first so a retry after interruption can still recover all values.
        prior = stage(stack, private, originals[private]) if private in originals else None
        staged_private.replace(private)
        try:
            staged_public.replace(public)
        except OSError:
            if prior is None:
                private.unlink()
            else:
                prior.replace(private)
            raise


if __name__ == "__main__":
    try:
        configure(Path(sys.argv[1]).resolve())
    except (ValueError, OSError, EOFError) as exc:
        sys.exit(f"Setup configuration failed: {exc}")
