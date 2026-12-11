# agentic-homelab

A self-hosted platform for personal services, MCP servers, and native development on a single home server plus a small VPS edge.

The platform is Docker Compose first. Everything is declared in git: service
definitions, Traefik routing, CrowdSec policy, and backup and restore scripts. Secrets stay outside git and are rendered at
start time.

## Architecture

```
                     Internet
                        |
              +---------+----------+
              |   Oracle VPS       |
              |  Traefik (TLS)     |
              |  CrowdSec, uptime  |
              +---------+----------+
                        | WireGuard tunnel
              +---------+----------+
              |   Home server      |
              |  Traefik + services|
              |  Native dev tools  |
              |  MCP tool servers  |
              |  Backups (restic)  |
              +--------------------+
```

- **Edge:** a small VPS terminates TLS, runs CrowdSec, and forwards traffic to
  the home server over WireGuard.
- **Core:** Docker Compose profiles run media, documents, passwords, home
  automation, and search.
- **Development:** Native Codex uses an independent development
  account. Platform MCP servers provide search, academic, browser, and document tools.
- **Operations:** systemd timers run backups, health checks, deploy
  reconciliation, and Renovate. Git is the source of truth.

## Services

| Area | Examples |
| --- | --- |
| Edge and routing | Traefik, Cloudflared, CrowdSec |
| MCP tools | Academic papers, Paperless |
| Media and documents | Immich, Paperless-ngx |
| Personal | Vaultwarden, Home Assistant, AdGuard Home |
| Data | PostgreSQL, Redis |

## Quick start

```bash
cp .env.example .env
# fill in the values for your host
bash scripts/setup/first-time-setup.sh
bash scripts/start.sh
```

Real secrets belong in `secrets/.env`. Traefik and OAuth templates are rendered
from `secrets/.env` at start time; rendered files are gitignored.

## Optional shared native development

The [Codex foundation](docs/operations/codex.md) describes the dedicated development account. See [development operations](docs/operations/dev-operations.md) for the allowlisted host tools.

For always-on Kiro development, the [Kiro VM runbook](docs/operations/kiro-vm.md) covers the isolated Ubuntu guest, native Mac relay, and host-approved recovery access.

## Security posture

- No credentials in git. Secret values live in `secrets/.env` on the host.
- CI runs gitleaks on every push and pull request.
- `main` requires a pull request and a green CI run. Direct pushes are blocked.
- Renovate automerges eligible stateless and stateful patch and minor image updates, after every
  required check passes.
- Containers drop capabilities, use read-only root filesystems where possible,
  and publish no host ports except the ones the edge needs.

## Licence

MIT. See [LICENSE](LICENSE).
