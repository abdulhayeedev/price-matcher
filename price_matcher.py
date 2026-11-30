#!/usr/bin/env python3
"""
price_matcher - scrape product catalogues and compare prices across websites.

Commands
--------
  scrape   Scrape one configured site into a CSV.
  match    Match a source CSV against one or more target CSVs -> comparison CSV.
  run      Scrape source + targets from the config, then match (one-shot).

Examples
--------
  python price_matcher.py scrape  --config sites.json --site mystore --out mystore.csv
  python price_matcher.py match   --source mystore.csv --targets rival1.csv rival2.csv --out comparison.csv
  python price_matcher.py run     --config sites.json --source mystore --targets rival1 rival2 --out comparison.csv

Only scrape sites you are permitted to scrape. The tool obeys robots.txt and
rate-limits requests by default.
"""
from __future__ import annotations

import argparse
import csv
import gzip
import json
import logging
import re
import sys
import time
from dataclasses import asdict, dataclass, fields
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable
from urllib import robotparser
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup
from rapidfuzz import fuzz, process

log = logging.getLogger("price_matcher")

USER_AGENT = "Mozilla/5.0 (compatible; PriceMatcher/1.0; +personal price comparison tool)"


# --------------------------------------------------------------------------- #
# Data model
# --------------------------------------------------------------------------- #
@dataclass
class Product:
    url: str = ""
    title: str = ""
    price: float | None = None
    currency: str = ""
    sku: str = ""
    mpn: str = ""
    gtin: str = ""
    brand: str = ""
    availability: str = ""
    category: str = ""
    description: str = ""
    image: str = ""
    scraped_at: str = ""


PRODUCT_FIELDS = [f.name for f in fields(Product)]


# --------------------------------------------------------------------------- #
# Helpers: price parsing, text cleaning
# --------------------------------------------------------------------------- #
CURRENCY_SYMBOLS = {"£": "GBP", "$": "USD", "€": "EUR", "¥": "JPY", "₹": "INR", "Rs": "PKR"}


def parse_price(raw) -> tuple[float | None, str]:
    """Turn '£1,234.50', '1.234,50 €', 12.5, 'USD 99' into (value, currency)."""
    if raw is None:
        return None, ""
    if isinstance(raw, (int, float)):
        return float(raw), ""
    text = str(raw).strip()
    currency = ""
    for sym, code in CURRENCY_SYMBOLS.items():
        if sym in text:
            currency = code
            break
    m = re.search(r"\b([A-Z]{3})\b", text)
    if m and not currency:
        currency = m.group(1)
    nums = re.findall(r"\d[\d.,\s]*\d|\d", text)
    if not nums:
        return None, currency
    num = nums[0].replace(" ", "")
    if "," in num and "." in num:
        # whichever separator comes last is the decimal mark
        if num.rfind(",") > num.rfind("."):
            num = num.replace(".", "").replace(",", ".")
        else:
            num = num.replace(",", "")
    elif "," in num:
        head, _, tail = num.rpartition(",")
        num = head.replace(",", "") + "." + tail if len(tail) in (1, 2) else num.replace(",", "")
    try:
        return float(num), currency
    except ValueError:
        return None, currency


def clean(text) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()


def norm_id(value) -> str:
    return re.sub(r"[^a-z0-9]", "", str(value or "").lower())


def norm_title(value) -> str:
    text = re.sub(r"[^a-z0-9. ]", " ", str(value or "").lower())
    return re.sub(r"\s+", " ", text).strip()


# --------------------------------------------------------------------------- #
# HTTP fetcher: robots.txt, rate limit, retries
# --------------------------------------------------------------------------- #
class Fetcher:
    def __init__(self, delay: float = 1.5, timeout: int = 25, respect_robots: bool = True,
                 headers: dict | None = None, retries: int = 3):
        self.delay = delay
        self.timeout = timeout
        self.respect_robots = respect_robots
        self.retries = retries
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": USER_AGENT, "Accept-Language": "en-GB,en;q=0.9"})
        if headers:
            self.session.headers.update(headers)
        self._robots: dict[str, robotparser.RobotFileParser | None] = {}
        self._last = 0.0

    def allowed(self, url: str) -> bool:
        if not self.respect_robots:
            return True
        p = urlparse(url)
        origin = f"{p.scheme}://{p.netloc}"
        if origin not in self._robots:
            rp = robotparser.RobotFileParser()
            try:
                r = self.session.get(origin + "/robots.txt", timeout=self.timeout)
                if r.status_code == 200:
                    rp.parse(r.text.splitlines())
                    self._robots[origin] = rp
                else:
                    self._robots[origin] = None  # no robots.txt -> allowed
            except requests.RequestException:
                self._robots[origin] = None
        rp = self._robots[origin]
        return True if rp is None else rp.can_fetch(USER_AGENT, url)

    def get(self, url: str) -> requests.Response | None:
        if not self.allowed(url):
            log.warning("Blocked by robots.txt: %s", url)
            return None
        for attempt in range(1, self.retries + 1):
            wait = self.delay - (time.time() - self._last)
            if wait > 0:
                time.sleep(wait)
            self._last = time.time()
            try:
                r = self.session.get(url, timeout=self.timeout)
            except requests.RequestException as e:
                log.warning("Request error (%s) attempt %d: %s", e.__class__.__name__, attempt, url)
                time.sleep(2 * attempt)
                continue
            if r.status_code == 200:
                return r
            if r.status_code in (429, 500, 502, 503, 504):
                log.warning("HTTP %d attempt %d: %s", r.status_code, attempt, url)
                time.sleep(3 * attempt)
                continue
            log.warning("HTTP %d (skipping): %s", r.status_code, url)
            return None
        return None


# --------------------------------------------------------------------------- #
# URL discovery: sitemaps and listing-page crawling
# --------------------------------------------------------------------------- #
def read_sitemap(fetcher: Fetcher, url: str, seen: set | None = None) -> list[str]:
    seen = seen if seen is not None else set()
    if url in seen:
        return []
    seen.add(url)
    r = fetcher.get(url)
    if r is None:
        return []
    content = r.content
    if url.endswith(".gz") or content[:2] == b"\x1f\x8b":
        try:
            content = gzip.decompress(content)
        except OSError:
            pass
    soup = BeautifulSoup(content, "html.parser")  # html.parser lowercases tags, fine for <loc>
    urls: list[str] = []
    if soup.find("sitemap"):
        for loc in soup.select("sitemap > loc"):
            urls += read_sitemap(fetcher, clean(loc.text), seen)
    else:
        urls = [clean(loc.text) for loc in soup.select("url > loc")]
    return urls


