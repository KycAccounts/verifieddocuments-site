#!/usr/bin/env python3
"""verifieddocuments.shop self-improvement system — daily check + safe auto-fix.

Runs every check in CHECKS, applies only the SAFE fixes listed in
config.yaml, re-runs the checks, and writes a dated log to
scripts/self-improve/logs/YYYY-MM-DD.md.

Usage (from the repo root):
    python3 scripts/self-improve/self_improve.py            # full run: check + fix + re-check
    python3 scripts/self-improve/self_improve.py --check-only
    python3 scripts/self-improve/self_improve.py --root /path/to/site
    python3 scripts/self-improve/self_improve.py --date 2026-11-25   # log under that date

NEVER auto-fixed (goes to HOLD): prices, product names, slugs, product copy
meaning, Telegram handle, DNS, Search Console, brand-name rewords, image
regeneration, CSS additions, and anything that would invent reviews, ratings,
guarantees, refund promises, delivery times or prices.

Exit code: 0 when the final check pass has no FAILs, 1 when FAILs remain
(fixed or held), 2 on a runner error. A daily cron should alert on 1.
"""
from __future__ import annotations

import argparse
import difflib
import hashlib
import html
import json
import re
import sys
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

# ---------------------------------------------------------------- config
DEFAULT_CONFIG = {
    "site": {"name": "Blue KYC Hub", "domain": "verifieddocuments.shop",
             "base_url": "https://verifieddocuments.shop", "repo_owner": "KycAccounts",
             "repo_name": "bluekyc-static", "branch": "main"},
    "content": {"telegram_handle": "@zvccshop1",
                "telegram_url": "https://t.me/zvccshop1",
                "expected_products": 100, "expected_categories": 6,
                "shared_og_image": "/images/og-image.svg",
                "logo_path": "/logo.svg", "favicon_path": "/favicon.svg",
                "indexnow_key_file": ""},
    "limits": {"title_max": 60, "meta_min": 120, "meta_max": 155,
               "near_dup_token_diff": 2, "min_inbound_links_per_product": 3,
               "min_about_words": 60},
    # Brand exception 17 Dec 2026: exchange names allowed (owner order)
    "brands": ["PayPal", "Stripe", "Wise", "Payoneer", "Chase", "Barclays",
               "Revolut", "Mercury"],
    "forbidden_claims": ["5-star", "testimonial", "customer review",
                         "guarantee", "refund", "money back"],
    "safe_fixes": ["trim_title", "trim_meta", "dedupe_title_from_h1",
                   "add_missing_og_image", "add_missing_twitter_card",
                   "add_missing_favicon_link", "fix_jsonld_price_to_visible",
                   "fix_account_account_grammar", "fix_missing_alt",
                   "fix_broken_link_close_match", "refresh_sitemap_lastmod",
                   "add_skip_link", "add_main_id", "add_nav_aria_label"],
}


def load_config(root: Path) -> dict:
    """Tiny YAML reader for our flat config (stdlib only, no PyYAML)."""
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))  # deep copy
    path = root / "scripts" / "self-improve" / "config.yaml"
    if not path.exists():
        return cfg
    section = None
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.rstrip()
        if not line or line.lstrip().startswith("#"):
            continue
        if not line.startswith((" ", "\t")) and line.endswith(":"):
            section = line[:-1].strip()
            continue
        m = re.match(r"\s+(\S+):\s*(.*)$", line)
        if not m:
            continue
        key, val = m.group(1), m.group(2).strip().strip('"').strip("'")
        val = val.split("#", 1)[0].strip().strip('"').strip("'")
        if section in ("site", "content", "limits"):
            target = cfg[section]
            if val.isdigit():
                target[key] = int(val)
            else:
                target[key] = val
        elif section == "brands" and key == "-":
            if val not in cfg["brands"]:
                cfg["brands"].append(val)
        elif section == "forbidden_claims" and key == "-":
            if val not in cfg["forbidden_claims"]:
                cfg["forbidden_claims"].append(val)
    return cfg


