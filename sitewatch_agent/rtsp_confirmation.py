"""Schedule a fresh probe only when the server requests confirmation."""
def confirmation_delay(device):
    if device.get("rtspConfirmationEnabled", True) is False:
        return None
    return max(60, int(device.get("rtspConfirmationDelaySeconds", 60)))
