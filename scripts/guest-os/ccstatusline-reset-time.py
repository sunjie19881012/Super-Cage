#!/usr/bin/python3 -I
"""Print a rate-limit reset countdown for a ccstatusline widget."""
import json
import sys
import time


def countdown(payload, window, now):
    try:
        reset_at = payload["rate_limits"][window]["resets_at"]
        remaining = max(0, int(reset_at - now))
    except (KeyError, TypeError, ValueError, OverflowError):
        return ""
    days, remainder = divmod(remaining, 86400)
    hours, remainder = divmod(remainder, 3600)
    minutes = remainder // 60
    if days:
        return f"{days}d-{hours}h·{minutes:02d}m"
    if hours:
        return f"{hours}h·{minutes:02d}m"
    return f"{minutes}m"


if __name__ == "__main__":
    window = sys.argv[1] if len(sys.argv) > 1 else "five_hour"
    try:
        payload = json.load(sys.stdin)
    except ValueError:
        sys.exit(0)
    value = countdown(payload, window, time.time())
    if value:
        print(value)
