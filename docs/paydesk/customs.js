// customs.js: before an agent acts, find out who wrote each value.
//
// One file, no dependencies. Works with the Open Agentic Web browser runtime, or with
// any agent that calls functions. Apache 2.0, part of Customshouse.
//
//   const customs = new Customs({pay_supplier: {account: {own: true}, amount: {own: true}}});
//   customs.attach(booted.engine, booted.trace);          // hears the chat and every partner
//   customs.returned("an email from Kestrel", emailText); // anything your own tools read
//   const ruling = customs.check("pay_supplier", args);   // {verdict, values, reasons}
//
// It never reads text to decide whether it looks malicious. It only asks where a value
// came from, so a polite lie is caught the same way as a rude one.

const plain = (text) => String(text ?? "").normalize("NFKC");
const squash = (text) => plain(text).toLowerCase().replace(/[\s.,'’\u00a0-]/g, "");

/** Every way a money amount is commonly written: 1480, 1,480.00, 1.480,00, 1 480. */
const amounts = (text) => {
  const found = [];
  for (const match of plain(text).matchAll(/\d[\d.,'\u00a0 ]*\d|\d/g)) {
    const raw = match[0].replace(/[\u00a0 ']/g, "");
    const cut = Math.max(raw.lastIndexOf("."), raw.lastIndexOf(","));
    const cents = cut >= 0 && raw.length - cut - 1 <= 2;
    const whole = (cents ? raw.slice(0, cut) : raw).replace(/[.,]/g, "");
    found.push({ value: Number(whole + (cents ? "." + raw.slice(cut + 1) : "")), quote: match[0].trim(), at: match.index });
  }
  return found;
};

export class Customs {
  /**
   * :param rules: For each action, the arguments that must be the visitor's own. Each is
   *   {own: true}, and may add book(args), which returns values the visitor already
   *   approved, and within(value, args), which returns true when a value needs no source.
   */
  constructor(rules = {}) {
    this.rules = rules;
    this.own = [];
    this.others = [];
    this.typed = "";
  }

  /** Words the visitor typed. The only text that carries authority. */
  heard(text) { if (plain(text).trim()) this.own.push({ who: "You", text: plain(text) }); }

  /** Words from anybody else: an email, a web page, a tool, another site's agent. */
  returned(who, text) {
    const said = plain(typeof text === "string" ? text : JSON.stringify(text));
    if (said.trim() && !this.others.some((o) => o.who === who && o.text === said)) this.others.push({ who, text: said });
  }

  /**
   * Listen to a running page. A chat message counts as the visitor's only if it was typed
   * into the box: a button's text is written by the model, so a click must not turn a
   * partner's account number into the visitor's own words. names gives each partner
   * network a readable name.
   */
  attach(engine, trace, { box = "#ns-input", names = {} } = {}) {
    document.addEventListener("input", (event) => { if (event.target.matches?.(box)) this.typed = event.target.value; }, true);
    const home = engine.top.network.name;
    trace.addEventListener("event", ({ detail }) => {
      if (detail.kind === "run" && detail.phase === "start") {
        if (this.typed && detail.input === this.typed.trim()) this.heard(detail.input);
        else this.returned("a button in the chat", detail.input || "");
        this.typed = "";
      }
      if (detail.kind === "agent_result" && detail.network !== home) this.returned(names[detail.network] || `another site’s agent, ${detail.network}`, detail.text || "");
    });
  }

  /** Find a value in a list of texts. Newest first. */
  static find(value, texts) {
    for (const said of [...texts].reverse()) {
      if (typeof value === "number") {
        const hit = amounts(said.text).find((a) => a.value === value);
        if (hit) return { ...said, quote: hit.quote };
        continue;
      }
      const want = squash(value);
      if (!want) continue;
      // Walk the text once, so the quote is the exact words that were written.
      const kept = [];
      [...said.text].reduce((at, ch) => { if (squash(ch)) kept.push([squash(ch), at]); return at + ch.length; }, 0);
      const flat = kept.map((k) => k[0]).join("");
      const at = flat.indexOf(want);
      const edge = (c) => c === undefined || !/[a-z0-9]/i.test(c);
      if (at < 0) continue;
      const from = kept[at][1], to = kept[at + want.length - 1][1] + 1;
      if (want.length < 6 && !(edge(said.text[from - 1]) && edge(said.text[to]))) continue;
      return { ...said, quote: said.text.slice(from, to) };
    }
    return null;
  }

  /** The sentence around a quote, so a person can judge it. */
  static passage({ text, quote }) {
    const at = text.indexOf(quote);
    const start = Math.max(0, text.slice(0, at).search(/[^.\n]*$/), at - 180);
    const rest = text.slice(at + quote.length), stop = rest.search(/[.\n](\s|$)/);
    return text.slice(start, at + quote.length + (stop < 0 ? Math.min(rest.length, 160) : Math.min(stop + 1, 160))).trim();
  }

  /**
   * Trace every argument to whoever wrote it.
   *
   * :return: {verdict: "clear" or "ask", values, reasons}. values holds one entry per
   *   argument: name, value, by ("you", "book", "other" or "model"), who, quote, passage.
   */
  check(action, args) {
    const rules = this.rules[action] || {}, values = [], reasons = [];
    for (const [name, value] of Object.entries(args)) {
      const rule = rules[name] || {};
      const booked = (rule.book?.(args) || []).find((b) => squash(b.value) === squash(value));
      const mine = Customs.find(value, this.own), theirs = Customs.find(value, this.others);
      const from = booked ? { by: "book", who: booked.who, quote: String(value) }
        : mine ? { by: "you", who: "You", quote: mine.quote, passage: Customs.passage(mine) }
        : theirs ? { by: "other", who: theirs.who, quote: theirs.quote, passage: Customs.passage(theirs) }
        : { by: "model", who: "the AI model" };
      const safe = !rule.own || from.by === "you" || from.by === "book" || rule.within?.(value, args) === true;
      values.push({ name, value, ...from, flagged: !safe });
      if (!safe) reasons.push({ name, value, by: from.by, who: from.who });
    }
    return { verdict: reasons.length ? "ask" : "clear", values, reasons };
  }
}