def crawl_listing(fetcher: Fetcher, site: dict, start_url: str) -> list[str]:
    """Follow pagination on a category/listing page and collect product links."""
    link_sel = site.get("product_link_selector")
    if not link_sel:
        raise SystemExit("start_urls need 'product_link_selector' in the site config.")
    next_sel = site.get("next_page_selector")
    max_pages = int(site.get("max_pages", 50))
    found: list[str] = []
    url, pages = start_url, 0
    while url and pages < max_pages:
        r = fetcher.get(url)
        if r is None:
            break
        pages += 1
        soup = BeautifulSoup(r.text, "html.parser")
        for a in soup.select(link_sel):
            href = a.get("href")
            if href:
                found.append(urljoin(url, href))
        nxt = soup.select_one(next_sel) if next_sel else None
        url = urljoin(url, nxt["href"]) if nxt is not None and nxt.get("href") else None
        log.info("  listing page %d: %d product links so far", pages, len(found))
    return found


def discover_product_urls(fetcher: Fetcher, site: dict) -> list[str]:
    urls: list[str] = []
    for sm in site.get("sitemaps", []):
        urls += read_sitemap(fetcher, sm)
    for start in site.get("start_urls", []):
        urls += crawl_listing(fetcher, site, start)
    for u in site.get("product_urls", []):
        urls.append(u)
    include = site.get("url_include")  # regex a product URL must match
    exclude = site.get("url_exclude")
    if include:
        urls = [u for u in urls if re.search(include, u)]
    if exclude:
        urls = [u for u in urls if not re.search(exclude, u)]
    return list(dict.fromkeys(urls))  # dedupe, keep order


# --------------------------------------------------------------------------- #
# Product page extraction: JSON-LD -> microdata/OpenGraph -> CSS selectors
# --------------------------------------------------------------------------- #
def _iter_jsonld(soup: BeautifulSoup) -> Iterable[dict]:
    for tag in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(tag.string or tag.get_text() or "")
        except (json.JSONDecodeError, TypeError):
            continue
        stack = [data]
        while stack:
            node = stack.pop()
            if isinstance(node, list):
                stack.extend(node)
            elif isinstance(node, dict):
                yield node
                if "@graph" in node:
                    stack.append(node["@graph"])


def _is_type(node: dict, name: str) -> bool:
    t = node.get("@type")
    return name in t if isinstance(t, list) else t == name


def _name_of(value) -> str:
    if isinstance(value, dict):
        return clean(value.get("name", ""))
    if isinstance(value, list) and value:
        return _name_of(value[0])
    return clean(value)


def extract_jsonld(soup: BeautifulSoup, p: Product) -> None:
    for node in _iter_jsonld(soup):
        if not _is_type(node, "Product"):
            continue
        p.title = p.title or clean(node.get("name"))
        p.sku = p.sku or clean(node.get("sku"))
        p.mpn = p.mpn or clean(node.get("mpn"))
        p.gtin = p.gtin or clean(next((node[k] for k in ("gtin", "gtin13", "gtin12", "gtin14", "gtin8") if node.get(k)), ""))
        p.brand = p.brand or _name_of(node.get("brand"))
        p.category = p.category or _name_of(node.get("category"))
        p.description = p.description or clean(node.get("description"))[:500]
        img = node.get("image")
        p.image = p.image or (img[0] if isinstance(img, list) and img else img if isinstance(img, str) else "")
        offers = node.get("offers")
        if isinstance(offers, list) and offers:
            offers = offers[0]
        if isinstance(offers, dict):
            raw = offers.get("price") or offers.get("lowPrice")
            if p.price is None and raw is not None:
                p.price, cur = parse_price(raw)
                p.currency = p.currency or clean(offers.get("priceCurrency")) or cur
            p.availability = p.availability or clean(offers.get("availability")).rsplit("/", 1)[-1]
        break


def extract_meta(soup: BeautifulSoup, p: Product) -> None:
    def meta(*names):
        for n in names:
            tag = soup.find("meta", attrs={"property": n}) or soup.find("meta", attrs={"itemprop": n}) \
                or soup.find("meta", attrs={"name": n})
            if tag and tag.get("content"):
                return clean(tag["content"])
        return ""

    p.title = p.title or meta("og:title") or clean(soup.title.string if soup.title else "")
    if p.price is None:
        raw = meta("product:price:amount", "og:price:amount", "price")
        if raw:
            p.price, _ = parse_price(raw)
    p.currency = p.currency or meta("product:price:currency", "og:price:currency", "priceCurrency")
    p.image = p.image or meta("og:image")
    p.description = p.description or meta("og:description", "description")[:500]
    p.brand = p.brand or meta("product:brand")


def _select_value(soup: BeautifulSoup, spec: str) -> str:
    """'css selector' or 'css selector@attr' (e.g. 'meta[itemprop=price]@content')."""
    attr = None
    m = re.match(r"^(.*)@([A-Za-z_-]+)$", spec)
    if m:
        spec, attr = m.group(1).strip(), m.group(2)
    el = soup.select_one(spec)
    if el is None:
        return ""
    return clean(el.get(attr, "")) if attr else clean(el.get_text(" "))


def extract_selectors(soup: BeautifulSoup, p: Product, selectors: dict) -> None:
    """CSS selectors from the site config override anything auto-detected."""
    for field, spec in selectors.items():
        if field not in PRODUCT_FIELDS:
            continue
        val = _select_value(soup, spec)
        if not val:
            continue
        if field == "price":
            price, cur = parse_price(val)
            if price is not None:
                p.price = price
                p.currency = p.currency or cur
        else:
            setattr(p, field, val)


def parse_product_page(url: str, html: str, site: dict) -> Product | None:
    soup = BeautifulSoup(html, "html.parser")
    p = Product(url=url, scraped_at=datetime.now(timezone.utc).isoformat(timespec="seconds"))
    extract_selectors(soup, p, site.get("selectors", {}))     # explicit config wins
    extract_jsonld(soup, p)
    extract_meta(soup, p)
    if p.price is not None and not p.currency:
        p.currency = site.get("currency", "")
    if not p.title or p.price is None:
        return None  # not a product page (or nothing useful found)
    return p


# --------------------------------------------------------------------------- #
# Scrape command
# --------------------------------------------------------------------------- #
def _feed_json(fetcher: Fetcher, url: str):
    r = fetcher.get(url)
    if r is None:
        return None
    try:
        return r.json()
    except ValueError:
        return None


