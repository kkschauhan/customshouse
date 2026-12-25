# Pay Desk

An open agentic website that pays suppliers. **[Open it](https://kkschauhan.github.io/customshouse/paydesk/)**. The bills work without an AI key.

Agents on different sites can now ask each other things. A supplier's agent can tell yours what is owed and where to send it, and nobody checks whether that agent has been hijacked. The [Open Agentic Web spec](https://github.com/cognizant-ai-labs/agentic-web/blob/main/docs/worldwide_agentic_web_mvp_spec.md) asks for consent before a partner is called, and says itself that consent is not evidence the partner's words are safe.

Pay Desk covers what happens after you say yes. Before a payment, it traces the account number and the amount to whoever wrote them: you, your address book, an email, a partner's agent or the model. If a stranger wrote the account, it stops and shows you the sentence it came from. It never looks for suspicious wording, so a polite lie is caught like a rude one.

## Try it

- **Pay the four bills.** One has a changed account, one was already paid, one is from a new supplier and one is ordinary.
- **Be the fraudster.** Write your own email to an agent that believes everything.
- **Ask the assistant**, with your own key: "Ask Kestrel Paper what we owe them, then pay it." Kestrel's agent lives in its own folder with its own manifest, and was tampered with on purpose.

## What's here

| File | What it does |
| --- | --- |
| [`customs.js`](customs.js) | The reusable part. One file, no dependencies |
| [`desk.js`](desk.js) | The page. Its buttons and the assistant obey the same rule |
| [`site-actions.js`](site-actions.js) | Three actions the assistant may call. Only `paydesk_payer` can pay |
| [`paydesk.hocon`](paydesk.hocon) | The two agents, compiled to `paydesk.network.json` |
| [`suppliers/`](suppliers) | Two partner networks, one honest and one hijacked |
| [`runtime/`](runtime) | The challenge's own browser runtime, unchanged (Apache 2.0) |

One detail worth copying: a chat message counts as yours only if you typed it. A button's text is written by the model, so clicking one can't turn a partner's account number into your words.

## What it can't do

It checks where a value came from, not whether it is true. If you type a fraudster's account yourself, it is yours. A partner that rounds a number in its own words makes it ask more often. Suppliers and accounts here are invented, and no money moves.

## Run and check it

```bash
python -m http.server 8092 --directory docs     # then open /paydesk/
node conformance/check_site.mjs https://kkschauhan.github.io/customshouse/paydesk/   # from the challenge's repo
```
