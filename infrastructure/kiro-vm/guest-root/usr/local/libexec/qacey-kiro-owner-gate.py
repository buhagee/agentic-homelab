"""Call the pinned service owner's two-phase Crew idle gate as kiro-agent."""
import os
import pwd
import sys


def main(action):
    if os.geteuid() != pwd.getpwnam("kiro-agent").pw_uid:
        return 75
    from kiro_crew.cli_restart_idle import _ask_gate
    if action == "release":
        _ask_gate(5476, service_only=True, release=True)
        return 0
    verdict = _ask_gate(5476, service_only=True, commit=(action == "commit"))
    return 0 if (verdict.state == "idle" and verdict.service_managed
                 and verdict.turns == 0 and verdict.background == 0) else 75


if __name__ == "__main__":
    if sys.argv[1:] not in (["read"], ["commit"], ["release"]):
        sys.exit(75)
    try:
        sys.exit(main(sys.argv[1]))
    except Exception:
        # No holder names, session output, internal response or secret in logs.
        sys.exit(75)