def scrape_shopify(site: dict, limit: int | None = None) -> list[Product]:
    """Read a Shopify store through its public /products.json feeds (250 per page)."""
    base = site["base_url"].rstrip("/")
    fetcher = Fetcher(delay=float(site.get("delay", 0.8)), respect_robots=site.get("respect_robots", True),
                      headers=site.get("headers"))
    feeds = [f"{base}/products.json"]
    cols = site.get("collections")
    if cols is None:
        data = _feed_json(fetcher, f"{base}/products.json?limit=1")
        if not (data and data.get("products")):
            cols, page = [], 1
            while True:
                d = _feed_json(fetcher, f"{base}/collections.json?limit=250&page={page}")
                batch = (d or {}).get("collections") or []
                cols += [c["handle"] for c in batch if c.get("products_count", 1)]
                if len(batch) < 250:
                    break
                page += 1
    if cols:
        feeds = [f"{base}/collections/{c}/products.json" for c in cols]
    seen: dict[str, Product] = {}
    for feed in feeds:
        page = 1
        while page <= int(site.get("max_pages", 200)):
            d = _feed_json(fetcher, f"{feed}?limit=250&page={page}")
            items = (d or {}).get("products") or []
            for it in items:
                h = it.get("handle") or str(it.get("id"))
                if h in seen:
                    continue
                v = (it.get("variants") or [{}])[0]
                tags = it.get("tags") or []
                if isinstance(tags, str):
                    tags = [t.strip() for t in tags.split(",")]
                brand = next((t.split(":", 1)[1].strip() for t in tags if t.lower().startswith("brand:")), "") \
                    or it.get("vendor", "")
                price, _ = parse_price(v.get("price"))
                seen[h] = Product(
                    url=f"{base}/products/{h}", title=clean(it.get("title")), price=price,
                    currency=site.get("currency", ""), sku=clean(v.get("sku")), brand=clean(brand),
                    availability="InStock" if v.get("available") else "OutOfStock",
                    category=clean(it.get("product_type")), scraped_at=time.strftime("%Y-%m-%dT%H:%M:%S"),
                    image=((it.get("images") or [{}])[0].get("src", "")))
            log.info("  %s page %d: %d items, %d unique so far", feed.rsplit("/", 2)[-2], page, len(items), len(seen))
            if len(items) < 250 or (limit and len(seen) >= limit):
                break
            page += 1
        if limit and len(seen) >= limit:
            break
    out = list(seen.values())
    return out[:limit] if limit else out


def scrape_woocommerce(site: dict, limit: int | None = None) -> list[Product]:
    """Read a WooCommerce store through its public Store API (100 per page)."""
    import html as _html
    base = site["base_url"].rstrip("/")
    fetcher = Fetcher(delay=float(site.get("delay", 0.8)), respect_robots=site.get("respect_robots", True),
                      headers=site.get("headers"))
    out: list[Product] = []
    page = 1
    while page <= int(site.get("max_pages", 2000)):
        items = _feed_json(fetcher, f"{base}/wp-json/wc/store/v1/products?per_page=100&page={page}")
        if not isinstance(items, list) or not items:
            break
        for it in items:
            pr = it.get("prices") or {}
            minor = int(pr.get("currency_minor_unit", 2) or 0)
            raw = pr.get("price")
            price = round(int(raw) / (10 ** minor), 2) if str(raw or "").lstrip("-").isdigit() else None
            brands = it.get("brands") or []
            cats = it.get("categories") or []
            out.append(Product(
                url=it.get("permalink", ""), title=clean(_html.unescape(it.get("name", ""))), price=price,
                currency=pr.get("currency_code") or site.get("currency", ""), sku=clean(it.get("sku")),
                brand=clean(brands[0].get("name")) if brands else "",
                availability="InStock" if it.get("is_in_stock") else "OutOfStock",
                category=clean(_html.unescape(cats[0].get("name", ""))) if cats else "",
                scraped_at=time.strftime("%Y-%m-%dT%H:%M:%S"),
                image=((it.get("images") or [{}])[0].get("src", ""))))
        log.info("  page %d: %d products so far", page, len(out))
        if len(items) < 100 or (limit and len(out) >= limit):
            break
        page += 1
    return out[:limit] if limit else out


def scrape_site(site: dict, limit: int | None = None) -> list[Product]:
    platform = (site.get("platform") or "").lower()
    if platform in ("shopify", "woocommerce", "woo", "auto"):
        if platform == "auto":
            platform = "woocommerce" if _feed_json(Fetcher(respect_robots=False),
                         site["base_url"].rstrip("/") + "/wp-json/wc/store/v1/products?per_page=1") else "shopify"
            log.info("Detected platform: %s", platform)
        return scrape_shopify(site, limit) if platform == "shopify" else scrape_woocommerce(site, limit)
    fetcher = Fetcher(delay=float(site.get("delay", 1.5)),
                      respect_robots=site.get("respect_robots", True),
                      headers=site.get("headers"))
    urls = discover_product_urls(fetcher, site)
    if limit:
        urls = urls[:limit]
    log.info("%d candidate product URLs", len(urls))
    products: list[Product] = []
    for i, url in enumerate(urls, 1):
        r = fetcher.get(url)
        if r is None:
            continue
        p = parse_product_page(url, r.text, site)
        if p:
            products.append(p)
        else:
            log.debug("No product data on %s", url)
        if i % 25 == 0 or i == len(urls):
            log.info("  scraped %d/%d pages, %d products", i, len(urls), len(products))
    return products


def write_products(products: list[Product], path: Path) -> None:
    with path.open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=PRODUCT_FIELDS)
        w.writeheader()
        for p in products:
            w.writerow(asdict(p))


def read_products(path: Path) -> list[Product]:
    out = []
    with path.open(newline="", encoding="utf-8-sig") as f:
        for row in csv.DictReader(f):
            price = row.get("price")
            row["price"] = float(price) if price not in (None, "") else None
            out.append(Product(**{k: row.get(k, "") if k != "price" else row["price"] for k in PRODUCT_FIELDS}))
    return out


# --------------------------------------------------------------------------- #
# Matching
# --------------------------------------------------------------------------- #
@dataclass
class Match:
    target: Product | None
    method: str      # gtin / mpn / sku / fuzzy / none
    score: float     # 0-100
    status: str      # match / review / none


def _ids(p: Product) -> list[str]:
    vals = [norm_id(p.gtin), norm_id(p.mpn), norm_id(p.sku)]
    return [v for v in vals if len(v) >= 4]


def _digit_tokens(title: str) -> set[str]:
    """Numbers in a title, ignoring units ('5m' and '5 metre' both give '5')."""
    return set(re.findall(r"\d+(?:\.\d+)?", norm_title(title)))


