"""Authorization parsing for the Intervals MCP HTTP wrapper."""


def api_key_from_authorization(value: str) -> str | None:
    """Return a raw or Bearer API key, rejecting empty and ambiguous forms."""
    parts = value.split()
    if len(parts) == 1 and parts[0].lower() != "bearer":
        return parts[0]
    if len(parts) == 2 and parts[0].lower() == "bearer":
        return parts[1]
    return None