# ---------------------------------------------------------------- model
class Issue:
    def __init__(self, check: str, severity: str, page: str, detail: str,
                 fixable: bool = False, fix: str = ""):
        self.check, self.severity, self.page, self.detail = check, severity, page, detail
        self.fixable, self.fix = fixable, fix

    def __str__(self) -> str:
        return f"[{self.severity}] {self.check} — {self.page}: {self.detail}"


def norm_text(s: str) -> str:
    return html.unescape(s or "").strip()


def tokens(s: str) -> set:
    return set(re.findall(r"[a-z0-9]+", (s or "").lower()))


def token_diff(a: str, b: str) -> int:
    return len(tokens(a) ^ tokens(b))


def page_url(root: Path, path: Path) -> str:
    rel = path.relative_to(root).as_posix()
    if rel == "index.html":
        return "/"
    return "/" + rel[: -len("index.html")]


def page_path_from_url(root: Path, url: str) -> Path | None:
    """Resolve a site-internal URL to a local file, or None if it has no file."""
    if not url or url.startswith(("http://", "https://", "//", "mailto:", "tel:",
                                  "javascript:", "#")):
        return None
    u = url.split("#", 1)[0].split("?", 1)[0]
    if not u.startswith("/"):
        return None
    if u == "/":
        return root / "index.html"
    p = root / u.lstrip("/")
    if p.is_dir():
        return p / "index.html"
    if p.suffix == ".html" or p.suffix == "":
        return p if p.suffix else p.with_suffix(".html")
    return p


# ---------------------------------------------------------------- parsing
TITLE_RE = re.compile(r"<title>(.*?)</title>", re.S | re.I)
META_RE = re.compile(
    r'<meta\s+[^>]*name=["\']description["\'][^>]*content=["\'](.*?)["\']', re.S | re.I)
META_RE2 = re.compile(
    r'<meta\s+[^>]*content=["\'](.*?)["\'][^>]*name=["\']description["\']', re.S | re.I)
CANON_RE = re.compile(r'<link\s+[^>]*rel=["\']canonical["\'][^>]*href=["\'](.*?)["\']', re.S | re.I)
OG_RE = re.compile(r'<meta\s+[^>]*property=["\']og:([^"\']+)["\'][^>]*content=["\'](.*?)["\']', re.S | re.I)
TW_RE = re.compile(r'<meta\s+[^>]*name=["\']twitter:([^"\']+)["\'][^>]*content=["\'](.*?)["\']', re.S | re.I)
H1_RE = re.compile(r"<h1[^>]*>(.*?)</h1>", re.S | re.I)
JSONLD_RE = re.compile(
    r'<script\s+type=["\']application/ld\+json["\']>(.*?)</script>', re.S | re.I)
IMG_RE = re.compile(r"<img\b[^>]*>", re.S | re.I)
A_RE = re.compile(r'<a\b[^>]*href=["\'](.*?)["\'][^>]*>', re.S | re.I)
PRICE_RE = re.compile(r'<span class="price">\$([\d,]+)</span>')


def parse_page(path: Path) -> dict:
    text = path.read_text(encoding="utf-8", errors="replace")
    m = TITLE_RE.search(text)
    title = norm_text(m.group(1)) if m else ""
    m = META_RE.search(text) or META_RE2.search(text)
    meta = norm_text(m.group(1)) if m else ""
    m = CANON_RE.search(text)
    canonical = m.group(1).strip() if m else ""
    og = {k.lower(): norm_text(v) for k, v in OG_RE.findall(text)}
    tw = {k.lower(): norm_text(v) for k, v in TW_RE.findall(text)}
    h1s = [norm_text(re.sub(r"<[^>]+>", "", h)) for h in H1_RE.findall(text)]
    ld = []
    for raw in JSONLD_RE.findall(text):
        try:
            ld.append(json.loads(raw))  # script content is raw text; unescaping &quot; breaks JSON
        except Exception:
            ld.append(None)  # unparseable block — flagged by the check
    return {"path": path, "text": text, "title": title, "meta": meta,
            "canonical": canonical, "og": og, "twitter": tw, "h1s": h1s,
            "jsonld": ld, "imgs": IMG_RE.findall(text),
            "links": A_RE.findall(text)}


