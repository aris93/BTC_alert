// research_alts.js - reproduces every alt-trade number in README.md (monitor v2).
// Run either way (needs a non-US IP for api.binance.com; ~2,100 requests, ~1-2 min):
//   * browser: open https://api.binance.com/api/v3/ping, paste this file into the console, then: await main()
//   * Node >= 18:  node -e "require('./research_alts.js').main()"
// Entry convention: buy at the BTC daily close of the alert day (crash/breakout tables) or at the close of the
// confirming 1h bar (rebound table). Outcomes over the next 72 h. Ties (target and stop inside one bar) = loss.
const BASE = 'https://api.binance.com/api/v3/klines';
const SYMS = ['BTCUSDT', 'ETHUSDT', 'SOLUSDT', 'XRPUSDT', 'DOGEUSDT', 'ADAUSDT', 'LINKUSDT', 'AVAXUSDT'];
const ALTS = SYMS.slice(1), DAY = 86400000, HOUR = 3600000;
const pct = x => Math.round(x * 1000) / 10;
const med = a => { const s = [...a].sort((x, y) => x - y), n = s.length; return n ? (n % 2 ? s[(n - 1) / 2] : (s[n / 2 - 1] + s[n / 2]) / 2) : NaN; };
const wilsonLB = (k, n) => { if (!n) return -1; const z = 1.96, p = k / n, d = 1 + z * z / n, c = (p + z * z / (2 * n)) / d; return c - z * Math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d; };
const sma = (a, n, i) => { if (i < n - 1) return NaN; let s = 0; for (let k = i - n + 1; k <= i; k++) s += a[k]; return s / n; };
const kl = async (sym, iv, start, limit) => { const r = await fetch(`${BASE}?symbol=${sym}&interval=${iv}&startTime=${start}&limit=${limit}`); if (!r.ok) throw new Error(`${sym} ${r.status}`); return r.json(); };
async function pool(items, n, fn) { const out = new Array(items.length); let k = 0; await Promise.all(Array.from({ length: n }, async () => { while (k < items.length) { const i = k++; out[i] = await fn(items[i]).catch(e => ({ err: String(e) })); } })); return out; }
async function daily(sym) { let a = [], s = Date.UTC(2017, 7, 1); for (let k = 0; k < 10; k++) { const j = await kl(sym, '1d', s, 1000); if (!j.length) break; a = a.concat(j); if (j.length < 1000) break; s = j[j.length - 1][0] + 1; }
  return { T: a.map(k => k[0]), H: a.map(k => +k[2]), L: a.map(k => +k[3]), C: a.map(k => +k[4]), V: a.map(k => +k[7]), idx: new Map(a.map((k, i) => [k[0], i])) }; }
const episodes = (n, cond, start, gap = 7) => { const out = []; let last = -1e9; for (let i = start; i < n; i++) if (cond(i)) { if (i - last > gap) out.push(i); last = i; } return out; };
const first = (p, up, dn) => { for (let b = 0; b < p.h.length; b++) { const U = p.h[b] >= up, D = p.l[b] <= -dn; if (U && D) return 'tie'; if (U) return 'up'; if (D) return 'down'; } return 'none'; };
function table(paths) { const n = paths.length, f = fn => pct(paths.filter(fn).length / n), mfe = p => Math.max(...p.h);
  return { altTrades: n, up5_3d: f(p => mfe(p) >= .05), up10_3d: f(p => mfe(p) >= .10), w5_5: f(p => first(p, .05, .05) === 'up'), w5_10: f(p => first(p, .05, .10) === 'up'),
    worstDip: pct(med(paths.map(p => Math.min(...p.l)))), ret24h: pct(med(paths.map(p => p.c[Math.floor(p.c.length / 3) - 1]))) }; }

