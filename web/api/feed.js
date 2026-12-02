// Fetches ONE page of a store's public product feed and returns it in a common shape.
// Supports WooCommerce (Store API) and Shopify (/products.json). The browser loops over pages.
const dns = require('dns').promises;
const net = require('net');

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

async function woo(origin, page) {
  const r = await get(`${origin}/wp-json/wc/store/v1/products?per_page=100&page=${page}`);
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

module.exports = async (req, res) => {
  res.setHeader('Cache-Control', 'no-store');
  try {
    const q = req.query || {};
    const page = Math.max(1, parseInt(q.page || '1', 10));
    const origin = await safeOrigin(String(q.url || ''));
    const cm = /\/collections\/([^/?#]+)/.exec(String(q.url || ''));
    const collection = cm ? cm[1] : '';
    let platform = String(q.platform || 'auto');
    // Some hosts only answer on www or only on the bare domain: ask both, use the first that works
    const h = new URL(origin).hostname;
    const alt = origin.replace(h, h.startsWith('www.') ? h.slice(4) : 'www.' + h);
    const read = async (o) => {
      const errs = [];
      let r = null;
      if (!collection && (platform === 'woocommerce' || platform === 'auto')) { try { r = await woo(o, page); } catch (e) { errs.push('woo ' + e.message); } }
      if (!r && (platform === 'shopify' || platform === 'auto')) { try { r = await shopify(o, page, collection); } catch (e) { errs.push('shopify ' + e.message); } }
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
