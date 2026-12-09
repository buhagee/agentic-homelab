"""Fail closed unless the running interpreter has the enrolled AppArmor and namespace."""
from pathlib import Path
from kiro_crew.sandbox_probe import _probe_unshare_via_spawn

label = Path("/proc/self/attr/current").read_text().strip()
result = _probe_unshare_via_spawn()
if label != "qacey-kirocrew (enforce)" or not result or not result[0]:
    raise SystemExit("Crew AppArmor or namespace probe failed")