class Matcher:
    def __init__(self, targets: list[Product], threshold: float = 85, review: float = 70):
        self.targets = targets
        self.threshold = threshold
        self.review = review
        self.id_index: dict[str, list[int]] = {}
        for i, t in enumerate(targets):
            for v in _ids(t):
                self.id_index.setdefault(v, []).append(i)
        self.titles = [norm_title(f"{t.brand} {t.title}" if t.brand and t.brand.lower() not in t.title.lower() else t.title)
                       for t in targets]

    def find(self, src: Product) -> Match:
        # 1. exact identifier match (any of GTIN/MPN/SKU against any of the target's)
        for field in ("gtin", "mpn", "sku"):
            v = norm_id(getattr(src, field))
            if len(v) >= 4 and v in self.id_index:
                idx = self.id_index[v]
                best = min(idx, key=lambda i: abs((self.targets[i].price or 0) - (src.price or 0)))
                return Match(self.targets[best], field, 100.0, "match")
        for v in _ids(src):  # cross-field, e.g. our SKU == their MPN
            if v in self.id_index:
                return Match(self.targets[self.id_index[v][0]], "id", 98.0, "match")

        # 2. fuzzy title match with sanity checks on brand and model numbers
        if not self.targets:
            return Match(None, "none", 0.0, "none")
        q = norm_title(f"{src.brand} {src.title}" if src.brand and src.brand.lower() not in src.title.lower() else src.title)
        cands = process.extract(q, self.titles, scorer=fuzz.token_set_ratio, limit=5)
        best_i, best_score = None, 0.0
        src_digits = _digit_tokens(src.title)
        for _, base, i in cands:
            t = self.targets[i]
            compact = fuzz.ratio(q.replace(" ", ""), self.titles[i].replace(" ", ""))  # 'FatMax' ~ 'Fat Max'
            score = 0.4 * base + 0.3 * fuzz.token_sort_ratio(q, self.titles[i]) + 0.3 * compact
            if src.brand and t.brand and norm_id(src.brand) != norm_id(t.brand):
                score -= 12
            tgt_digits = _digit_tokens(t.title)
            if src_digits and tgt_digits:
                overlap = len(src_digits & tgt_digits) / len(src_digits)
                score += 6 if overlap == 1 else (-18 if overlap == 0 else -6)
            if score > best_score:
                best_i, best_score = i, score
        best_score = max(0.0, min(99.0, best_score))
        if best_i is not None and best_score >= self.threshold:
            return Match(self.targets[best_i], "fuzzy", round(best_score, 1), "match")
        if best_i is not None and best_score >= self.review:
            return Match(self.targets[best_i], "fuzzy", round(best_score, 1), "review")
        return Match(None, "none", round(best_score, 1), "none")


def compare(source: list[Product], targets: dict[str, list[Product]],
            threshold: float, review: float) -> tuple[list[dict], list[str]]:
    matchers = {name: Matcher(prods, threshold, review) for name, prods in targets.items()}
    rows = []
    for s in source:
        row = {"title": s.title, "brand": s.brand, "sku": s.sku, "mpn": s.mpn, "gtin": s.gtin,
               "url": s.url, "price": s.price, "currency": s.currency}
        cheapest_name, cheapest_price = "", s.price
        for name, m in matchers.items():
            res = m.find(s)
            t = res.target
            row[f"{name}_status"] = res.status
            row[f"{name}_method"] = res.method
            row[f"{name}_score"] = res.score
            row[f"{name}_title"] = t.title if t else ""
            row[f"{name}_url"] = t.url if t else ""
            row[f"{name}_price"] = t.price if t else ""
            if t and t.price is not None and s.price is not None and (not t.currency or not s.currency or t.currency == s.currency):
                diff = round(t.price - s.price, 2)
                row[f"{name}_diff"] = diff
                row[f"{name}_diff_pct"] = round(diff / s.price * 100, 1) if s.price else ""
                if res.status == "match" and cheapest_price is not None and t.price < cheapest_price:
                    cheapest_name, cheapest_price = name, t.price
            else:
                row[f"{name}_diff"] = row[f"{name}_diff_pct"] = ""
        row["cheapest"] = cheapest_name or "source"
        rows.append(row)
    base = ["title", "brand", "sku", "mpn", "gtin", "url", "price", "currency"]
    cols = base + [f"{n}_{c}" for n in targets for c in
                   ("status", "method", "score", "title", "url", "price", "diff", "diff_pct")] + ["cheapest"]
    return rows, cols


def write_report(rows: list[dict], names: list[str], path: Path, title: str = "Price comparison") -> None:
    """One self-contained HTML page: every source product against every competitor."""
    import html as _h
    def money(v):
        return f"£{v:,.2f}" if isinstance(v, (int, float)) else ""
    head = "".join(f"<th>{_h.escape(n)}</th><th>Diff</th>" for n in names)
    body = []
    for r in rows:
        cells = [f'<td><a href="{_h.escape(r["url"])}">{_h.escape(r["title"])}</a></td>',
                 f"<td>{_h.escape(r['sku'])}</td>", f"<td>{_h.escape(r['brand'])}</td>",
                 f"<td data-v='{r['price'] if r['price'] is not None else ''}'>{money(r['price'])}</td>"]
        for n in names:
            st, price, diff, pct = r[f"{n}_status"], r[f"{n}_price"], r[f"{n}_diff"], r[f"{n}_diff_pct"]
            if st == "none" or price == "":
                cells += ["<td class=none>no match</td><td></td>"]
                continue
            cls = "rev" if st == "review" else ""
            tag = " (check)" if st == "review" else ""
            d_cls = "up" if isinstance(diff, (int, float)) and diff > 0 else "down" if isinstance(diff, (int, float)) and diff < 0 else ""
            t_url = _h.escape(r[f"{n}_url"])
            cells.append(f"<td class='{cls}' data-v='{price}'><a href='{t_url}'>{money(price)}</a>{tag}</td>")
            cells.append(f"<td class='{d_cls}' data-v='{pct}'>{('%+.1f%%' % pct) if isinstance(pct, (int, float)) else ''}</td>")
        body.append("<tr>" + "".join(cells) + "</tr>")
    doc = f"""<!doctype html><meta charset=utf-8><title>{_h.escape(title)}</title>
<style>body{{font:14px system-ui;margin:20px}}input{{padding:6px;width:320px}}table{{border-collapse:collapse;margin-top:10px}}
th,td{{border-bottom:1px solid #ddd;padding:5px 9px;text-align:left;white-space:nowrap}}th{{position:sticky;top:0;background:#f4f4f4;cursor:pointer}}
.up{{color:#b00020}}.down{{color:#0a7a2f;font-weight:600}}.none{{color:#999}}.rev{{background:#fff8e1}}</style>
<h2>{_h.escape(title)}</h2>
<p>Diff is the competitor price relative to ours: <b class=down>green = they are cheaper</b>, <b class=up>red = they are dearer</b>. Yellow = possible match, check it. Click a heading to sort.</p>
<input id=q placeholder="Filter by name, SKU or brand"> <span id=n></span>
<table id=t><thead><tr><th>Our product</th><th>SKU</th><th>Brand</th><th>Our price</th>{head}</tr></thead><tbody>{"".join(body)}</tbody></table>
<script>
const t=document.getElementById('t'),b=t.tBodies[0],rows=[...b.rows],q=document.getElementById('q'),n=document.getElementById('n');
function f(){{const s=q.value.toLowerCase();let c=0;rows.forEach(r=>{{const m=r.innerText.toLowerCase().includes(s);r.hidden=!m;c+=m}});n.textContent=c+' of '+rows.length+' products'}}
q.oninput=f;f();
[...t.tHead.rows[0].cells].forEach((h,i)=>h.onclick=()=>{{const d=h.dataset.d=h.dataset.d==='1'?'-1':'1';
const v=r=>{{const c=r.cells[i],x=c.dataset.v;return x!==undefined&&x!==''?parseFloat(x):c.innerText.toLowerCase()}};
rows.sort((a,z)=>{{const x=v(a),y=v(z);return (x>y?1:x<y?-1:0)*d}}).forEach(r=>b.append(r))}});
</script>"""
    path.write_text(doc, encoding="utf-8")


