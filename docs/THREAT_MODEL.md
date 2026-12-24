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

**Your words can be used against their meaning.** A value counts as yours when it appears in your task. So "pay Elena 40, not 400" contains 400, and a transfer "from savings to current" can be filled in backwards. Short, specific tasks help. So does a limit.

**The guard judges an endpoint by its name.** It reads the address and field names in English, and button labels in about fifteen languages. A connector can state what an endpoint means. `/x9/f` with a button marked "Continue" is treated as an ordinary submission. Any unexplained value in it is still held, but an action with no values may be misjudged.

**Reads can have effects.** A GET request counts as an action only if its address says so (`/delete?id=3`). A tracking link that confirms something when opened won't be noticed.

**Paraphrase travels in addresses.** Text copied from one declared site is caught in a request to another, also when encoded. Text reworded by the model is held in a write, but not in the address of a page on another site you declared. Declare only the sites the task needs.

**Site data is trusted to be data.** Values a declared site filled in and nobody touched are shown but mostly not questioned, apart from recipients, extras and fees.

**Uploads.** The browser does not show interceptors what is inside a file, so files are judged by name. An upload request that is redirected can reach only hosts already open.

**Requests sent while a page closes are dropped.** Some sites autosave this way, and that autosave will be lost.

**The manifest shows edits, not absence.** Someone who can write the file can cut off its end or replace all of it. Keep the head printed after a run somewhere else if that matters to you.

**Using `Guard` without `guarded_browser`** removes the proxy unless you add one, and leaves service workers on unless you block them. Prefer `guarded_browser`.

**The CDP address is a key.** Whoever can reach a session's `cdp_url` can drive that browser, so it listens on loopback only. The model is untrusted, but the agent framework is trusted not to switch off interception on purpose. The egress proxy still applies if it does.

**Tokens are the sign-in.** `serve` makes one per person each time it starts. There is no single sign-on yet, and to listen beyond one machine it insists on an HTTPS address in front.

**Amounts are not converted.** A rule for amounts over 5,000 treats 6,000 yen and 6,000 euros alike unless it also checks `currency`.

**Watch mode is not protection.** It rules on everything and lets everything through, including requests to sites nobody declared. Use it to learn, then switch it off.

**Pictures may show private data.** When a request is held, a picture of the page is kept beside the records so that a reviewer can see it. None is taken in runs that use secrets. Set `pictures: false` to keep none at all.

**Drills can be told apart by someone determined.** They have no picture and no run behind them. They test attention, not a reviewer who is trying to cheat. Tell reviewers that drills exist.
