"""Carry over only the outgoing collector's KST usage, never an API key."""
import json
import os
from datetime import date
from pathlib import Path
from server.client import atomic_json

def seed(path, handoff):
    stamp, raw = handoff.split(":")
    day = date.fromisoformat(stamp)
    if day.isoformat() != stamp or not raw.isdecimal():
        raise ValueError("Expected YYYY-MM-DD:calls")
    if path.exists():
        old = json.loads(path.read_text())
        if old["date"] > stamp or (old["date"] == stamp and old["calls"] >= int(raw)):
            return
    atomic_json(path, {"date": stamp, "calls": int(raw)})

if __name__ == "__main__":
    seed(Path(".cache/evchargingstation/budget.json"), os.environ["HANDOFF"])
