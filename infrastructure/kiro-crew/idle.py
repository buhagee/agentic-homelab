"""Use the installed gateway's owner-verified idle/admission protocol, without credentials in output."""
import sys
from kiro_crew.cli_restart_idle import _ask_gate

PORT = 5476


def idle(commit=False):
    result = _ask_gate(PORT, service_only=True, commit=commit)
    return result.state == "idle" and result.service_managed


if __name__ == "__main__":
    if sys.argv[1:] == ["release"]:
        _ask_gate(PORT, release=True)
    elif not (idle() and idle(commit=True)):
        sys.exit(75)