def print_summary(rows: list[dict], names: list[str]) -> None:
    print(f"\nCompared {len(rows)} source products")
    for n in names:
        matched = [r for r in rows if r[f"{n}_status"] == "match"]
        review = sum(1 for r in rows if r[f"{n}_status"] == "review")
        cheaper = sum(1 for r in matched if isinstance(r[f"{n}_diff"], (int, float)) and r[f"{n}_diff"] < 0)
        dearer = sum(1 for r in matched if isinstance(r[f"{n}_diff"], (int, float)) and r[f"{n}_diff"] > 0)
        print(f"  {n}: {len(matched)} matched ({review} need review) | "
              f"they are cheaper on {cheaper}, dearer on {dearer}")


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def load_config(path: str) -> dict:
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def cmd_scrape(a) -> None:
    site = load_config(a.config)[a.site]
    products = scrape_site(site, a.limit)
    out = Path(a.out or f"{a.site}.csv")
    write_products(products, out)
    print(f"Saved {len(products)} products -> {out}")


def cmd_match(a) -> None:
    source = read_products(Path(a.source))
    targets = {Path(t).stem: read_products(Path(t)) for t in a.targets}
    rows, cols = compare(source, targets, a.threshold, a.review)
    write_rows(rows, cols, Path(a.out))
    print_summary(rows, list(targets))
    print(f"Saved comparison -> {a.out}")
    write_report(rows, list(targets), Path(a.out).with_suffix(".html"))
    print(f"Saved report     -> {Path(a.out).with_suffix('.html')}")


def write_rows(rows: list[dict], cols: list[str], path: Path) -> None:
    with path.open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=cols)
        w.writeheader()
        w.writerows(rows)


def cmd_run(a) -> None:
    cfg = load_config(a.config)
    src = scrape_site(cfg[a.source], a.limit)
    write_products(src, Path(f"{a.source}.csv"))
    targets = {}
    for name in a.targets:
        prods = scrape_site(cfg[name], a.limit)
        write_products(prods, Path(f"{name}.csv"))
        targets[name] = prods
    rows, cols = compare(src, targets, a.threshold, a.review)
    write_rows(rows, cols, Path(a.out))
    print_summary(rows, list(targets))
    print(f"Saved comparison -> {a.out}")
    write_report(rows, list(targets), Path(a.out).with_suffix(".html"))
    print(f"Saved report     -> {Path(a.out).with_suffix('.html')}")


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("-v", "--verbose", action="store_true")
    sub = ap.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("scrape", help="scrape one configured site")
    s.add_argument("--config", default="sites.json")
    s.add_argument("--site", required=True)
    s.add_argument("--out")
    s.add_argument("--limit", type=int, help="only scrape the first N product pages (for testing)")
    s.set_defaults(fn=cmd_scrape)

    def match_args(p):
        p.add_argument("--threshold", type=float, default=85, help="fuzzy score counted as a match (default 85)")
        p.add_argument("--review", type=float, default=70, help="fuzzy score flagged for manual review (default 70)")
        p.add_argument("--out", default="comparison.csv")

    m = sub.add_parser("match", help="match source CSV against target CSVs")
    m.add_argument("--source", required=True)
    m.add_argument("--targets", nargs="+", required=True)
    match_args(m)
    m.set_defaults(fn=cmd_match)

    r = sub.add_parser("run", help="scrape everything then match")
    r.add_argument("--config", default="sites.json")
    r.add_argument("--source", required=True)
    r.add_argument("--targets", nargs="+", required=True)
    r.add_argument("--limit", type=int)
    match_args(r)
    r.set_defaults(fn=cmd_run)

    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if a.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s", datefmt="%H:%M:%S")
    a.fn(a)


if __name__ == "__main__":
    main()
#!/usr/bin/env python3
"""
price_matcher - scrape product catalogues and compare prices across websites.

Commands
--------
  scrape   Scrape one configured site into a CSV.
  match    Match a source CSV against one or more target CSVs -> comparison CSV.
  run      Scrape source + targets from the config, then match (one-shot).

Examples
--------
  python price_matcher.py scrape  --config sites.json --site mystore --out mystore.csv
  python price_matcher.py match   --source mystore.csv --targets rival1.csv rival2.csv --out comparison.csv
  python price_matcher.py run     --config sites.json --source mystore --targets rival1 rival2 --out comparison.csv

Only scrape sites you are permitted to scrape. The tool obeys robots.txt and
rate-limits requests by default.
"""
from __future__ import annotations

import argparse
import csv
import gzip
import json
import logging
import re
import sys
import time
from dataclasses import asdict, dataclass, fields
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable
from urllib import robotparser
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup
from rapidfuzz import fuzz, process

log = logging.getLogger("price_matcher")

USER_AGENT = "Mozilla/5.0 (compatible; PriceMatcher/1.0; +personal price comparison tool)"


# --------------------------------------------------------------------------- #
# Data model
# --------------------------------------------------------------------------- #
@dataclass
class Product:
    url: str = ""
    title: str = ""
    price: float | None = None
    currency: str = ""
    sku: str = ""
    mpn: str = ""
    gtin: str = ""
    brand: str = ""
    availability: str = ""
    category: str = ""
    description: str = ""
    image: str = ""
    scraped_at: str = ""


PRODUCT_FIELDS = [f.name for f in fields(Product)]


# --------------------------------------------------------------------------- #
# Helpers: price parsing, text cleaning
# --------------------------------------------------------------------------- #
CURRENCY_SYMBOLS = {"£": "GBP", "$": "USD", "€": "EUR", "¥": "JPY", "₹": "INR", "Rs": "PKR"}