async function main() {
  const D = {}; await Promise.all(SYMS.map(async s => { D[s] = await daily(s); }));
  const B = D.BTCUSDT, { T, C, V } = B, now = Date.now(), yrs = (T[T.length - 1] - T[0]) / (365.25 * DAY), Y1 = now - 365 * DAY;
  const day = i => new Date(T[i]).toISOString().slice(0, 10);
  // 72 h after the daily close of BTC day i, 4h bars, relative to the first bar's open
  const cache4 = new Map();
  const win4h = async (i, sy) => { const k = i + '|' + sy; if (cache4.has(k)) return cache4.get(k); const st = T[i] + DAY;
    const j = await kl(sy, '4h', st, 18); const v = (!j.length || j[0][0] !== st || j.length < 18) ? null : (e => ({ h: j.map(x => +x[2] / e - 1), l: j.map(x => +x[3] / e - 1), c: j.map(x => +x[4] / e - 1) }))(+j[0][1]);
    cache4.set(k, v); return v; };
  const altPaths = async idxs => (await pool(idxs.flatMap(i => ALTS.map(sy => [i, sy])), 10, ([i, sy]) => win4h(i, sy))).filter(p => p && !p.err);
  const out = {};

  // 1) crash triggers (alert = first daily close meeting the condition; 7-day episode gap)
  const R = (n, th) => i => C[i] / C[i - n] - 1 <= -th;
  const trig = { '20% in 3d': R(3, .2), '20% in 7d': R(7, .2), '20% in 14d': R(14, .2), '15% in 3d OR 20% in 7d': i => R(3, .15)(i) || R(7, .2)(i),
    '20% in 3d OR 20% in 14d (deployed setup)': i => R(3, .2)(i) || R(14, .2)(i) };
  out.crash = {};
  for (const [k, fn] of Object.entries(trig)) { const ev = episodes(C.length - 3, fn, 14);
    out.crash[k] = { alerts: ev.length, perYear: Math.round(ev.length / yrs * 10) / 10, last12m: ev.filter(i => T[i] >= Y1).map(day), ...table(await altPaths(ev)) }; }
  let seed = 12345; const rnd = () => (seed = (seed * 1103515245 + 12345) % 2147483648) / 2147483648;
  const rset = new Set(); while (rset.size < 150) rset.add(Math.floor(rnd() * (C.length - 4)));
  out.randomDay = table(await altPaths([...rset]));

  // 2) rebound confirmation after the deployed setup (1h bars from the trigger day, 500 h)
  const ev = episodes(C.length, trig['20% in 3d OR 20% in 14d (deployed setup)'], 14);
  const H1 = await pool(ev.flatMap(i => SYMS.map(sy => [i, sy])), 8, async ([i, sy]) => { const j = await kl(sy, '1h', T[i], 500); return { i, sy, d: (!j.length || j[0][0] !== T[i]) ? null : { t: j.map(k => k[0]), h: j.map(k => +k[2]), l: j.map(k => +k[3]), c: j.map(k => +k[4]) } }; });
  const E = ev.map(i => { const b = H1.find(x => x.i === i && x.sy === 'BTCUSDT').d; if (!b) return null; const A = {};
    for (const sy of ALTS) { const a = H1.find(x => x.i === i && x.sy === sy).d; if (!a) continue; const m = new Map(a.t.map((x, k) => [x, k]));
      A[sy] = { c: b.t.map(x => m.has(x) ? a.c[m.get(x)] : NaN), h: b.t.map(x => m.has(x) ? a.h[m.get(x)] : NaN), l: b.t.map(x => m.has(x) ? a.l[m.get(x)] : NaN) }; }
    let h0 = -1; for (let k = 0; k < 24; k++) if (b.c[k] / C[i - 3] - 1 <= -.2 || b.c[k] / C[i - 14] - 1 <= -.2) { h0 = k; break; }
    return h0 < 0 ? null : { i, t: b.t, b, A, h0 }; }).filter(Boolean);
  const confirm = (e, s, cb, ca) => { let mb = Infinity; const ma = {}; for (const sy in e.A) ma[sy] = Infinity;
    for (let k = s; k < Math.min(e.t.length, s + 337); k++) { mb = Math.min(mb, e.b.c[k]); for (const sy in e.A) if (!isNaN(e.A[sy].c[k])) ma[sy] = Math.min(ma[sy], e.A[sy].c[k]);
      if (k === s) continue; const ab = Object.keys(e.A).map(sy => e.A[sy].c[k] / ma[sy] - 1).filter(x => !isNaN(x));
      if (e.b.c[k] / mb - 1 >= cb && (ca <= 0 || (ab.length && med(ab) >= ca))) return { k, low: mb }; } return null; };
  const paths1h = (e, k) => Object.keys(e.A).map(sy => { const a = e.A[sy], en = a.c[k]; if (isNaN(en) || k + 72 >= e.t.length) return null;
    return { h: a.h.slice(k + 1, k + 73).map(x => x / en - 1), l: a.l.slice(k + 1, k + 73).map(x => x / en - 1), c: a.c.slice(k + 1, k + 73).map(x => x / en - 1) }; }).filter(Boolean);
  const done = E.filter(e => e.h0 + 337 + 72 < e.t.length);
  out.rebound = { events: done.length, atCrashTrigger: table(done.flatMap(e => paths1h(e, e.h0))) };
  for (const [cb, ca] of [[.03, .05], [0, .05], [.03, 0], [.05, .05], [.03, .08], [.08, 0], [.08, .08]]) {
    const ks = done.map(e => [e, confirm(e, e.h0, cb, ca)]).filter(x => x[1]);
    out.rebound[`BTC +${cb * 100}% & alts +${ca * 100}%`] = { confirmed: ks.length, medHoursToConfirm: med(ks.map(([e, c]) => c.k - e.h0)), ...table(ks.flatMap(([e, c]) => paths1h(e, c.k))) }; }
  const fails = [], second = [];
  for (const e of done) { const c1 = confirm(e, e.h0, .03, .05); if (!c1) continue; const f = e.b.c.findIndex((x, q) => q > c1.k && q <= c1.k + 168 && x < c1.low);
    if (f > 0) { fails.push(day(e.i)); const c2 = confirm(e, f, .03, .05); if (c2) second.push(...paths1h(e, c2.k)); } }
  out.rebound.failures = { newBtcLowWithin7d: `${fails.length}/${done.length}`, secondEntryAfterFailure: table(second) };

  // 3) breakout: deployed rule, plain breakout, 72-variant walk-forward
  const bo = v => episodes(C.length - 3, i => { const w = C.slice(i - v.N, i), hi = Math.max(...w), lo = Math.min(...w);
    return hi / lo - 1 <= v.W && C[i] > hi * (1 + v.m) && (!v.vol || V[i] >= 1.5 * sma(V, 20, i - 1)) && (!v.tr || C[i] > sma(C, 200, i)); }, 200);
  const altMfe = (i, n) => ALTS.map(sy => { const d = D[sy], j = d.idx.get(T[i]); return (j === undefined || d.T[j + n] !== T[i] + n * DAY) ? null : Math.max(...d.H.slice(j + 1, j + n + 1)) / d.C[j] - 1; }).filter(x => x !== null);
  const deployed = { N: 21, W: .15, vol: 1, tr: 1, m: .02 }, depEv = bo(deployed);
  const d7 = depEv.flatMap(i => altMfe(i, 7));
  out.breakout = { deployed: { alerts: depEv.length, perYear: Math.round(depEv.length / yrs * 10) / 10, last12m: depEv.filter(i => T[i] >= Y1).map(day), ...table(await altPaths(depEv)), up10_7d: pct(d7.filter(x => x >= .1).length / d7.length),
    failedWithin3d: depEv.filter(i => { const hi = Math.max(...C.slice(i - 21, i)); return [1, 2, 3].some(d => C[i + d] < hi); }).map(day) } };
  out.breakout.plain_N21_W10 = { alerts: bo({ N: 21, W: .10, vol: 0, tr: 0, m: 0 }).length, ...table(await altPaths(bo({ N: 21, W: .10, vol: 0, tr: 0, m: 0 }))) };
  const variants = []; for (const N of [14, 21, 30]) for (const W of [.08, .10, .15]) for (const vol of [0, 1]) for (const tr of [0, 1]) for (const m of [0, .02]) variants.push({ N, W, vol, tr, m });
  for (const v of variants) v.ev = bo(v).map(i => ({ i, ok: (x => x.length ? med(x) >= .05 : null)(altMfe(i, 3)), m3: altMfe(i, 3) })).filter(x => x.ok !== null);
  const wf = [], oos = [], oosAlt = [];
  for (let Y = 2020; Y <= new Date(now).getUTCFullYear(); Y++) { const y0 = Date.UTC(Y, 0, 1), y1 = Date.UTC(Y + 1, 0, 1); let best = null;
    for (const v of variants) { const tr = v.ev.filter(x => T[x.i] + 3 * DAY < y0), k = tr.filter(x => x.ok).length; if (tr.length < 5) continue; const lb = wilsonLB(k, tr.length);
      if (!best || lb > best.lb || (lb === best.lb && tr.length > best.n)) best = { v, lb, n: tr.length }; }
    const te = best.v.ev.filter(x => T[x.i] >= y0 && T[x.i] < y1); te.forEach(x => { oos.push(x.ok); oosAlt.push(...x.m3); });
    wf.push(`${Y}: N${best.v.N} W${best.v.W * 100}% vol${best.v.vol} trend${best.v.tr} margin${best.v.m * 100}% -> ${te.filter(x => x.ok).length}/${te.length}`); }
  let bk = 0, bn = 0; const b3 = []; for (let i = 0; i < C.length - 4; i++) { if (T[i] < Date.UTC(2020, 0, 1)) continue; const x = altMfe(i, 3); if (!x.length) continue; bn++; if (med(x) >= .05) bk++; b3.push(...x); }
  out.breakout.walkForward = { picks: wf, oosEvents: `${oos.filter(Boolean).length}/${oos.length}`, oosAltUp5_3d: pct(oosAlt.filter(x => x >= .05).length / oosAlt.length),
    randomDayEventRate: pct(bk / bn), randomDayAltUp5_3d: pct(b3.filter(x => x >= .05).length / b3.length) };
  console.log(JSON.stringify(out, null, 1));
  return out;
}
if (typeof module !== 'undefined') module.exports = { main };
