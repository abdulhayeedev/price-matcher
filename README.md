# price_matcher

Scrape products from one website, scrape the same kind of data from other websites, and match them up to compare prices.

## Install

    pip install requests beautifulsoup4 rapidfuzz

## Quick start

1. Copy `sites.example.json` to `sites.json` and describe each site (see below).
2. Test on a handful of pages first:

        python price_matcher.py scrape --site mystore --limit 10

3. Scrape everything and compare:

        python price_matcher.py run --source mystore --targets rival1 rival2 --out comparison.csv

Or do it in steps (re-use the CSVs without re-scraping):

    python price_matcher.py scrape --site mystore
    python price_matcher.py scrape --site rival1
    python price_matcher.py match --source mystore.csv --targets rival1.csv --out comparison.csv

## Site config

| Key | Meaning |
|---|---|
| `sitemaps` | List of sitemap URLs (sitemap indexes and .gz are followed). Best way to find product pages. |
| `start_urls` + `product_link_selector` + `next_page_selector` | Alternative: crawl category pages, following "next page". |
| `product_urls` | Hard-coded list of product pages. |
| `url_include` / `url_exclude` | Regexes to keep/drop URLs (e.g. `"/product/"`). |
| `selectors` | CSS selectors per field: `title, price, sku, mpn, gtin, brand, availability, category, description, image`. Use `selector@attr` to read an attribute, e.g. `meta[itemprop=price]@content`. |
| `delay` | Seconds between requests (default 1.5). |
| `currency` | Fallback currency if the page doesn't state one. |
| `respect_robots` | Default `true`. |

Extraction order: your `selectors` win, then JSON-LD (`schema.org/Product`), then OpenGraph/meta tags. Most shops (WooCommerce, Shopify, Magento) already publish JSON-LD, so `selectors` is often unnecessary. To find a selector: right-click the price in your browser, Inspect, and copy the selector.

## How matching works

For each source product and each target site:

1. **Identifier match** - GTIN/EAN, then MPN, then SKU (normalised, case and punctuation ignored). Score 100.
2. **Fuzzy title match** - title (plus brand) similarity, penalised if brands differ or model/size numbers disagree.

Status per target: `match` (score >= `--threshold`, default 85), `review` (>= `--review`, default 70; check by hand), or `none`.

Output `comparison.csv` has one row per source product, and for each target: status, method, score, title, url, price, `diff` (target minus yours) and `diff_pct`, plus a `cheapest` column (only counts confirmed matches in the same currency).

## Notes

- Pages that need JavaScript to show prices will come back empty. Check "view source" for `application/ld+json`; if absent, the shop needs a headless browser (Playwright) instead.
- Be polite: keep the delay, scrape off-peak, and check each site's terms. Sites with bot protection (Cloudflare etc.) may block requests.

## Arrow Engineering vs Simply Bearings (full catalogue)

The tool now reads the stores' own product feeds itself, so no manual crawling is needed.

```
pip install -r requirements.txt
python price_matcher.py run --config sites.arrow.json --source arrow --targets simplybearings --out arrow_vs_simplybearings.csv
```

- `platform: "woocommerce"` reads `/wp-json/wc/store/v1/products` (100 per page); `"shopify"` reads `/products.json` or each collection's feed (250 per page); `"auto"` picks one.
- Output: `arrow_vs_simplybearings.csv` and `arrow_vs_simplybearings.html`. Open the HTML for a searchable, sortable table of every Arrow product with the competitor's price and the difference.
- Add more competitors by adding sites to the config and listing them after `--targets`.
- Run `--limit 50` first to test. A full Simply Bearings read is about 400 requests; Arrow's depends on its catalogue size.
