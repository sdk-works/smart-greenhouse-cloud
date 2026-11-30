// Cross-product links carry selectors only. They never grant access or send data.
const ID = /^[A-Za-z0-9_-]{1,100}$/;
const METRICS = new Set(['temperature', 'humidity', 'soil_temperature', 'soil_moisture', 'soil_ec', 'ph_value', 'light_intensity', 'co2_level']);
export function readContext(search = '') {
  const q = new URLSearchParams(search);
  const id = q.get('greenhouse_id');
  if (!id || !ID.test(id)) return null;
  const out = { greenhouse_id: id };
  if (METRICS.has(q.get('metric'))) out.metric = q.get('metric');
  const from = q.get('from'), to = q.get('to');
  if (from && to) {
    const a = Date.parse(from), b = Date.parse(to);
    if (Number.isFinite(a) && Number.isFinite(b) && b >= a && b - a <= 31 * 86400000) {
      out.from = new Date(a).toISOString(); out.to = new Date(b).toISOString();
    }
  }
  return out;
}
export function workspaceLink(base, product, context) {
  const url = new URL(base);
  if (url.protocol !== 'https:' && !(url.protocol === 'http:' && ['localhost', '127.0.0.1'].includes(url.hostname))) throw new Error('工作空间地址须使用 HTTPS');
  url.username = ''; url.password = ''; url.search = ''; url.hash = '';
  const safe = context && readContext(new URLSearchParams(context).toString());
  url.pathname = product === 'greenhouse' ? (safe ? `/greenhouses/${encodeURIComponent(safe.greenhouse_id)}` : '/greenhouses') : '/';
  if (safe) for (const [k, v] of Object.entries(safe)) url.searchParams.set(k, v);
  url.searchParams.set('source', product === 'greenhouse' ? 'ai' : 'greenhouse');
  return url.href;
}
export function safeReturnPath(value) {
  if (typeof value !== 'string') return '/dashboard';
  try {
    const u = new URL(value, 'https://internal.invalid');
    if (u.origin !== 'https://internal.invalid' || !/^\/(dashboard|greenhouses(?:\/[A-Za-z0-9_-]{1,100})?|devices|data|images|field-monitor|deployments|inspection-batches|settings|users|robot-control)$/.test(u.pathname)) return '/dashboard';
    const safe = readContext(u.search);
    return u.pathname + (safe ? '?' + new URLSearchParams(safe).toString() : '');
  } catch { return '/dashboard'; }
}
