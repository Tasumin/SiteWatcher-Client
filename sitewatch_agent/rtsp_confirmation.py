"""Schedule fresh probes without blocking monitoring workers."""
def confirmation_delay(device):
    if device.get("rtspConfirmationEnabled", True) is False:
        return None
    return max(60, int(device.get("rtspConfirmationDelaySeconds", 60)))

def direct_followup_delay(device, result):
    delay = confirmation_delay(device)
    checks = result.get("checks") or []
    failures = [c for c in checks if c.get("ok") is False and not c.get("skipped")]
    skipped = any(c.get("type") == "rtsp" and c.get("skipped") for c in checks)
    if delay is not None and ((failures and all(c.get("type") == "rtsp" for c in failures)) or (skipped and not failures)):
        return delay
    return None