# ---------------------------------------------------------------- checks
def collect_pages(root: Path) -> list[Path]:
    # GSC verification file (google*.html at the site root) is a plain-text
    # token, not a page — it must never be checked as one (auto-fixes would
    # inject HTML into it and corrupt Search Console verification).
    pages = sorted(p for p in root.rglob("*.html")
                   if ".git" not in p.parts and "scripts" not in p.parts
                   and not (p.parent == root and p.name.startswith("google"))
                   and not (p.parent == root and p.name == "404.html"))  # error page, not indexable
    return pages


def check_all(root: Path, cfg: dict) -> tuple[list[Issue], dict]:
    """Run every check. Returns (issues, context) — context is reused by fixes."""
    issues: list[Issue] = []
    lim, content = cfg["limits"], cfg["content"]
    base = cfg["site"]["base_url"].rstrip("/")
    pages = collect_pages(root)
    parsed = {p: parse_page(p) for p in pages}
    products = [p for p in pages if len(p.relative_to(root).parts) == 3
                and p.relative_to(root).parts[0] == "products"]
    brand_re = re.compile(r"\b(" + "|".join(re.escape(b) for b in cfg["brands"]) + r")\b",
                          re.I)
    claim_re = re.compile("|".join(re.escape(c) for c in cfg["forbidden_claims"]), re.I)

    # -- per-page checks -------------------------------------------------
    for p in pages:
        d, url = parsed[p], page_url(root, p)
        if not d["title"]:
            issues.append(Issue("title", "FAIL", url, "missing <title>", False))
        elif len(d["title"]) > lim["title_max"]:
            issues.append(Issue("title", "FAIL", url,
                                f"{len(d['title'])} chars (> {lim['title_max']})",
                                True, "trim_title"))
        if not d["meta"]:
            issues.append(Issue("meta", "FAIL", url, "missing meta description", False))
        elif not (lim["meta_min"] <= len(d["meta"]) <= lim["meta_max"]):
            issues.append(Issue("meta", "FAIL", url,
                                f"{len(d['meta'])} chars (want {lim['meta_min']}-{lim['meta_max']})",
                                len(d["meta"]) > lim["meta_max"], "trim_meta"))
        if len(d["h1s"]) != 1:
            issues.append(Issue("h1", "FAIL", url, f"{len(d['h1s'])} <h1> tags (want 1)", False))
        if d["canonical"] and d["og"].get("url") and d["canonical"] != d["og"]["url"]:
            issues.append(Issue("canonical", "FAIL", url,
                                f"canonical {d['canonical']} != og:url {d['og']['url']}", False))
        if not d["canonical"]:
            issues.append(Issue("canonical", "FAIL", url, "missing canonical", False))
        if not d["og"].get("image"):
            issues.append(Issue("og_image", "FAIL", url, "missing og:image",
                                True, "add_missing_og_image"))
        if not d["twitter"].get("card") or not d["twitter"].get("image"):
            issues.append(Issue("twitter_card", "FAIL", url,
                                "missing twitter:card or twitter:image",
                                True, "add_missing_twitter_card"))
        if "favicon.svg" not in d["text"]:
            issues.append(Issue("favicon", "FAIL", url, "no favicon link",
                                True, "add_missing_favicon_link"))
        if "/logo.svg" not in d["text"]:
            issues.append(Issue("logo", "FAIL", url, "no logo in header", False))
        if content["telegram_url"] not in d["text"]:
            issues.append(Issue("telegram", "FAIL", url,
                                f"no {content['telegram_url']} link", False))
        if "skip-link" not in d["text"]:
            issues.append(Issue("a11y_skip_link", "FAIL", url, "no skip link",
                                True, "add_skip_link"))
        if '<main id="main">' not in d["text"]:
            issues.append(Issue("a11y_main_id", "FAIL", url, 'no <main id="main">',
                                True, "add_main_id"))
        if "<nav" in d["text"] and 'aria-label' not in d["text"].split("</nav>")[0]:
            issues.append(Issue("a11y_nav_aria", "FAIL", url, "nav has no aria-label",
                                True, "add_nav_aria_label"))
        if None in d["jsonld"]:
            issues.append(Issue("jsonld", "FAIL", url, "unparseable JSON-LD block", False))
        if re.search(r"\baccount accounts?\b", d["text"], re.I):
            issues.append(Issue("grammar", "FAIL", url, '"account account(s)" in copy',
                                True, "fix_account_account_grammar"))
        for b in brand_re.findall(d["text"]):
            issues.append(Issue("brand_names", "FAIL", url,
                                f"brand name present: {b} (needs reword)", False))
            break
        if claim_re.search(d["text"]):
            issues.append(Issue("forbidden_claims", "FAIL", url,
                                "invented-claim wording present", False))
        for img in d["imgs"]:
            if 'alt=' not in img:
                issues.append(Issue("img_alt", "FAIL", url, f"img without alt: {img[:80]}",
                                    True, "fix_missing_alt"))
        # product pages: JSON-LD price must equal the visible price
        if p in products:
            pm = PRICE_RE.search(d["text"])
            visible = pm.group(1).replace(",", "") if pm else None
            for block in d["jsonld"]:
                if isinstance(block, dict) and block.get("@type") == "Product":
                    jp = str(block.get("offers", {}).get("price", ""))
                    if visible and jp.replace(",", "") != visible:
                        issues.append(Issue("jsonld_price", "FAIL", url,
                                            f"JSON-LD price {jp} != visible ${visible}",
                                            True, "fix_jsonld_price_to_visible"))

    # -- duplicate / near-duplicate titles, metas, H1s -------------------
    for field in ("title", "meta", "h1s"):
        seen: dict[str, list[str]] = defaultdict(list)
        for p in pages:
            d = parsed[p]
            val = d["h1s"][0] if field == "h1s" and d["h1s"] else d[field]
            if val:
                seen[val].append(page_url(root, p))
        for val, urls in seen.items():
            if len(urls) > 1:
                issues.append(Issue(f"dup_{field}", "FAIL", urls[0],
                                    f"exact duplicate {field} on {len(urls)} pages: "
                                    + ", ".join(urls[:4]),
                                    field == "title", "dedupe_title_from_h1"))
    titles = [(page_url(root, p), parsed[p]["title"]) for p in pages
              if parsed[p]["title"] and len(p.relative_to(root).parts) == 3
              and p.relative_to(root).parts[0] == "products"]
    for i, (u1, t1) in enumerate(titles):
        for u2, t2 in titles[i + 1:]:
            if t1 != t2 and token_diff(t1, t2) <= lim["near_dup_token_diff"]:
                issues.append(Issue("near_dup_title", "FAIL", u1,
                                    f"near-duplicate of {u2} (diff {token_diff(t1, t2)} tokens)",
                                    True, "dedupe_title_from_h1"))
                break

    # -- broken internal links + inbound links ---------------------------
    page_set = {page_url(root, p) for p in pages}
    file_set = {p for p in pages}
    inbound: Counter = Counter()
    for p in pages:
        for href in parsed[p]["links"]:
            if href.startswith(("http://", "https://", "//", "mailto:", "tel:",
                                "javascript:")) or href.startswith("#"):
                continue
            target = page_path_from_url(root, href)
            if target is None or target not in file_set:
                # allow known non-HTML site files (sitemap, robots, assets, key files)
                if (root / href.lstrip("/")).exists():
                    continue
                issues.append(Issue("broken_link", "FAIL", page_url(root, p),
                                    f"internal link to missing page: {href}",
                                    True, "fix_broken_link_close_match"))
            else:
                inbound[page_url(root, target)] += 1
    for p in products:
        u = page_url(root, p)
        if inbound[u] < lim["min_inbound_links_per_product"]:
            issues.append(Issue("inbound_links", "FAIL", u,
                                f"only {inbound[u]} inbound links "
                                f"(want >= {lim['min_inbound_links_per_product']})", False))

    # -- sitemap / robots / headers / key files --------------------------
    sm = root / "sitemap.xml"
    if not sm.exists():
        issues.append(Issue("sitemap", "FAIL", "/", "sitemap.xml missing", False))
    else:
        try:
            tree = ET.parse(sm)
            ns = {"s": "http://www.sitemaps.org/schemas/sitemap/0.9"}
            locs = [e.text for e in tree.getroot().findall("s:url/s:loc", ns)]
            lastmods = [e.text for e in tree.getroot().findall("s:url/s:lastmod", ns)]
            expected = {base + page_url(root, p) for p in pages}
            missing = expected - set(locs)
            extra = set(locs) - expected
            if missing:
                issues.append(Issue("sitemap", "FAIL", "/sitemap.xml",
                                    f"{len(missing)} pages missing from sitemap",
                                    True, "add_missing_sitemap_urls"))
            if extra:
                issues.append(Issue("sitemap", "FAIL", "/sitemap.xml",
                                    f"{len(extra)} sitemap URLs have no page", False))
            today = date.today().isoformat()
            if lastmods and any(lm != today for lm in lastmods):
                issues.append(Issue("sitemap_lastmod", "FAIL", "/sitemap.xml",
                                    f"lastmod not today ({today})",
                                    True, "refresh_sitemap_lastmod"))
        except ET.ParseError as e:
            issues.append(Issue("sitemap", "FAIL", "/sitemap.xml", f"unparseable: {e}", False))
    rb = root / "robots.txt"
    if not rb.exists() or "Sitemap:" not in rb.read_text(errors="replace"):
        issues.append(Issue("robots", "FAIL", "/robots.txt", "missing or no Sitemap line", False))
    hd = root / "_headers"
    if not hd.exists():
        issues.append(Issue("headers", "FAIL", "/_headers", "_headers missing", False))
    elif "Strict-Transport-Security" not in hd.read_text(errors="replace"):
        issues.append(Issue("headers", "FAIL", "/_headers", "no HSTS in _headers", False))
    key = content.get("indexnow_key_file", "")
    if key and not (root / key).exists():
        issues.append(Issue("indexnow_key", "FAIL", f"/{key}", "IndexNow key file missing", False))
    if not (root / "favicon.svg").exists():
        issues.append(Issue("favicon_file", "FAIL", "/favicon.svg", "favicon.svg missing", False))
    if not (root / "logo.svg").exists():
        issues.append(Issue("logo_file", "FAIL", "/logo.svg", "logo.svg missing", False))

    # -- images: exist, unique hashes ------------------------------------
    img_dir = root / "images" / "products"
    if img_dir.exists():
        hashes: dict[str, list[str]] = defaultdict(list)
        for f in sorted(img_dir.glob("*.svg")):
            hashes[hashlib.sha256(f.read_bytes()).hexdigest()].append(f.name)
        for h, names in hashes.items():
            if len(names) > 1:
                issues.append(Issue("img_unique", "FAIL", "/images/products/",
                                    f"duplicate image hash: {', '.join(names[:4])}", False))
        for p in products:
            slug = p.relative_to(root).parts[1]
            if not (img_dir / f"{slug}.svg").exists():
                issues.append(Issue("img_missing", "FAIL", page_url(root, p),
                                    f"no product image images/products/{slug}.svg", False))

    # -- CSS: every class used must be defined ---------------------------
    css = root / "styles.css"
    if not css.exists():
        issues.append(Issue("css", "FAIL", "/styles.css", "styles.css missing", False))
    else:
        defined = set(re.findall(r"\.([a-zA-Z][\w-]*)", css.read_text(errors="replace")))
        used: Counter = Counter()
        for p in pages:
            for cls in re.findall(r'class="([^"]+)"', parsed[p]["text"]):
                used.update(cls.split())
        for cls in sorted(set(used) - defined):
            issues.append(Issue("css_class", "FAIL", "/styles.css",
                                f'class "{cls}" used but not defined in styles.css', False))

    # -- mobile nav / tap targets (CSS heuristics) ------------------------
    if css.exists():
        ctext = css.read_text(errors="replace")
        if "@media" not in ctext or "640px" not in ctext:
            issues.append(Issue("mobile_nav", "FAIL", "/styles.css",
                                "no mobile breakpoint in CSS", False))
        if "min-height" not in ctext and "padding" not in ctext:
            issues.append(Issue("tap_targets", "FAIL", "/styles.css",
                                "no tap-target sizing in CSS", False))

    # -- product count ----------------------------------------------------
    if len(products) != content["expected_products"]:
        issues.append(Issue("product_count", "FAIL", "/products/",
                            f"{len(products)} product pages "
                            f"(expected {content['expected_products']})", False))

    ctx = {"pages": pages, "parsed": parsed, "products": products,
           "base": base, "today": date.today().isoformat()}
    return issues, ctx