def parse_price(raw) -> tuple[float | None, str]:
    """Turn '£1,234.50', '1.234,50 €', 12.5, 'USD 99' into (value, currency)."""
    if raw is None:
        return None, ""
    if isinstance(raw, (int, float)):
        return float(raw), ""
    text = str(raw).strip()
    currency = ""
    for sym, code in CURRENCY_SYMBOLS.items():
        if sym in text:
            currency = code
            break
    m = re.search(r"\b([A-Z]{3})\b", text)
    if m and not currency:
        currency = m.group(1)
    nums = re.findall(r"\d[\d.,\s]*\d|\d", text)
    if not nums:
        return None, currency
    num = nums[0].replace(" ", "")
    if "," in num and "." in num:
        # whichever separator comes last is the decimal mark
        if num.rfind(",") > num.rfind("."):
            num = num.replace(".", "").replace(",", ".")
        else:
            num = num.replace(",", "")
    elif "," in num:
        head, _, tail = num.rpartition(",")
        num = head.replace(",", "") + "." + tail if len(tail) in (1, 2) else num.replace(",", "")
    try:
        return float(num), currency
    except ValueError:
        return None, currency


def clean(text) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()


def norm_id(value) -> str:
    return re.sub(r"[^a-z0-9]", "", str(value or "").lower())


def norm_title(value) -> str:
    text = re.sub(r"[^a-z0-9. ]", " ", str(value or "").lower())
    return re.sub(r"\s+", " ", text).strip()


# --------------------------------------------------------------------------- #
# HTTP fetcher: robots.txt, rate limit, retries
# --------------------------------------------------------------------------- #
class Fetcher:
    def __init__(self, delay: float = 1.5, timeout: int = 25, respect_robots: bool = True,
                 headers: dict | None = None, retries: int = 3):
        self.delay = delay
        self.timeout = timeout
        self.respect_robots = respect_robots
        self.retries = retries
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": USER_AGENT, "Accept-Language": "en-GB,en;q=0.9"})
        if headers:
            self.session.headers.update(headers)
        self._robots: dict[str, robotparser.RobotFileParser | None] = {}
        self._last = 0.0

    def allowed(self, url: str) -> bool:
        if not self.respect_robots:
            return True
        p = urlparse(url)
        origin = f"{p.scheme}://{p.netloc}"
        if origin not in self._robots:
            rp = robotparser.RobotFileParser()
            try:
                r = self.session.get(origin + "/robots.txt", timeout=self.timeout)
                if r.status_code == 200:
                    rp.parse(r.text.splitlines())
                    self._robots[origin] = rp
                else:
                    self._robots[origin] = None  # no robots.txt -> allowed
            except requests.RequestException:
                self._robots[origin] = None
        rp = self._robots[origin]
        return True if rp is None else rp.can_fetch(USER_AGENT, url)

    def get(self, url: str) -> requests.Response | None:
        if not self.allowed(url):
            log.warning("Blocked by robots.txt: %s", url)
            return None
        for attempt in range(1, self.retries + 1):
            wait = self.delay - (time.time() - self._last)
            if wait > 0:
                time.sleep(wait)
            self._last = time.time()
            try:
                r = self.session.get(url, timeout=self.timeout)
            except requests.RequestException as e:
                log.warning("Request error (%s) attempt %d: %s", e.__class__.__name__, attempt, url)
                time.sleep(2 * attempt)
                continue
            if r.status_code == 200:
                return r
            if r.status_code in (429, 500, 502, 503, 504):
                log.warning("HTTP %d attempt %d: %s", r.status_code, attempt, url)
                time.sleep(3 * attempt)
                continue
            log.warning("HTTP %d (skipping): %s", r.status_code, url)
            return None
        return None


# --------------------------------------------------------------------------- #
# URL discovery: sitemaps and listing-page crawling
# --------------------------------------------------------------------------- #
def read_sitemap(fetcher: Fetcher, url: str, seen: set | None = None) -> list[str]:
    seen = seen if seen is not None else set()
    if url in seen:
        return []
    seen.add(url)
    r = fetcher.get(url)
    if r is None:
        return []
    content = r.content
    if url.endswith(".gz") or content[:2] == b"\x1f\x8b":
        try:
            content = gzip.decompress(content)
        except OSError:
            pass
    soup = BeautifulSoup(content, "html.parser")  # html.parser lowercases tags, fine for <loc>
    urls: list[str] = []
    if soup.find("sitemap"):
        for loc in soup.select("sitemap > loc"):
            urls += read_sitemap(fetcher, clean(loc.text), seen)
    else:
        urls = [clean(loc.text) for loc in soup.select("url > loc")]
    return urls


def crawl_listing(fetcher: Fetcher, site: dict, start_url: str) -> list[str]:
    """Follow pagination on a category/listing page and collect product links."""
    link_sel = site.get("product_link_selector")
    if not link_sel:
        raise SystemExit("start_urls need 'product_link_selector' in the site config.")
    next_sel = site.get("next_page_selector")
    max_pages = int(site.get("max_pages", 50))
    found: list[str] = []
    url, pages = start_url, 0
    while url and pages < max_pages:
        r = fetcher.get(url)
        if r is None:
            break
        pages += 1
        soup = BeautifulSoup(r.text, "html.parser")
        for a in soup.select(link_sel):
            href = a.get("href")
            if href:
                found.append(urljoin(url, href))
        nxt = soup.select_one(next_sel) if next_sel else None
        url = urljoin(url, nxt["href"]) if nxt is not None and nxt.get("href") else None
        log.info("  listing page %d: %d product links so far", pages, len(found))
    return found


def discover_product_urls(fetcher: Fetcher, site: dict) -> list[str]:
    urls: list[str] = []
    for sm in site.get("sitemaps", []):
        urls += read_sitemap(fetcher, sm)
    for start in site.get("start_urls", []):
        urls += crawl_listing(fetcher, site, start)
    for u in site.get("product_urls", []):
        urls.append(u)
    include = site.get("url_include")  # regex a product URL must match
    exclude = site.get("url_exclude")
    if include:
        urls = [u for u in urls if re.search(include, u)]
    if exclude:
        urls = [u for u in urls if not re.search(exclude, u)]
    return list(dict.fromkeys(urls))  # dedupe, keep order


# --------------------------------------------------------------------------- #
# Product page extraction: JSON-LD -> microdata/OpenGraph -> CSS selectors
# --------------------------------------------------------------------------- #
def _iter_jsonld(soup: BeautifulSoup) -> Iterable[dict]:
    for tag in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(tag.string or tag.get_text() or "")
        except (json.JSONDecodeError, TypeError):
            continue
        stack = [data]
        while stack:
            node = stack.pop()
            if isinstance(node, list):
                stack.extend(node)
            elif isinstance(node, dict):
                yield node
                if "@graph" in node:
                    stack.append(node["@graph"])


def _is_type(node: dict, name: str) -> bool:
    t = node.get("@type")
    return name in t if isinstance(t, list) else t == name


def _name_of(value) -> str:
    if isinstance(value, dict):
        return clean(value.get("name", ""))
    if isinstance(value, list) and value:
        return _name_of(value[0])
    return clean(value)


