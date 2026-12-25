# Customs Wallet

A Stellar smart account for AI agents. **[Try it on testnet](https://kkschauhan.github.io/customshouse/stellar/)**, with no account and no money.

The agent pays the people you approved, by itself. Anyone new is held on the ledger until you release it. The rule lives in the contract, so an agent that has been fooled by an invoice, or taken over completely, still can't get round it.

**Who it's for:** anyone who wants an agent to pay suppliers, contractors or services, and worries about the email that says "we've moved banks".

## Why this and not a spending limit

A limit caps the loss. It doesn't notice that this month's payment goes to somebody else. Most invoice fraud is one normal-sized payment to a changed account, and it fits inside any sensible limit.

So the wallet keeps a book: one account and one limit for each payee.

| The agent asks to pay | What happens |
| --- | --- |
| Someone in the book, within the limit and today's budget | Paid in one transaction |
| A name in the book, at a different account | Held as **changed account** |
| Somebody new | Held as **new payee** |
| More than the limit, or more than today's budget | Held |
| The same bill to the same account again | Refused |
| A plain token transfer to anyone outside the book | Refused by the wallet's own signature check |

A held payment keeps who the agent says wrote the account number, and a SHA-256 of the sentence it came from. The owner releases it, releases it and remembers the payee, or refuses. After a week it can't be released.

The contract never uses what the agent says about the source to decide anything. It's there to help the owner.

## How to run

You need Node 20 or later. No keys, accounts or environment variables.

```bash
git clone https://github.com/kkschauhan/customshouse
cd customshouse/stellar
npm install
npm run demo
```

It takes about two minutes. It opens a new wallet on testnet, plays 13 steps including three attacks, prints a link for every transaction, and exits with an error if any step goes differently.

To test and build the contract, you need Rust and [Stellar CLI](https://developers.stellar.org/docs/tools/cli) 30:

```bash
cargo test                 # 14 tests
stellar contract build
```

## On testnet

From one run of the demo, wallet [`CAWCMNGWMK4DRFXIEHF5PLKZLLGDTVDMTFDGRO4RVHBPWSORBUI7MOIA`](https://stellar.expert/explorer/testnet/contract/CAWCMNGWMK4DRFXIEHF5PLKZLLGDTVDMTFDGRO4RVHBPWSORBUI7MOIA):

- [Agent pays an approved supplier](https://stellar.expert/explorer/testnet/tx/fcb95f781429bdd5f2d36a29fa168041f7426d694acc9f4e9022ec675a62a426)
- [Changed account, held](https://stellar.expert/explorer/testnet/tx/6844d54f2f0cd3a8b13bf2e3b7491eec9e58c8ed517896dc9c9f6d13a7734714)
- [Hijacked agent lies about the source, held](https://stellar.expert/explorer/testnet/tx/4dbfbdc15d021633715424e799ec4ec3096a127e567450942bcce789ba5eaeb8)
- [Owner refuses it](https://stellar.expert/explorer/testnet/tx/a29a56ed66e8474e6f07e402b1b1e48a36522246aa18702181e8e35077a90cf7)
- [Owner releases a new supplier and remembers them](https://stellar.expert/explorer/testnet/tx/42f6361547cf04de3f16b6d60d63450b93cef15d1725de15d2f1153d4fa01a4d)
- [Plain transfer, checked by `__check_auth`](https://stellar.expert/explorer/testnet/tx/07976f875fe17b22ff2acb337abb8af401bcf122f782e811badc3968506321df)

The test network is wiped every few months. If these links stop working, run the demo again for new ones.

## How it's put together

| File | What it does |
| --- | --- |
| [`contracts/wallet/src/lib.rs`](contracts/wallet/src/lib.rs) | The contract: the book, `pay`, held payments, and `__check_auth` |
| [`contracts/wallet/src/test.rs`](contracts/wallet/src/test.rs) | Tests, including real ed25519 signatures through `__check_auth` |
| [`../docs/stellar/wallet.js`](../docs/stellar/wallet.js) | One small client for the page, the demo and your own code |
| [`../docs/stellar/`](../docs/stellar) | The live page |
| [`demo/run.js`](demo/run.js) | The demo |

The agent's key can sign two things: `pay` on this wallet, and `transfer` of its one token. Everything else is rejected, including `approve`, which would let someone else spend. Both paths share the same limits and daily budget. The owner can stop the agent, replace its key, or take the money out at any time. There's no upgrade function, so the rules can't be changed under you.

## What it can't do

- It can't tell whether a new payee is honest. It makes sure a person decides, once.
- A hijacked agent can still spend the budget on people you approved, up to their limits.
- One wallet holds one token.
- Plain transfers follow the book, so x402 should work. I've tested transfers, not a live x402 service.
- It has tests but no outside audit. Keep real money out of it for now.

The whole of it was built on 25 December 2026, during Stellar Hacks: Full Orbit. The suppliers are invented. The page also uses [`customs.js`](../docs/paydesk/customs.js) and the drawing code from [Customshouse](https://github.com/kkschauhan/customshouse), built the same day. Apache 2.0. It uses the Soroban SDK and the Stellar JavaScript SDK.
