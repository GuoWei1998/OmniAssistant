def lookup(key):
    return {"label": {"ok": "Ready", "wait": "Waiting"}.get(key, "unknown")}