def extract_jsonld(soup: BeautifulSoup, p: Product) -> None:
    for node in _iter_jsonld(soup):
        if not _is_type(node, "Product"):
            continue
        p.title = p.title or clean(node.get("name"))
        p.sku = p.sku or clean(node.get("sku"))
        p.mpn = p.mpn or clean(node.get("mpn"))
        p.gtin = p.gtin or clean(next((node[k] for k in ("gtin", "gtin13", "gtin12", "gtin14", "gtin8") if node.get(k)), ""))
        p.brand = p.brand or _name_of(node.get("brand"))
        p.category = p.category or _name_of(node.get("category"))
        p.description = p.description or clean(node.get("description"))[:500]
        img = node.get("image")
        p.image = p.image or (img[0] if isinstance(img, list) and img else img if isinstance(img, str) else "")
        offers = node.get("offers")
        if isinstance(offers, list) and offers:
            offers = offers[0]
        if isinstance(offers, dict):
            raw = offers.get("price") or offers.get("lowPrice")
            if p.price is None and raw is not None:
                p.price, cur = parse_price(raw)
                p.currency = p.currency or clean(offers.get("priceCurrency")) or cur
            p.availability = p.availability or clean(offers.get("availability")).rsplit("/", 1)[-1]
        break


def extract_meta(soup: BeautifulSoup, p: Product) -> None:
    def meta(*names):
        for n in names:
            tag = soup.find("meta", attrs={"property": n}) or soup.find("meta", attrs={"itemprop": n}) \
                or soup.find("meta", attrs={"name": n})
            if tag and tag.get("content"):
                return clean(tag["content"])
        return ""

    p.title = p.title or meta("og:title") or clean(soup.title.string if soup.title else "")
    if p.price is None:
        raw = meta("product:price:amount", "og:price:amount", "price")
        if raw:
            p.price, _ = parse_price(raw)
    p.currency = p.currency or meta("product:price:currency", "og:price:currency", "priceCurrency")
    p.image = p.image or meta("og:image")
    p.description = p.description or meta("og:description", "description")[:500]
    p.brand = p.brand or meta("product:brand")


def _select_value(soup: BeautifulSoup, spec: str) -> str:
    """'css selector' or 'css selector@attr' (e.g. 'meta[itemprop=price]@content')."""
    attr = None
    m = re.match(r"^(.*)@([A-Za-z_-]+)$", spec)
    if m:
        spec, attr = m.group(1).strip(), m.group(2)
    el = soup.select_one(spec)
    if el is None:
        return ""
    return clean(el.get(attr, "")) if attr else clean(el.get_text(" "))


def extract_selectors(soup: BeautifulSoup, p: Product, selectors: dict) -> None:
    """CSS selectors from the site config override anything auto-detected."""
    for field, spec in selectors.items():
        if field not in PRODUCT_FIELDS:
            continue
        val = _select_value(soup, spec)
        if not val:
            continue
        if field == "price":
            price, cur = parse_price(val)
            if price is not None:
                p.price = price
                p.currency = p.currency or cur
        else:
            setattr(p, field, val)


def parse_product_page(url: str, html: str, site: dict) -> Product | None:
    soup = BeautifulSoup(html, "html.parser")
    p = Product(url=url, scraped_at=datetime.now(timezone.utc).isoformat(timespec="seconds"))
    extract_selectors(soup, p, site.get("selectors", {}))     # explicit config wins
    extract_jsonld(soup, p)
    extract_meta(soup, p)
    if p.price is not None and not p.currency:
        p.currency = site.get("currency", "")
    if not p.title or p.price is None:
        return None  # not a product page (or nothing useful found)
    return p


# --------------------------------------------------------------------------- #
# Scrape command
# --------------------------------------------------------------------------- #
def scrape_site(site: dict, limit: int | None = None) -> list[Product]:
    fetcher = Fetcher(delay=float(site.get("delay", 1.5)),
                      respect_robots=site.get("respect_robots", True),
                      headers=site.get("headers"))
    urls = discover_product_urls(fetcher, site)
    if limit:
        urls = urls[:limit]
    log.info("%d candidate product URLs", len(urls))
    products: list[Product] = []
    for i, url in enumerate(urls, 1):
        r = fetcher.get(url)
        if r is None:
            continue
        p = parse_product_page(url, r.text, site)
        if p:
            products.append(p)
        else:
            log.debug("No product data on %s", url)
        if i % 25 == 0 or i == len(urls):
            log.info("  scraped %d/%d pages, %d products", i, len(urls), len(products))
    return products


def write_products(products: list[Product], path: Path) -> None:
    with path.open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=PRODUCT_FIELDS)
        w.writeheader()
        for p in products:
            w.writerow(asdict(p))


def read_products(path: Path) -> list[Product]:
    out = []
    with path.open(newline="", encoding="utf-8-sig") as f:
        for row in csv.DictReader(f):
            price = row.get("price")
            row["price"] = float(price) if price not in (None, "") else None
            out.append(Product(**{k: row.get(k, "") if k != "price" else row["price"] for k in PRODUCT_FIELDS}))
    return out


# --------------------------------------------------------------------------- #
# Matching
# --------------------------------------------------------------------------- #
@dataclass
class Match:
    target: Product | None
    method: str      # gtin / mpn / sku / fuzzy / none
    score: float     # 0-100
    status: str      # match / review / none


def _ids(p: Product) -> list[str]:
    vals = [norm_id(p.gtin), norm_id(p.mpn), norm_id(p.sku)]
    return [v for v in vals if len(v) >= 4]


def _digit_tokens(title: str) -> set[str]:
    """Numbers in a title, ignoring units ('5m' and '5 metre' both give '5')."""
    return set(re.findall(r"\d+(?:\.\d+)?", norm_title(title)))