# ---------------------------------------------------------------- fixes
def _trim_to_words(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    cut = text[:limit].rsplit(" ", 1)[0]
    return cut.rstrip(" ,;:-")


def _set_tag_content(text: str, tag: str, new: str) -> str:
    return re.sub(rf"(<{tag}>).*?(</{tag}>)",
                  lambda m: m.group(1) + html.escape(new) + m.group(2),
                  text, count=1, flags=re.S | re.I)


def _set_meta_content(text: str, new: str) -> str:
    return re.sub(r'(<meta\s+[^>]*name=["\']description["\'][^>]*content=["\'])(.*?)["\']',
                  lambda m: m.group(1) + html.escape(new, quote=True) + "'",
                  text, count=1, flags=re.S | re.I)


def apply_fixes(root: Path, cfg: dict, issues: list[Issue], ctx: dict) -> tuple[int, list[str]]:
    """Apply only SAFE fixes. Returns (files_changed, log_lines).

    Each fix is idempotent and never touches prices, slugs, product names
    or the meaning of copy. Anything it cannot fix safely is left alone.
    """
    fixed, changed_files = 0, set()
    lim, content = cfg["limits"], cfg["content"]
    base = ctx["base"]
    parsed, pages = ctx["parsed"], ctx["pages"]
    allowed = set(cfg.get("safe_fixes", []))
    by_page: dict[Path, list[Issue]] = defaultdict(list)
    for iss in issues:
        if iss.fixable and iss.fix in allowed:
            by_page[_page_for_issue(root, iss, pages)].append(iss)

    for path, iss_list in by_page.items():
        if path is None or not path.exists():
            continue
        text = path.read_text(encoding="utf-8")
        orig = text
        d = parsed.get(path) or parse_page(path)
        for iss in iss_list:
            if iss.fix == "trim_title" and len(d["title"]) > lim["title_max"]:
                new = _trim_to_words(d["title"], lim["title_max"])
                text = _set_tag_content(text, "title", new)
                # keep og:title / twitter:title in sync with the page title
                text = re.sub(r'(<meta\s+[^>]*property=["\']og:title["\'][^>]*content=["\'])(.*?)["\']',
                              lambda m: m.group(1) + html.escape(new, quote=True) + "'",
                              text, count=1, flags=re.S | re.I)
                d["title"] = new
                fixed += 1
            elif iss.fix == "trim_meta" and len(d["meta"]) > lim["meta_max"]:
                new = _trim_to_words(d["meta"], lim["meta_max"])
                text = _set_meta_content(text, new)
                d["meta"] = new
                fixed += 1
            elif iss.fix == "dedupe_title_from_h1" and d["h1s"]:
                # Rebuild the title from the (unique) H1 — never invents wording.
                h1 = d["h1s"][0]
                new = _trim_to_words(f"{h1} | {cfg['site']['name']}", lim["title_max"])
                if new != d["title"]:
                    text = _set_tag_content(text, "title", new)
                    d["title"] = new
                    fixed += 1
            elif iss.fix == "fix_account_account_grammar":
                # "More Bank Account accounts" -> "More Bank Accounts";
                # "account account" -> "account". Same patterns as the check.
                new_text = re.sub(
                    r"\b[Aa]ccount accounts\b",
                    lambda m: "Accounts" if m.group(0)[0].isupper() else "accounts",
                    text)
                new_text = re.sub(r"\baccount account\b", "account", new_text, flags=re.I)
                if new_text != text:
                    text = new_text
                    fixed += 1
            elif iss.fix == "add_missing_favicon_link" and "favicon.svg" not in text:
                tag = '<link rel="icon" type="image/svg+xml" href="/favicon.svg">\n'
                text = text.replace("</head>", tag + "</head>", 1)
                fixed += 1
            elif iss.fix == "add_missing_og_image":
                slug = path.relative_to(root).parts[1] if len(path.relative_to(root).parts) == 3 else None
                img = f"/images/products/{slug}.svg" if slug and (root / "images" / "products" / f"{slug}.svg").exists() \
                    else content["shared_og_image"]
                url = base + img
                tag = (f'<meta property="og:image" content="{url}">\n'
                       f'<meta name="twitter:image" content="{url}">\n')
                text = text.replace("</head>", tag + "</head>", 1)
                fixed += 1
            elif iss.fix == "add_missing_twitter_card":
                if 'twitter:card' not in text:
                    text = text.replace("</head>",
                                        '<meta name="twitter:card" content="summary_large_image">\n</head>', 1)
                if 'twitter:image' not in text and d["og"].get("image"):
                    text = text.replace("</head>",
                                        f'<meta name="twitter:image" content="{d["og"]["image"]}">\n</head>', 1)
                fixed += 1
            elif iss.fix == "fix_missing_alt":
                # alt = the page's H1 (or title) — the only honest label available.
                alt = html.escape(d["h1s"][0] if d["h1s"] else d["title"], quote=True)
                text = re.sub(r"<img\b(?![^>]*\balt=)([^>]*?)>",
                              lambda m: f"<img{m.group(1)} alt=\"{alt}\">",
                              text, flags=re.S | re.I)
                fixed += 1
            elif iss.fix == "fix_jsonld_price_to_visible":
                pm = PRICE_RE.search(text)
                if pm:
                    visible = pm.group(1).replace(",", "")
                    text = re.sub(r'("price"\s*:\s*")[^"]*(")',
                                  lambda m: m.group(1) + visible + m.group(2),
                                  text, count=1)
                    fixed += 1
            elif iss.fix == "add_skip_link" and "skip-link" not in text:
                text = re.sub(r"(<body[^>]*>)",
                              r'\1\n<a class="skip-link" href="#main">Skip to main content</a>',
                              text, count=1)
                fixed += 1
            elif iss.fix == "add_main_id" and '<main id="main">' not in text:
                text = text.replace("<main>", '<main id="main">', 1)
                fixed += 1
            elif iss.fix == "add_nav_aria_label":
                text = re.sub(r"<nav(?![^>]*aria-label)",
                              '<nav aria-label="Main navigation"', text, count=1)
                fixed += 1
            elif iss.fix == "fix_broken_link_close_match":
                href = iss.detail.rsplit(": ", 1)[-1].strip()
                cands = [page_url(root, p) for p in pages]
                match = difflib.get_close_matches(href, cands, n=1, cutoff=0.8)
                if match:
                    text = text.replace(f'href="{href}"', f'href="{match[0]}"')
                    fixed += 1
                # else: no safe guess — leave it, it stays on the HOLD list.
        if text != orig:
            path.write_text(text, encoding="utf-8")
            changed_files.add(str(path.relative_to(root)))
    # sitemap: add missing URLs + refresh lastmod (whole-file, safe: dates/URLs only)
    sm = root / "sitemap.xml"
    if sm.exists():
        tree = ET.parse(sm)
        ns = "http://www.sitemaps.org/schemas/sitemap/0.9"
        ET.register_namespace("", ns)
        sm_root = tree.getroot()
        locs = {e.text for e in sm_root.findall(f"{{{ns}}}url/{{{ns}}}loc")}
        expected = {ctx["base"] + page_url(root, p) for p in ctx["pages"]}
        missing_urls = sorted(expected - locs)
        if missing_urls and any(i.fix == "add_missing_sitemap_urls" for i in issues):
            for url in missing_urls:
                url_el = ET.SubElement(sm_root, f"{{{ns}}}url")
                loc_el = ET.SubElement(url_el, f"{{{ns}}}loc")
                loc_el.text = url
                lm_el = ET.SubElement(url_el, f"{{{ns}}}lastmod")
                lm_el.text = ctx["today"]
            changed_files.add("sitemap.xml")
            fixed += 1
        if any(i.fix == "refresh_sitemap_lastmod" for i in issues):
            for e in sm_root.iter(f"{{{ns}}}lastmod"):
                e.text = ctx["today"]
            changed_files.add("sitemap.xml")
            fixed += 1
        if changed_files and "sitemap.xml" in changed_files:
            tree.write(sm, encoding="utf-8", xml_declaration=True)
    return fixed, sorted(changed_files)


def _page_for_issue(root: Path, iss: Issue, pages: list[Path]) -> Path | None:
    if iss.page.startswith("/sitemap") or iss.page in ("/", "/robots.txt", "/_headers"):
        return None
    for p in pages:
        if page_url(root, p) == iss.page:
            return p
    return None


# ---------------------------------------------------------------- log + main
def write_log(root: Path, run_date: str, summary: dict, issues_before: list[Issue],
              issues_after: list[Issue], fixed: int, changed: list[str]) -> Path:
    log_dir = root / "scripts" / "self-improve" / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    from datetime import datetime
    stamp = datetime.now().strftime("%H:%M %Z")
    held = [i for i in issues_after if not i.fixable]
    still_fixable = [i for i in issues_after if i.fixable]
    lines = [
        f"## Run {run_date} {stamp}",
        "",
        f"- Pages checked: {summary['pages']}",
        f"- Issues found: {len(issues_before)}",
        f"- Safe fixes applied: {fixed}",
        f"- Files changed: {', '.join(changed) if changed else 'none'}",
        f"- Issues remaining after re-check: {len(issues_after)} "
        f"({len(held)} held, {len(still_fixable)} fixable-but-unfixed)",
        "",
        "### Fixed this run",
        "",
    ]
    fixed_checks = Counter(i.check for i in issues_before
                           if i.check not in {j.check for j in issues_after}
                           or i.fixable)
    for check, n in sorted(fixed_checks.items()):
        lines.append(f"- {check}: {n} issue(s) addressed")
    lines += ["", "### Held (needs a human / agent decision — never auto-fixed)", ""]
    if held:
        for i in held[:50]:
            lines.append(f"- {i}")
        if len(held) > 50:
            lines.append(f"- …and {len(held) - 50} more")
    else:
        lines.append("- none")
    lines += ["", "### Still failing after re-check", ""]
    if issues_after:
        for i in issues_after[:50]:
            lines.append(f"- {i}")
        if len(issues_after) > 50:
            lines.append(f"- …and {len(issues_after) - 50} more")
    else:
        lines.append("- none — site is clean 🎉")
    lines += ["",
              "### Notes",
              "",
              "- GSC / Search Console status is not checkable from here (needs a browser); "
              "sitemap submission is tracked separately in the parent chat.",
              "- IndexNow submission is a separate step (scripts/indexnow-submit.py) "
              "and is only run after the key file is live.",
              ""]
    path = log_dir / f"{run_date}.md"
    if not path.exists():
        header = [f"# Self-improvement log — {run_date}", "",
                  "One section per run; runs append, never overwrite.", ""]
        path.write_text("\n".join(header + lines), encoding="utf-8")
    else:
        with path.open("a", encoding="utf-8") as f:
            f.write("\n".join(lines))
    return path


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="verifieddocuments.shop daily self-improvement")
    ap.add_argument("--root", default=str(ROOT))
    ap.add_argument("--check-only", action="store_true")
    ap.add_argument("--date", default=date.today().isoformat())
    args = ap.parse_args(argv)
    root = Path(args.root).resolve()
    cfg = load_config(root)
    issues_before, ctx = check_all(root, cfg)
    print(f"Checked {len(ctx['pages'])} pages, {len(ctx['products'])} products: "
          f"{len(issues_before)} issue(s) found")
    fixed, changed = 0, []
    if issues_before and not args.check_only:
        fixed, changed = apply_fixes(root, cfg, issues_before, ctx)
        print(f"Applied {fixed} safe fix(es) in {len(changed)} file(s)")
    issues_after, ctx2 = check_all(root, cfg)
    summary = {"pages": len(ctx['pages'])}
    log = write_log(root, args.date, summary, issues_before, issues_after, fixed, changed)
    print(f"After re-check: {len(issues_after)} issue(s) remain "
          f"({sum(1 for i in issues_after if not i.fixable)} held)")
    print(f"Log: {log.relative_to(root)}")
    if issues_after:
        by_check = Counter(i.check for i in issues_after)
        print("Remaining by check:", dict(sorted(by_check.items())))
    return 0 if not issues_after else 1


if __name__ == "__main__":
    sys.exit(main())
