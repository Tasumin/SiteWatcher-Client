"""Schedule a fresh probe only when the server requests confirmation."""
def confirmation_delay(device, server_delay=None):
    # The current result response is authoritative even if local config is stale.
    if server_delay is None and device.get("rtspConfirmationEnabled", True) is False:
        return None
    value = server_delay if server_delay is not None else device.get("rtspConfirmationDelaySeconds", 60)
    try:
        return max(5, min(600, int(value)))
    except (TypeError, ValueError):
        return 60
