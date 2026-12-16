#!/usr/bin/env python3
"""Check-only entry point for the daily cron.

    python3 scripts/self-improve/verify.py        # exit 0 = clean, 1 = issues

The cron should run this first; if it exits 1, run self_improve.py to
auto-fix the safe issues, then re-run this to confirm.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from self_improve import check_all, load_config, ROOT  # noqa: E402

if __name__ == "__main__":
    cfg = load_config(ROOT)
    issues, ctx = check_all(ROOT, cfg)
    print(f"Checked {len(ctx['pages'])} pages: {len(issues)} issue(s)")
    for i in issues[:30]:
        print(f"  {i}")
    if len(issues) > 30:
        print(f"  …and {len(issues) - 30} more")
    sys.exit(0 if not issues else 1)