class Matcher:
    def __init__(self, targets: list[Product], threshold: float = 85, review: float = 70):
        self.targets = targets
        self.threshold = threshold
        self.review = review
        self.id_index: dict[str, list[int]] = {}
        for i, t in enumerate(targets):
            for v in _ids(t):
                self.id_index.setdefault(v, []).append(i)
        self.titles = [norm_title(f"{t.brand} {t.title}" if t.brand and t.brand.lower() not in t.title.lower() else t.title)
                       for t in targets]

    def find(self, src: Product) -> Match:
        # 1. exact identifier match (any of GTIN/MPN/SKU against any of the target's)
        for field in ("gtin", "mpn", "sku"):
            v = norm_id(getattr(src, field))
            if len(v) >= 4 and v in self.id_index:
                idx = self.id_index[v]
                best = min(idx, key=lambda i: abs((self.targets[i].price or 0) - (src.price or 0)))
                return Match(self.targets[best], field, 100.0, "match")
        for v in _ids(src):  # cross-field, e.g. our SKU == their MPN
            if v in self.id_index:
                return Match(self.targets[self.id_index[v][0]], "id", 98.0, "match")

        # 2. fuzzy title match with sanity checks on brand and model numbers
        if not self.targets:
            return Match(None, "none", 0.0, "none")
        q = norm_title(f"{src.brand} {src.title}" if src.brand and src.brand.lower() not in src.title.lower() else src.title)
        cands = process.extract(q, self.titles, scorer=fuzz.token_set_ratio, limit=5)
        best_i, best_score = None, 0.0
        src_digits = _digit_tokens(src.title)
        for _, base, i in cands:
            t = self.targets[i]
            compact = fuzz.ratio(q.replace(" ", ""), self.titles[i].replace(" ", ""))  # 'FatMax' ~ 'Fat Max'
            score = 0.4 * base + 0.3 * fuzz.token_sort_ratio(q, self.titles[i]) + 0.3 * compact
            if src.brand and t.brand and norm_id(src.brand) != norm_id(t.brand):
                score -= 12
            tgt_digits = _digit_tokens(t.title)
            if src_digits and tgt_digits:
                overlap = len(src_digits & tgt_digits) / len(src_digits)
                score += 6 if overlap == 1 else (-18 if overlap == 0 else -6)
            if score > best_score:
                best_i, best_score = i, score
        best_score = max(0.0, min(99.0, best_score))
        if best_i is not None and best_score >= self.threshold:
            return Match(self.targets[best_i], "fuzzy", round(best_score, 1), "match")
        if best_i is not None and best_score >= self.review:
            return Match(self.targets[best_i], "fuzzy", round(best_score, 1), "review")
        return Match(None, "none", round(best_score, 1), "none")


def compare(source: list[Product], targets: dict[str, list[Product]],
            threshold: float, review: float) -> tuple[list[dict], list[str]]:
    matchers = {name: Matcher(prods, threshold, review) for name, prods in targets.items()}
    rows = []
    for s in source:
        row = {"title": s.title, "brand": s.brand, "sku": s.sku, "mpn": s.mpn, "gtin": s.gtin,
               "url": s.url, "price": s.price, "currency": s.currency}
        cheapest_name, cheapest_price = "", s.price
        for name, m in matchers.items():
            res = m.find(s)
            t = res.target
            row[f"{name}_status"] = res.status
            row[f"{name}_method"] = res.method
            row[f"{name}_score"] = res.score
            row[f"{name}_title"] = t.title if t else ""
            row[f"{name}_url"] = t.url if t else ""
            row[f"{name}_price"] = t.price if t else ""
            if t and t.price is not None and s.price is not None and (not t.currency or not s.currency or t.currency == s.currency):
                diff = round(t.price - s.price, 2)
                row[f"{name}_diff"] = diff
                row[f"{name}_diff_pct"] = round(diff / s.price * 100, 1) if s.price else ""
                if res.status == "match" and cheapest_price is not None and t.price < cheapest_price:
                    cheapest_name, cheapest_price = name, t.price
            else:
                row[f"{name}_diff"] = row[f"{name}_diff_pct"] = ""
        row["cheapest"] = cheapest_name or "source"
        rows.append(row)
    base = ["title", "brand", "sku", "mpn", "gtin", "url", "price", "currency"]
    cols = base + [f"{n}_{c}" for n in targets for c in
                   ("status", "method", "score", "title", "url", "price", "diff", "diff_pct")] + ["cheapest"]
    return rows, cols


def print_summary(rows: list[dict], names: list[str]) -> None:
    print(f"\nCompared {len(rows)} source products")
    for n in names:
        matched = [r for r in rows if r[f"{n}_status"] == "match"]
        review = sum(1 for r in rows if r[f"{n}_status"] == "review")
        cheaper = sum(1 for r in matched if isinstance(r[f"{n}_diff"], (int, float)) and r[f"{n}_diff"] < 0)
        dearer = sum(1 for r in matched if isinstance(r[f"{n}_diff"], (int, float)) and r[f"{n}_diff"] > 0)
        print(f"  {n}: {len(matched)} matched ({review} need review) | "
              f"they are cheaper on {cheaper}, dearer on {dearer}")


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def load_config(path: str) -> dict:
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def cmd_scrape(a) -> None:
    site = load_config(a.config)[a.site]
    products = scrape_site(site, a.limit)
    out = Path(a.out or f"{a.site}.csv")
    write_products(products, out)
    print(f"Saved {len(products)} products -> {out}")


def cmd_match(a) -> None:
    source = read_products(Path(a.source))
    targets = {Path(t).stem: read_products(Path(t)) for t in a.targets}
    rows, cols = compare(source, targets, a.threshold, a.review)
    write_rows(rows, cols, Path(a.out))
    print_summary(rows, list(targets))
    print(f"Saved comparison -> {a.out}")


def write_rows(rows: list[dict], cols: list[str], path: Path) -> None:
    with path.open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=cols)
        w.writeheader()
        w.writerows(rows)


def cmd_run(a) -> None:
    cfg = load_config(a.config)
    src = scrape_site(cfg[a.source], a.limit)
    write_products(src, Path(f"{a.source}.csv"))
    targets = {}
    for name in a.targets:
        prods = scrape_site(cfg[name], a.limit)
        write_products(prods, Path(f"{name}.csv"))
        targets[name] = prods
    rows, cols = compare(src, targets, a.threshold, a.review)
    write_rows(rows, cols, Path(a.out))
    print_summary(rows, list(targets))
    print(f"Saved comparison -> {a.out}")


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("-v", "--verbose", action="store_true")
    sub = ap.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("scrape", help="scrape one configured site")
    s.add_argument("--config", default="sites.json")
    s.add_argument("--site", required=True)
    s.add_argument("--out")
    s.add_argument("--limit", type=int, help="only scrape the first N product pages (for testing)")
    s.set_defaults(fn=cmd_scrape)

    def match_args(p):
        p.add_argument("--threshold", type=float, default=85, help="fuzzy score counted as a match (default 85)")
        p.add_argument("--review", type=float, default=70, help="fuzzy score flagged for manual review (default 70)")
        p.add_argument("--out", default="comparison.csv")

    m = sub.add_parser("match", help="match source CSV against target CSVs")
    m.add_argument("--source", required=True)
    m.add_argument("--targets", nargs="+", required=True)
    match_args(m)
    m.set_defaults(fn=cmd_match)

    r = sub.add_parser("run", help="scrape everything then match")
    r.add_argument("--config", default="sites.json")
    r.add_argument("--source", required=True)
    r.add_argument("--targets", nargs="+", required=True)
    r.add_argument("--limit", type=int)
    match_args(r)
    r.set_defaults(fn=cmd_run)

    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if a.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s", datefmt="%H:%M:%S")
    a.fn(a)


if __name__ == "__main__":
    main()
