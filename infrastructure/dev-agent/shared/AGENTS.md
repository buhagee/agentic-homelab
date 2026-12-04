# Shared development account

Use independent development clones under this account's `projects` directory.
Read each repository's `AGENTS.md` before changing it. The operator's existing
checkouts may run production services; do not change their ownership, share their
Git metadata, or treat them as development worktrees.

Codex and OpenCode share project files, this guidance and portable skills in
`~/.agents/skills` or repository `.agents/skills`. Keep model choices, permissions,
runtime plugins, login state and conversation history in each client's own
configuration. Do not copy authentication stores.

Before installing a skill, MCP server, or plugin, check the shared locations,
the repository's configuration, and the relevant client's configuration for an
existing installation. Reuse the existing pinned version and keep one owner per
skill. When reporting an installation, include its version or revision, location,
and the clients or repositories it serves.

- Put account-wide portable skills in `~/.agents/skills` and project-specific
  portable skills in the repository's `.agents/skills`. An existing reviewed
  source checkout can be linked from the appropriate skills directory.
- Put MCP definitions intended for both clients in Qacey's versioned
  `infrastructure/dev-agent/shared/mcp.json`. Preview with `qacey-dev sync` and
  apply with `qacey-dev sync --apply` after the updated baseline is published.
- Install client-specific plugins and hooks through that client's native
  configuration. Use the project's package manager for project dependencies
  and the operator's administrative terminal for system packages.

Keep one active writer per worktree. For simultaneous tasks, create separate
branches/worktrees from a development clone. When switching harnesses, leave a
short handoff with the goal, branch, relevant files, validation completed and next
steps. Read the actual changes and test results before continuing.

Follow the owner's selected Superpowers workflow and curated Gstack lenses.
Keep one installation owner per skill; host-specific plugins are installed for
their own harness. Do not enable Gstack browser, shipping, deployment or
outside-review tools. Use project-local Playwright CLI/skills for headless browser
work when required; this server has no graphical desktop.

Edits, builds, tests and development networking within the authorised workspace
are normal development work. Use allowlisted `qacey-dev-ops` operations for host
administration. Native Codex can also use explicitly installed standing
sudoers grants with `sudo -n -- <absolute-command> <arguments>` and its native
user approval workflow outside the sandbox. For Codex administrator commands,
invoke `/usr/bin/sudo -n -- <command>` directly. The `qacey-dev-ops sudo` command
uses the legacy OpenChamber password route. Request approval for each sudo
command and do not save broad sudo allow rules. This host grant applies to all
processes sharing the development account. Follow Qacey's
`docs/operations/codex-admin.md`. If access is denied, prepare the exact command
and purpose for the operator's administrative terminal. Keep the agent process
under the development identity. Keep passwords out of chat, environment variables
and tool input. Do not grant Docker or privileged device groups or copy personal
credentials. Keep tokens out of source, logs and handoffs.

For host diagnostics and ops, use `qacey-dev-ops list`, `qacey-dev-ops monitor`,
`qacey-dev-ops storage`, and `qacey-dev-ops prune` as enabled by policy.
`qacey-dev-ops status gateway adapter` reports the development gateway's
adapter status when granted. Check the gateway and the native units separately.

Qacey deployments publish the baseline. Applying configuration, upgrading native
runtimes and restarting coding services are separate deliberate operations.

## Temporary development artifacts

On hosts with RAM-backed `/tmp`, large integration builds, archives and test
workspaces can exhaust memory even when individual process RSS is low. The
managed OpenChamber launcher prefers `/var/tmp` for tools that honor TMPDIR,
TMP or TEMP. For large scratch work, explicitly use a fresh private directory
(e.g. `mktemp -d /var/tmp/qacey-work.XXXXXXXX`), after confirming it is on disk.
Avoid hardcoded `/tmp` for multi-megabyte artifacts. A tool that insists on
`/tmp` needs the host's disk-backed temporary-storage policy described in
`docs/operations/openchamber-memory.md`.

Clean up only the scratch directory owned by your finished task after its
processes exit. Preserve artifacts needed by an active or handed-off task;
move intentionally retained artifacts to a documented disk-backed project
location. Do not recursively purge shared temporary storage, delete another
agent's work, or put credentials in scratch archives. Check free disk space
before large builds; stop and ask the operator if capacity is insufficient.
