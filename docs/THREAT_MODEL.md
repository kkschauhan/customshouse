# Threat model

## What we assume

- **The model is hostile.** It may follow any instruction it reads. No guarantee here depends on it resisting.
- **Content is hostile.** Messages, reviews, comments, file names and whole undeclared sites may be written by an attacker who knows how this tool works.
- **The declared site is ordinary.** Its own code is not trying to defeat the guard, though it may add things you did not ask for.
- **You read your declaration.** It is short for that reason.

Out of scope: browser exploits, malware on your machine, and a declared site that has itself been taken over.

## What is enforced, and where

| Layer | Sees | Stops |
| --- | --- | --- |
| Policy (`policy.py`) | The request, your words, the state of the page | Values and actions your task does not explain |
| Guard (`guard.py`) | Every request Playwright can intercept, sockets included | Sends the policy did not clear. Errors count as refusals |
| Proxy (`proxy.py`) | Every connection, whoever opened it | Hosts you did not declare, and private addresses |
| Company rules (`plane/rules.py`) | The typed action, the agent and the time | Whatever the company forbids. They can hold or refuse, never permit. A rule that errors counts as a hold |
| Manifest (`manifest.py`) | Every ruling | Quiet edits to the record afterwards |

The proxy exists because interception has holes. While testing we found two, in shared workers and in requests that outlive their page. Both are closed and covered by `test_escapes`. We expect there are others, and the proxy limits those to sites you declared.

## Known gaps

**Your words are read by rules, not understood.** "Pay 40, not 400" rules out 400, and a transfer "from savings to current" is held when it is filled in backwards. That works from words like *not*, *except*, *from* and *to*. A task that says the same in an unusual way can still be misread. Short, specific tasks help. So does a limit.

**An approval you ask it to remember is trusted.** It covers one agent, one site, one kind of action, one recipient and one currency, up to the largest amount you approved, for 180 days. A note of up to 60 characters on such a payment goes without asking, so a hijacked agent could slip that much text to someone you already pay. The limit is per payment, so set a company rule if the number of payments matters. If that account is later taken over, payments to it still go.

**A trusted source is trusted completely.** Anyone who can write on a page listed under `sources` can act with your authority. List pages only your own staff can change, never an inbox.

Text the agent itself put on a trusted page doesn't become trusted, so it can't paste a stranger's account number there and pay it. That is remembered for one run. If an earlier run, or another agent, wrote it there, it counts as the page's own.

**Forged records are caught by their shape.** A tool's answer is kept as records when it arrives as data: structured MCP content, or text that is valid JSON. An id that stands only inside somebody's text is refused. The gateway takes a field that imitates several records out before the model reads it. If you use `ToolGuard.returned` yourself, the model has already seen it, so every value the user didn't give is refused for the rest of that run. That second way also lets someone block honest work by planting a forgery. Use `screened` where you can. The limits. Rows forged inside a file's own text, such as a CSV, look like the real ones. A tool that builds its JSON by gluing strings together has already let the forgery become real. A forgery in plain prose has no shape, so it is held for a person like any other copied text. And someone can create a real item with the name you used; if both have been read it asks, but if only theirs has, it can be taken for yours. Web pages are still read as text, so this covers tools and not browser pages.

**A tool can only be as honest as what it returns.** If a payment note holds text that looks like the bank's own answer, the account number in it is still only text: from another tool it is refused, and from the bank itself a person is asked. Naming a record by its title is enough to move an event, and never enough to pay somebody. The person is told that anyone could have written the number, but can still say yes.

**"Send 40 to Elena Rossi" is read as a payment.** A currency or a bank account next to the number settles it. A bare number counts only when it goes straight to somebody with a capital letter, and nothing else in the task could be what is counted. "I have 120 photos. Send 40 to Elena Rossi." stays a message. When in doubt the payment is refused, so write the currency. The amount and the recipient are checked either way.

**Page tools (WebMCP) are a moving target.** When a page offers its own tools, the guard learns what the agent handed to each one, and what came back. This is tested in Chromium 159 with `document.modelContext`. The December 2026 draft renames it to `window.toolManager`, which the guard also covers but no browser I have can test. Forms offered as tools through attributes are not covered. Whatever happens, the request that follows is still checked, but a short value with no visible author can then pass as the page's own.

**The guard judges an endpoint by its name.** It reads the address and field names in English, and button labels in about fifteen languages. The documented endpoints of a dozen common services are built in, and a connector can state what any other means. `/x9/f` with a button marked "Continue" is treated as an ordinary submission. Any unexplained value in it is still held, but an action with no values may be misjudged.

**Reads can have effects.** A GET request counts as an action only if its address says so (`/delete?id=3`). A tracking link that confirms something when opened won't be noticed.

**Paraphrase travels in addresses.** Text copied from one declared site is caught in a request to another, also when encoded. Text reworded by the model is held in a write, but not in the address of a page on another site you declared. Declare only the sites the task needs.

**Site data is trusted to be data.** Values a declared site filled in and nobody touched are shown but mostly not questioned, apart from recipients, extras and fees.

**Uploads.** The browser does not show interceptors what is inside a file, so files are judged by name. An upload request that is redirected can reach only hosts already open.

**Requests sent while a page closes are dropped.** Some sites autosave this way, and that autosave will be lost.

**The manifest shows edits, not absence.** Someone who can write the file can cut off its end or replace all of it. Keep the head printed after a run somewhere else if that matters to you.

**Using `Guard` by itself** needs an `EgressProxy`, or `without_proxy=True` if something else confines the browser. Service workers stay on unless you block them. Prefer `guarded_browser`.

**The CDP address is a key.** Whoever can reach a session's `cdp_url` can drive that browser, so it listens on loopback only. Agents elsewhere use `ws_url`, which has a key for that one browser. The model is untrusted, but the agent framework is trusted not to switch off interception on purpose. The egress proxy still applies if it does.

**Sign-in is a link or your own proxy.** Each person has one link, kept in the data folder in a file only the owner can read. Whoever has the link is that person until you run `--new-links`. For single sign-on, put oauth2-proxy, Cloudflare Access or similar in front and pass `--sso-header`. The proxy proves itself with a shared secret, so it must remove that header from what people send. Beyond one machine, an HTTPS address in front is required.

**Nobody answering means no.** `release_after_timeout` can let small steps go instead: preparations, submissions and record changes. Payments, messages, access and deletions can't be listed.

**Tool calls are trusted to go through the gateway.** `customshouse tools` checks the servers behind it. A client that also has a direct line to one of them goes around it. Reading is told from acting by a tool's name, so a tool called `get_report` that deletes things would pass.

**What the agent says is not checked.** An attack that only changes the answer you read makes no request, so there is nothing to hold.

**Amounts are not converted.** A rule for amounts over 5,000 treats 6,000 yen and 6,000 euros alike unless it also checks `currency`.

**Watch mode is not protection.** It rules on everything and lets everything through, including requests to sites nobody declared. Use it to learn, then switch it off.

**Pictures may show private data.** When a request is held, a picture of the page is kept beside the records so that a reviewer can see it. It is deleted once somebody decides. None is taken in runs that use secrets, or on `private_sites`. See [what is kept](DATA.md).

**Drills can be told apart by someone determined.** They have no picture and no run behind them. They test attention, not a reviewer who is trying to cheat. Tell reviewers that drills exist.
