#!/usr/bin/env python3
"""Watchdog for radio.kureka.uk: a Hermes --no-agent job, run hourly.

Prints only when the site's state changes (up -> down, down -> up). Hermes
treats empty stdout as "nothing to deliver", so a healthy site sends nothing
and an outage sends one message, not one every hour.
"""
from __future__ import annotations

import sys
from pathlib import Path

# Hermes runs scripts without arguments from its own cwd; make the sibling module importable
sys.path.insert(0, str(Path(__file__).resolve().parent))
import radio_health  # noqa: E402

# Last state reported, so each transition alerts once. Outside scripts/ so it isn't mistaken for code.
STATE_FILE = Path.home() / ".hermes" / "radio_health.state"


def main() -> None:
    checks, state, verdict = radio_health.evaluate()
    if state == "pi_offline":
        return  # can't judge the site, and Telegram is unreachable anyway: stay silent, keep old state
    previous = STATE_FILE.read_text().strip() if STATE_FILE.exists() else "ok"  # first run: assume up
    if state == previous:
        return  # no change: silence
    STATE_FILE.write_text(state)
    if state == "down":
        print(f"🚨 radio.kureka.uk {verdict}")
        for c in checks:
            if not c.ok:
                print(f"- {c.name}: {c.detail}")
    else:
        print("✅ radio.kureka.uk recovered: all checks passing again")


if __name__ == "__main__":
    main()
