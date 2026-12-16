# Self-improvement system — verifieddocuments.shop

A daily, scripted health check for the whole site that **fixes safe issues
by itself** and holds everything else for a human/agent decision. No live
browser needed — it reads the local files (the same files the Worker
deploys from GitHub).

## Files

| File | What it is |
|---|---|
| `config.yaml` | Site settings (domain, repo, Telegram, brand list, safe-fix allow-list). Copy this folder to another site and edit this file only. |
| `self_improve.py` | The runner: all checks + all safe fixes + dated log. |
| `verify.py` | Check-only entry point for the cron (exit 0 = clean, 1 = issues). |
| `logs/YYYY-MM-DD.md` | One log per run: issues found, fixed, held, still failing. |

## Daily cron (what the parent agent should schedule)

```bash
cd ~/workspace/bluekyc-site
python3 scripts/self-improve/verify.py || \
  python3 scripts/self-improve/self_improve.py
python3 scripts/self-improve/verify.py   # confirm clean, or report HELD items
```

Then: if the run changed files, push them (GitHub snapshot push, only the
changed paths) and let the Worker auto-deploy. If the log has HELD items,
the parent agent triages them — they are never auto-fixed.

Suggested schedule: **daily ~09:00 PKT**, after the daily blog run, so a
fresh post is checked the same day it goes live.

## Checks (all scripted)

Titles ≤60 · metas 120–155 · exactly 1 H1 · duplicate & near-duplicate
titles/metas/H1s · JSON-LD parses + price = visible price · canonical =
og:url · og:image + twitter card present · favicon + logo present ·
Telegram `t.me/zvccshop1` on every page · 0 brand names (word-boundary) ·
0 broken internal links · every product ≥3 inbound links · sitemap URLs =
HTML files + lastmod current · robots.txt valid · `_headers` (HSTS) present ·
IndexNow key file present · product images exist + unique hashes · CSS
classes used are defined · mobile breakpoint + tap-target sizing present ·
product count matches config.

Not checkable from here (noted in each log): Search Console status, live
rendering, IndexNow submission — those need a browser and stay manual.

## Safe auto-fixes (only these — see `config.yaml: safe_fixes`)

Trim over-long titles/metas · rebuild a duplicate/near-duplicate title from
its (unique) H1 · add a missing og:image / twitter card / favicon link ·
align a JSON-LD price to the visible price · fix "account account" grammar ·
add a missing image alt (from the page H1) · replace a broken link with its
closest existing slug (≥0.8 similarity) · refresh sitemap lastmod to today ·
add a missing skip link / `<main id="main">` / nav aria-label · add pages
missing from the sitemap (with today's lastmod).

## NEVER auto-fixed — goes to HOLD

Prices · product names · slugs · product copy meaning · Telegram handle ·
DNS · Search Console · brand-name rewords (needs judgement) · image
regeneration · CSS additions · thin/duplicate copy rewrites · anything that
would invent reviews, ratings, guarantees, refund promises, delivery times
or prices. A HOLD item is listed in the log with its page and detail, and
the cron reports it — it is never silently "fixed".

## Reuse on the 50 sites

Copy `scripts/self-improve/` into the next repo, edit `config.yaml`
(name, domain, repo, expected product count, brand list, IndexNow key
file name) and run. The checks are domain-agnostic; only the config
changes.
