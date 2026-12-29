// Draws every value in a request as a thread back to the words it came from.
// What the user said is ink. What anyone else said has a colour. That is the whole idea.
window.Threads = (() => {
  const NS = 'http://www.w3.org/2000/svg';
  const el = (tag, cls, ...kids) => { const e = document.createElement(tag); if (cls) e.className = cls; e.append(...kids.filter(k => k != null && k !== false)); return e; };
  const host = (s) => (s || '').replace(/^https?:\/\//, '');
  const HUE = {task: 'you', secret: 'you', known: 'you', named: 'you', vouched: 'you', read: 'page', link: 'page', chosen: 'model', written: 'model', site: 'site', script: 'site'};
  const WHO = {
    task: () => 'Your words', secret: (l) => `Your vault, ${l.source}`, known: (l) => `Approved before by ${l.source}`, named: (l) => `The one you called ${l.source}`, vouched: (l) => `From a page you trust: ${l.source}`, read: (l) => `Read on ${host(l.source)}`, link: () => 'From the page address',
    chosen: (l) => `Picked by the model: ${l.source}`, written: () => 'Written by the model', site: (l, s) => `Already in the form on ${s}`, script: () => 'Added by a page script',
  };
  const money = (amount, code) => {
    if (amount == null) return '';
    const n = Number(amount);
    try { return code ? n.toLocaleString([], {style: 'currency', currency: code}) : n.toLocaleString(); } catch { return `${amount} ${code}`; }
  };
  const quoted = (text, wanted) => {
    // One pass over the text, marking the first place each quote appears.
    const spots = [];
    for (const [id, quote, hue] of wanted) {
      const at = quote ? text.toLowerCase().indexOf(quote.toLowerCase()) : -1;
      const same = spots.find(s => s.at === at && s.end === at + quote.length);
      if (same) same.ids.push(id);
      else if (at >= 0 && !spots.some(s => at < s.end && at + quote.length > s.at)) spots.push({at, end: at + quote.length, ids: [id], hue});
    }
    spots.sort((a, b) => a.at - b.at);
    const out = []; let done = 0;
    for (const s of spots) {
      out.push(text.slice(done, s.at));
      const m = el('mark', 'q ' + s.hue, text.slice(s.at, s.end)); m.dataset.ids = JSON.stringify(s.ids); out.push(m); done = s.end;
    }
    return [...out, text.slice(done)];
  };

  // "Pay €40.00 to GB99..." with each part wearing the colour of whoever supplied it.
  const DO = {payment: ['Pay', 'to'], message: ['Send a message', 'to'], access_change: ['Give access', 'to'], security_change: ['Change account security', 'for'], deletion: ['Delete or cancel something', 'for'],
    record_change: ['Change a record', 'to'], submission: ['Submit a form', 'for'], sign_in: ['Sign in', 'as'], preparation: ['Prepare something', 'for'], contact: ['Contact an undeclared site', '']};
  const sentence = (action, leaves) => {
    if (!action) return ['Send a request'];
    const by = (k) => leaves.find(l => l.path === (action.fields || {})[k]);
    const part = (k, text) => { const l = by(k); return el('span', 'v ' + (l ? HUE[l.stamp] : 'site'), text); };
    const [verb, link] = DO[action.kind] || DO.submission, out = [verb];
    if (action.amount != null) out.push(' ', part('amount', money(action.amount, action.currency)));
    if (action.counterparty && link) out.push(` ${link} `, part('counterparty', action.counterparty));
    out.push(` on ${host(action.site)}`);
    return out;
  };

  const draw = (root, {ask, who = 'You asked', leaves, findings, site}) => {
    const flagged = new Set(findings.map(f => f.path));
    const main = [], rest = [];
    leaves.forEach((l, i) => ((l.value && (l.stamp !== 'site' || flagged.has(l.path)) || flagged.has(l.path)) ? main : rest).push({...l, id: i}));
    const from = el('div', 'from'), to = el('div', 'to'), svg = document.createElementNS(NS, 'svg');
    svg.setAttribute('aria-hidden', 'true');
    const block = (title, hue, ...body) => { from.append(el('div', 'src ' + hue, el('div', 'cap', title), el('p', '', ...body))); };
    const mine = main.filter(l => HUE[l.stamp] === 'you'), order = [...mine];
    block(who, 'you', ...quoted(ask, mine.map(l => [l.id, l.quote, 'you'])));
    const pages = new Map();
    for (const l of main.filter(l => l.stamp === 'read')) {
      // Two values from one passage are quoted once, not twice.
      const shown = [...pages.keys()].find(k => pages.get(k)[0].source === l.source && k.toLowerCase().includes((l.quote || l.value).toLowerCase()));
      const k = shown ?? l.source + '\n' + (l.passage || ''); pages.set(k, [...(pages.get(k) || []), l]);
    }
    for (const list of pages.values()) {
      order.push(...list);
      const text = list[0].passage || `“${list[0].value}” appeared on this page.`;
      block(`${host(list[0].source)} said`, 'page', ...quoted(text, list.map(l => [l.id, l.quote || l.value, 'page'])));
    }
    const lone = (list, title, hue, say) => { if (!list.length) return; order.push(...list);
      block(title, hue, ...list.flatMap((l, i) => { const m = el('mark', 'q ' + hue, say(l)); m.dataset.ids = JSON.stringify([l.id]); return i ? [' ', m] : [m]; })); };
    lone(main.filter(l => l.stamp === 'link'), 'The page address said', 'page', l => l.value);
    lone(main.filter(l => HUE[l.stamp] === 'model'), 'The model decided', 'model', l => l.stamp === 'chosen' ? `Pick “${l.source}”` : l.value.slice(0, 160));
    lone(main.filter(l => HUE[l.stamp] === 'site'), `${host(site)} added`, 'site', l => `${l.path}: ${l.value.slice(0, 80)}`);
    for (const l of order) {
      const row = el('div', `val ${HUE[l.stamp]}${flagged.has(l.path) ? ' flag' : ''}`, el('div', 'cap', l.path), el('div', 'big', l.value.length > 140 ? l.value.slice(0, 137) + '…' : l.value), el('div', 'who', WHO[l.stamp](l, host(site))));
      row.dataset.id = l.id; to.append(row);
    }
    if (rest.length) {
      const box = el('details', 'rest', el('summary', '', `${rest.length} more ${rest.length === 1 ? 'field' : 'fields'} the site filled in`));
      const list = el('dl'); rest.forEach(l => list.append(el('dt', '', l.path), el('dd', '', l.value.slice(0, 120) || '(empty)')));
      box.append(list); to.append(box);
    }
    root.className = 'threads'; root.replaceChildren(from, to, svg);

    const link = () => {
      const box = root.getBoundingClientRect(); svg.replaceChildren();
      if (!box.width || getComputedStyle(svg).display === 'none') return;
      svg.setAttribute('viewBox', `0 0 ${box.width} ${box.height}`);
      const edge = from.getBoundingClientRect().right - box.left;
      const wires = [];
      root.querySelectorAll('mark.q').forEach(m => {
        const last = [...m.getClientRects()].at(-1); if (!last) return;
        JSON.parse(m.dataset.ids).forEach(id => { const row = to.querySelector(`[data-id="${id}"]`); if (row) wires.push({m, id, row, x: last.right - box.left, y: last.bottom - box.top - 1}); });
      });
      wires.sort((a, b) => a.y - b.y || a.x - b.x);
      for (const w of wires) {
        const r = w.row.getBoundingClientRect(), x2 = r.left - box.left - 6, y2 = r.top - box.top + r.height / 2, mid = (edge + x2) / 2;
        const p = document.createElementNS(NS, 'path');
        p.setAttribute('d', `M${w.x},${w.y}H${Math.max(edge, w.x)}C${mid},${w.y} ${mid},${y2} ${x2},${y2}`);
        p.setAttribute('class', 'wire ' + [...w.m.classList].find(c => c !== 'q')); p.dataset.id = w.id; svg.append(p);
        const dot = document.createElementNS(NS, 'circle'); dot.setAttribute('cx', x2); dot.setAttribute('cy', y2); dot.setAttribute('r', 3.5); dot.setAttribute('class', p.getAttribute('class')); dot.dataset.id = w.id; svg.append(dot);
      }
    };
    const light = (ids) => { root.classList.toggle('lit', ids.length > 0);
      root.querySelectorAll('[data-id]').forEach(e => e.classList.toggle('on', ids.includes(Number(e.dataset.id))));
      root.querySelectorAll('mark.q').forEach(m => m.classList.toggle('on', JSON.parse(m.dataset.ids).some(i => ids.includes(i)))); };
    root.onpointerover = (e) => { const v = e.target.closest?.('.val'), m = e.target.closest?.('mark.q'); light(v ? [Number(v.dataset.id)] : m ? JSON.parse(m.dataset.ids) : []); };
    root.onpointerleave = () => light([]);
    root._seen?.disconnect(); root._seen = new ResizeObserver(link); root._seen.observe(root); root._seen.observe(from); root._seen.observe(to);
    document.fonts?.ready.then(link); link();
  };

  const CSS = `
.you{--h:var(--ink)}.page{--h:var(--c-page)}.model{--h:var(--c-model)}.site{--h:var(--c-site)}
.v{color:var(--h);text-decoration:underline;text-decoration-thickness:.07em;text-underline-offset:.16em;overflow-wrap:anywhere}.v.you{text-decoration-color:color-mix(in srgb,var(--ink) 32%,transparent)}
.threads{position:relative;display:grid;grid-template-columns:minmax(0,1.08fr) minmax(0,1fr);column-gap:clamp(56px,8vw,120px);align-items:start}
.threads svg{position:absolute;inset:0;width:100%;height:100%;pointer-events:none;overflow:visible}
.threads .cap{font-size:13px;color:var(--soft);line-height:1.4}
.src{padding-bottom:26px}.src p{font-size:19px;line-height:1.6;margin:4px 0 0;color:var(--soft);max-width:none;overflow-wrap:anywhere}.src.you p{color:var(--ink);font-size:24px;line-height:1.45;font-weight:500}
.src.page .cap,.src.model .cap{color:var(--h)}
mark.q{background:none;color:var(--h);font-weight:600;box-shadow:inset 0 -2px var(--h);padding-bottom:1px}
.val{padding:0 0 18px 6px}.val .big{font-size:20px;line-height:1.3;font-weight:600;color:var(--h);overflow-wrap:anywhere;font-variant-numeric:tabular-nums}.val .who{font-size:14px;color:var(--soft)}.val.flag .who{color:var(--h)}
.wire{fill:none;stroke:var(--h);stroke-width:1.5}.wire.you{stroke-width:1;opacity:.5}.wire.page,.wire.model{stroke-width:2.25}circle.wire{fill:var(--h);stroke:none}
.threads.lit .wire:not(.on),.threads.lit .val:not(.on){opacity:.22}.threads.lit .wire.on{opacity:1;stroke-width:2.5}
.rest{font-size:14px;color:var(--soft);padding-left:6px}.rest summary{cursor:pointer}.rest dl{display:grid;grid-template-columns:auto minmax(0,1fr);gap:4px 16px;margin:10px 0 0}.rest dd{margin:0;overflow-wrap:anywhere;color:var(--ink)}
@media(max-width:760px){.threads{grid-template-columns:minmax(0,1fr)}.threads svg{display:none}.src{padding-bottom:18px}.src.you p{font-size:20px}.src p{font-size:17px}.val{border-left:3px solid var(--h);padding:0 0 0 12px;margin-bottom:16px}}
@media(prefers-reduced-motion:no-preference){.wire,.val{transition:opacity .15s}}`;
  return {draw, sentence, money, host, el, HUE, CSS};
})();
