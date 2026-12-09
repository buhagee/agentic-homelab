# Kiro Crew on the home server

Kiro Crew runs startup development sessions under the private `kiro-crew` Unix account. Personal Codex uses its own account and credentials. The platform deploy and agent accounts do not manage the Crew runtime. These are explicit operator steps for the home server.

## Native gateway

The files in `infrastructure/kiro-crew/` were deployed with Crew 0.14.3 on Ubuntu with systemd 259, AppArmor ABI 5 and an x86-64 CPU. Run these steps from the repository root in an administrative terminal. On an existing installation, inspect the account, unit and state first. Preserve the existing home and stopped/enabled state during maintenance.

1. For a **new** installation, create a system user with its own group and private home. Give it a projects directory for independent startup clones.

   ```sh
   useradd --system --user-group --create-home --home-dir /var/lib/kiro-crew \
     -K HOME_MODE=0700 --shell /usr/sbin/nologin kiro-crew
   install -d -m 0700 -o kiro-crew -g kiro-crew /var/lib/kiro-crew/projects
   ```

2. Run the [official installer](https://kiro.dev/docs/crew/installation/) as the service account. The installer verifies the signed manifest and wheel. Use disk-backed temporary storage with space for the Python runtime, Kiro agent engine and installation.

   ```sh
   runuser -u kiro-crew -- env -i -C /var/lib/kiro-crew \
     HOME=/var/lib/kiro-crew USER=kiro-crew PATH=/usr/local/bin:/usr/bin:/bin \
     TMPDIR=/var/tmp /bin/sh -ec '
       setup=$(mktemp)
       trap '\''rm -f "$setup"'\'' EXIT
       curl -fsSL https://download.crew.kiro.dev/cli.sh -o "$setup"
       sh "$setup" --version 0.14.3
     '
   ```

3. Select the installed engine and configure the runtime under that user's identity. Define this shell helper in the same administrative terminal for subsequent Crew commands.

   ```sh
   crew() {
     runuser -u kiro-crew -- env -i -C /var/lib/kiro-crew \
       HOME=/var/lib/kiro-crew USER=kiro-crew PATH=/var/lib/kiro-crew/.local/bin:/usr/bin:/bin \
       DO_NOT_TRACK=1 KIROCREW_TELEMETRY=0 /var/lib/kiro-crew/.local/bin/kirocrew "$@"
   }
   crew config set agent.sandbox strict
   crew config set agent.approval_mode interactive
   crew config set agent.kas_bundle true
   crew config set telemetry.enabled false
   crew config set dashboard.url https://kiro.qacey.com.au
   ```

4. Install the AppArmor profile and unit. The profile attaches to the **resolved interpreter path**. Before loading it, compare `readlink -e /var/lib/kiro-crew/.kiro/crew-venv/bin/python` with the profile and update the attachment if the managed interpreter patch version differs. The preflight must pass inside the service namespace with the enforced label and without host capabilities.

   ```sh
   src=infrastructure/kiro-crew
   install -m 0644 "$src/qacey-kirocrew.apparmor" /etc/apparmor.d/qacey-kirocrew
   apparmor_parser -r /etc/apparmor.d/qacey-kirocrew
   install -m 0644 "$src/kirocrew.service" /etc/systemd/system/
   install -D -m 0644 "$src/sandbox.conf" /etc/systemd/system/kirocrew.service.d/sandbox.conf
   systemctl daemon-reload
   systemctl enable --now kirocrew.service
   curl -fsS http://127.0.0.1:5476/api/ready
   ```

## Browser access

The published path is Cloudflare Access → Oracle HTTPS → WireGuard → home Traefik → Envoy → a Unix socket → Crew on loopback. Envoy verifies Cloudflare's signature, issuer, application audience, expiration and exact email before forwarding HTTP or WebSocket requests. The Crew browser session is a second credential. The verifier joins the existing `qacey-proxy` Docker network and publishes no host port.

1. In the Qacey Cloudflare account, create a reusable Allow policy that includes exactly the permitted email. Create a self-hosted Access application for `kiro.qacey.com.au`, attach only that policy, select the existing Google identity provider, and use a 12-hour session. Record its application audience and team hostname.
2. Create the private socket and stage the verifier. Run from the repository root.

   ```sh
   src=infrastructure/kiro-crew
   install -m 0644 "$src/kiro-ingress.socket" "$src/kiro-ingress.service" /etc/systemd/system/
   install -d -m 0700 /etc/kirocrew/ingress
   install -m 0644 "$src/compose.yaml" /etc/kirocrew/ingress/
   systemctl daemon-reload
   systemctl enable --now kiro-ingress.socket
   ```

   Create `/etc/kirocrew/ingress/.env` owned by root with mode 0600. Set the four variables below. Keep the actual identity and deployment values outside the repository.

   ```dotenv
   KIRO_SOCKET_GID=<numeric output of id -g kiro-crew>
   KIRO_ACCESS_TEAM=<team-name>.cloudflareaccess.com
   KIRO_ACCESS_AUD=<application-audience>
   KIRO_ALLOWED_EMAIL=<exact verified address from the Access policy>
   ```

   ```sh
   cd /etc/kirocrew/ingress
   docker compose config --quiet
   docker compose run --rm --no-deps -T verifier --mode validate
   docker compose up -d verifier
   ```

3. Check the Oracle origin directly with the Kiro hostname. A request without an Access assertion must receive **401**. Then add an **exact proxied A record** for `kiro` pointing to the same Oracle address as the wildcard. An unsigned public request to both `/` and `/api/sessions` should now receive **302** to the team Access login.
4. Sign in with the allowed Google account. For the first browser pairing, first complete Cloudflare login at the plain hostname. Crew also requires a short-lived browser pairing link. Its supported command is `kirocrew token --ttl 10m` from the gateway owner’s trusted terminal. This deployment uses a private PID namespace. A host-shell invocation failed the gateway identity check, and an automated invocation inside the namespace was refused by Crew’s owner check. First-browser pairing on this deployment still needs operator verification. Treat any generated link as a credential and open it only in the authenticated browser. Complete the separate business Kiro login and verify content-sharing preferences before connecting a startup repository.
5. To change the allowed identity, update both the Cloudflare policy and the root-only verifier environment. Recreate the verifier and revoke old Access sessions as appropriate. To close public access, stop the verifier from its Compose directory and remove the exact proxied DNS record. The native gateway continues to use loopback.
