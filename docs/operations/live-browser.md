# Watch and control a Qacey development browser

Use a private SSH login to the development account and a checkout of Qacey Platform. The launcher runs a virtual TigerVNC display and a project-local Playwright prompt in the foreground. Run it inside a dedicated tmux session if the SSH connection may drop. Each invocation starts its own display, viewer socket and temporary browser profile.

## Prepare the host and project

On Ubuntu the operator can preview the display packages with `apt-get -s install --no-install-recommends tigervnc-standalone-server` and install them from the administrative terminal. Use an existing project with Node and its pinned Playwright dependency. Run the project's Playwright CLI with `install chromium` for a headed build. Hosts where AppArmor restricts Chromium user namespaces can use administrator-installed Google Chrome stable and the distro's matching sandbox profile with `--channel chrome`. The launcher enables Chromium sandboxing for either selection. Install a TigerVNC viewer on the laptop. SSH must permit forwarding to a remote Unix socket.

## Start and watch

From the Qacey checkout, run the following, substituting your project path.

```sh
infrastructure/dev-agent/live-browser start ~/projects/PROJECT
```

Wait for the browser prompt. On the laptop, use your existing private SSH alias for the development account and the exact viewer socket path printed by the launcher.

```sh
ssh -N -o ExitOnForwardFailure=yes -L 127.0.0.1:5907:/PRINTED/PATH/viewer.sock HOME-SERVER
```

Connect TigerVNC Viewer to `127.0.0.1::5907`. Choose a free laptop port if running two sessions. The server accepts viewer connections on an owner-only Unix socket. Processes sharing the development identity can access that session.

At the browser prompt Codex can use Playwright directly, for example `await page.goto('http://127.0.0.1:3000')`. To hand over, finish the current command and wait at the prompt. The operator can click or type in the viewer. Resume after the operator signals they are done. If they open a new tab, list it with `page.context().pages()`. The viewer can disconnect and reconnect to the same running session.

## Status and shutdown

From another terminal, run `infrastructure/dev-agent/live-browser status /PRINTED/SESSION` or `infrastructure/dev-agent/live-browser stop /PRINTED/SESSION`. At the browser prompt, `.exit` closes it gracefully. The launcher removes the session directory after its children exit. Close the laptop SSH tunnel separately. After an unclean machine shutdown, verify processes have exited before removing a leftover session directory.

The initial entry point is direct SSH. Verify the viewer and Playwright prompt independently from managed tmux and OpenChamber before enabling those entry points. Their services use private temporary directories. Installation and upgrades are operator actions. Publication of this checkout does not start a browser.

## Watch through Qacey login

Open **Watch browser** at `https://YOUR-QACEY-DEVELOPMENT-HOST/watch-browser`. The gateway applies its existing OIDC email allowlist to the viewer and its WebSocket. Everyone on that allowlist can interact with the explicitly shared display. One shared session is available at a time. Other sessions keep their private SSH viewer.

Install the distro packages `novnc` and `websockify` on the host. Substitute the installation's development account for `@USER@` in `infrastructure/dev-agent/web/watch-browser.tmpfiles.in`, install it as root at `/etc/tmpfiles.d/qacey-watch-browser.conf`, and run `systemd-tmpfiles --create /etc/tmpfiles.d/qacey-watch-browser.conf`. This prepares the private bridge directory and publishes the distribution's viewer assets into the adapter's existing read-only mount. Refresh the root-owned asset copy after noVNC upgrades. Deploy the gateway template through Qacey's usual release process.

Start the session inside a dedicated tmux terminal with `infrastructure/dev-agent/live-browser start ~/projects/PROJECT --channel chrome --watch`. The same link works for subsequent shared sessions. Exit the browser prompt to end sharing, or use the existing stop command. A viewer can reconnect through the link after a gateway or session timeout.
