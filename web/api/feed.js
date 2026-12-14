// Fetches ONE page of a store's public product feed and returns it in a common shape.
// Supports WooCommerce (Store API) and Shopify (/products.json). The browser loops over pages.
const dns = require('dns').promises;
const net = require('net');
const cheerio = require('cheerio');

const UA = 'Mozilla/5.0 (compatible; PriceCompareBot/1.0)';

function isPrivateIp(ip) {
  if (net.isIPv4(ip)) {
    const [a, b] = ip.split('.').map(Number);
    return a === 10 || a === 127 || a === 0 || (a === 169 && b === 254) ||
      (a === 172 && b >= 16 && b <= 31) || (a === 192 && b === 168) || a >= 224;
  }
  const l = ip.toLowerCase();
  return l === '::1' || l === '::' || l.startsWith('fc') || l.startsWith('fd') || l.startsWith('fe80') || l.startsWith('::ffff:');
}

async function safeOrigin(raw) {
  let u;
  try { u = new URL(/^https?:\/\//i.test(raw) ? raw : 'https://' + raw); } catch { throw new Error('Invalid URL'); }
  if (!/^https?:$/.test(u.protocol)) throw new Error('Only http(s) URLs');
  if (u.hostname === 'localhost' || !u.hostname.includes('.')) throw new Error('Host not allowed');
  const addrs = await dns.lookup(u.hostname, { all: true });
  if (!addrs.length || addrs.some(a => isPrivateIp(a.address))) throw new Error('Host not allowed');
  return u.origin;
}

async function get(url) {
  const r = await fetch(url, { headers: { 'User-Agent': UA, Accept: 'application/json' }, redirect: 'follow', signal: AbortSignal.timeout(15000) });
  return r;
}

function xtOf(p) {
  const a = {};
  for (const x of p.attributes || []) a[x.name] = (x.terms && x.terms[0] && x.terms[0].name) || '';
  const g = re => { for (const k in a) if (re.test(k)) return a[k]; return ''; };
  const d = g(/^Bore Diameter/), D = g(/^Outer Diameter/), B = g(/^Width/);
  if (!(d && D && B)) return '';
  return d + 'x' + D + 'x' + B + 'mm ' + g(/Seal/) + ' ' + g(/Clearance/) + ' ' + ((p.categories && p.categories[0] && p.categories[0].name) || '');
}

async function woo(origin, page, cat) {
  const r = await get(`${origin}/wp-json/wc/store/v1/products?per_page=100&page=${page}${cat ? '&category=' + encodeURIComponent(cat) : ''}`);
  if (!r.ok) throw new Error('HTTP ' + r.status);
  let data;
  try { data = await r.json(); } catch { return null; }
  if (!Array.isArray(data)) return null;
  const totalPages = Number(r.headers.get('x-wp-totalpages')) || null;
  const total = Number(r.headers.get('x-wp-total')) || null;
  const products = data.map(p => {
    const minor = p.prices && p.prices.currency_minor_unit != null ? p.prices.currency_minor_unit : 2;
    const raw = p.prices ? Number(p.prices.price) : NaN;
    return {
      sku: p.sku || '',
      title: (p.name || '').replace(/&amp;/g, '&').replace(/&#8211;|&#8217;|&#038;/g, ' '),
      brand: (p.brands && p.brands[0] && p.brands[0].name) || '',
      category: (p.categories && p.categories[0] && p.categories[0].name) || '',
      price: isFinite(raw) ? raw / Math.pow(10, minor) : 0,
      xt: xtOf(p),
      url: p.permalink || ''
    };
  });
  return { platform: 'woocommerce', products, pageSize: 100, totalPages, total, currency: data[0] && data[0].prices && data[0].prices.currency_code || '' };
}

async function shopify(origin, page, collection) {
  const path = collection ? `/collections/${encodeURIComponent(collection)}/products.json` : '/products.json';
  const r = await get(`${origin}${path}?limit=250&page=${page}`);
  if (!r.ok) throw new Error('HTTP ' + r.status);
  let data;
  try { data = await r.json(); } catch { return null; }
  if (!data || !Array.isArray(data.products)) return null;
  const products = data.products.map(p => {
    const vs = p.variants || [];
    const prices = vs.map(v => parseFloat(v.price)).filter(x => x > 0);
    return {
      sku: (vs[0] && vs[0].sku) || '',
      title: p.title || '',
      brand: p.vendor || '',
      category: p.product_type || '',
      price: prices.length ? Math.min(...prices) : 0,
      url: `${origin}/products/${p.handle}`
    };
  });
  return { platform: 'shopify', products, pageSize: 250, totalPages: null, total: null, currency: '' };
}


// ---- RS Components (uk.rs-online.com): read ONE category page per request; no workarounds, stops on any block ----
const RSH = /^uk\.rs-online\.com$/i;
async function rscomponents(rawUrl, page) {
  const u = new URL(rawUrl);
  if (!u.pathname.startsWith('/web/c/')) throw new Error('Paste an RS category page link (it starts with https://uk.rs-online.com/web/c/)');
  const url = u.origin + u.pathname + (page > 1 ? '?pn=' + page : '');
  const r = await fetch(url, { headers: { 'User-Agent': UA, Accept: 'text/html' }, redirect: 'follow', signal: AbortSignal.timeout(15000) });
  const html = await r.text();
  if ([401, 403, 429, 503].includes(r.status) || /access denied|captcha|unusual traffic|verify you are/i.test(html.slice(0, 4000))) {
    throw new Error('RS Components did not serve the page (HTTP ' + r.status + '). This looks like a bot check or rate limit (verification), so the read was stopped.');
  }
  if (!r.ok) throw new Error('HTTP ' + r.status);
  const $ = cheerio.load(html);
  const products = [];
  $('[data-testid=product-tile-item]').each((_, el) => {
    const c = $(el);
    const a = c.find('[data-testid=product-card-title-link]').first();
    const title = a.text().replace(/\s+/g, ' ').trim();
    const href = a.attr('href');
    if (!title || !href) return;
    let brand = '', stock = '';
    c.find('li').each((_, li) => {
      const l = $(li), label = l.find('span').first().text().trim(), val = (l.find('span[title]').last().attr('title') || '').trim();
      if (/^brand$/i.test(label)) brand = val;
      if (/^rs stock no/i.test(label)) stock = val;
    });
    const pm = /£\s*([\d,]+\.\d\d)/.exec(c.find('[data-testid=product-card-price-value]').first().text());
    const nm = /Subtotal\s*\(\s*1\s+[a-z ]+?\s+of\s+(\d+)\s+units?\s*\)/i.exec(c.text().replace(/\s+/g, ' '));
    const per = nm ? Math.max(1, parseInt(nm[1], 10)) : 1;
    products.push({
      sku: stock, brand, category: '',
      title: brand && !title.toUpperCase().startsWith(brand.toUpperCase() + ' ') ? brand + ' ' + title : title,
      price: pm ? Math.round(parseFloat(pm[1].replace(/,/g, '')) / per * 10000) / 10000 : 0,
      url: new URL(href, url).href
    });
  });
  if (!products.length) throw new Error('RS Components returned no products on this page. It may be a category menu (open a sub-category link) or a bot check, so the read was stopped (verification).');
  const mt = /([\d,]+)\s+Results/i.exec($('body').text());
  return { platform: 'html', products, pageSize: 20, totalPages: null, total: mt ? Number(mt[1].replace(/,/g, '')) : null, currency: 'GBP', done: true, single: true, origin: u.origin };
}

// ---- Bearing Boys (custom shop, no feed): read one category listing page at a time ----
const BB = /^(?:www\.)?bearingboys\.co\.uk$/i;
function bbPageUrl(raw, page) {
  const u = new URL(raw);
  const p = u.pathname.replace(/-\d+-s$/, '');
  if (!/-c$/.test(p)) throw new Error('Paste a Bearing Boys category link (the address ends in -c)');
  return u.origin + (page > 1 ? p + '-' + page + '-s' : p);
}
async function bearingboys(rawUrl, page) {
  const url = bbPageUrl(rawUrl, page);
  const r = await fetch(url, { headers: { 'User-Agent': UA, Accept: 'text/html' }, redirect: 'follow', signal: AbortSignal.timeout(15000) });
  const html = await r.text();
  if (r.status === 405 || /Human Verification/i.test(html.slice(0, 3000))) throw new Error('Bearing Boys asked for human verification, so the crawl was stopped. Try again later or use a smaller category.');
  if (!r.ok) throw new Error('HTTP ' + r.status);
  const $ = cheerio.load(html);
  const products = [];
  $('.productbox').each((_, el) => {
    const b = $(el);
    const a = b.find('.product_title a').first();
    const title = a.text().replace(/\s+/g, ' ').trim();
    const href = a.attr('href');
    if (!title || !href) return;
    let brand = '';
    b.find('.product_attributes_attribute').each((_, at) => {
      const t = $(at);
      if (/^brand$/i.test(t.find('b').first().text().trim())) brand = t.clone().children('b').remove().end().text().replace(/\s+/g, ' ').trim();
    });
    const m = /£\s*([\d,]+\.\d\d)/.exec(b.find('.product_pricing_price').first().text());
    products.push({
      sku: '', brand, category: '',
      title: brand && !title.toUpperCase().startsWith(brand.toUpperCase() + ' ') ? brand + ' ' + title : title,
      price: m ? parseFloat(m[1].replace(/,/g, '')) : 0,
      url: new URL(href, url).href
    });
  });
  const subcats = [];
  if (!products.length) {
    const seen = new Set(), self = new URL(url).pathname, hn = new URL(url).hostname.replace(/^www\./, '');
    $('.category_container a, .categorycontent a').each((_, el) => {
      try {
        const u = new URL($(el).attr('href') || '', url); u.hash = ''; u.search = '';
        if (u.hostname.replace(/^www\./, '') !== hn || !/-c$/.test(u.pathname) || u.pathname === self) return;
        if (!seen.has(u.href)) { seen.add(u.href); subcats.push(u.href); }
      } catch {}
    });
  }
  if (page === 1 && !products.length && !subcats.length) {
    const ttl = $('title').first().text().replace(/\s+/g, ' ').trim().slice(0, 80);
    const txt = $('body').text().replace(/\s+/g, ' ').trim().slice(0, 160);
    throw new Error('Bearing Boys returned an unexpected page, possibly a human verification or rate limit, so the crawl was stopped. Page title: "' + ttl + '". Starts: "' + txt + '"');
  }
  const hasNext = $('a').toArray().some(a => /^\s*next\s*$/i.test($(a).text()));
  const mt = /(\d[\d,]*)\s+products/i.exec(html);
  return { platform: 'html', products, pageSize: 50, totalPages: null, total: mt ? Number(mt[1].replace(/,/g, '')) : null, currency: 'GBP', done: !hasNext || !products.length, subcats, delayMs: 1200, origin: new URL(url).origin };
}

module.exports = async (req, res) => {
  res.setHeader('Cache-Control', 'no-store');
  try {
    const q = req.query || {};
    const page = Math.max(1, parseInt(q.page || '1', 10));
    const origin = await safeOrigin(String(q.url || ''));
    const cm = /\/collections\/([^/?#]+)/.exec(String(q.url || ''));
    const collection = cm ? cm[1] : '';
    const pc = /\/product-category\/([^?#]+)/.exec(String(q.url || ''));
    const wcat = pc ? pc[1].split('/').filter(Boolean).pop() : '';
    if (RSH.test(new URL(origin).hostname)) {
      try { return res.status(200).json({ ...(await rscomponents(String(q.url), page)), page }); }
      catch (e) { return res.status(page > 1 ? 502 : 422).json({ error: e.message }); }
    }
    if (BB.test(new URL(origin).hostname)) {
      try { return res.status(200).json({ ...(await bearingboys(String(q.url), page)), page }); }
      catch (e) { return res.status(page > 1 ? 502 : 422).json({ error: e.message }); }
    }
    if (q.list === 'collections') {
      const found = [];
      for (let p = 1; p <= 10; p++) {
        const r = await get(`${origin}/collections.json?limit=250&page=${p}`);
        if (!r.ok) { if (p === 1) throw new Error('HTTP ' + r.status); break; }
        const j = await r.json();
        if (!j.collections || !j.collections.length) break;
        found.push(...j.collections.map(c => ({ handle: c.handle, count: c.products_count || 0 })));
        if (j.collections.length < 250) break;
      }
      return res.status(200).json({ collections: found });
    }
    let platform = String(q.platform || 'auto');
    // Some hosts only answer on www or only on the bare domain: ask both, use the first that works
    const h = new URL(origin).hostname;
    const alt = origin.replace(h, h.startsWith('www.') ? h.slice(4) : 'www.' + h);
    const read = async (o) => {
      const errs = [];
      let r = null;
      if (!collection && (platform === 'woocommerce' || platform === 'auto')) { try { r = await woo(o, page, wcat); } catch (e) { errs.push('woo ' + e.message); } }
      if (!r && !wcat && (platform === 'shopify' || platform === 'auto')) { try { r = await shopify(o, page, collection); } catch (e) { errs.push('shopify ' + e.message); } }
      if (!r) throw new Error(errs.join('; ') || 'no feed');
      r.origin = o;
      return r;
    };
    let out = null, why = '';
    try { out = await Promise.any(q.exact ? [read(origin)] : [read(origin), read(alt)]); } catch (e) { why = (e.errors || []).map(x => x.message).join(' | '); }
    if (!out) {
      if (page > 1) return res.status(502).json({ error: 'Page ' + page + ' failed: ' + why });
      return res.status(422).json({ error: 'Could not read a product feed (' + why + '). Only WooCommerce and Shopify sites are supported.' });
    }
    const done = out.products.length < out.pageSize || (out.totalPages && page >= out.totalPages);
    res.status(200).json({ ...out, page, done: !!done });
  } catch (e) {
    res.status(500).json({ error: String(e.message || e) });
  }
};
