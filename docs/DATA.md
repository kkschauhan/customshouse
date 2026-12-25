# What is kept, where, and for how long

Customshouse runs on your own machine or server. It sends nothing to me or anyone else, has no telemetry, and needs no account.

| What | Where | How long | How to change it |
| --- | --- | --- | --- |
| Each action: site, fields, values, ruling | `plane.db` in the data folder | Until you delete it, or after `keep_days` | `--data` picks the folder, so you pick the disk and the country |
| Pictures of a held page | The same file | Deleted once somebody decides | `pictures: keep` or `off`, and `private_sites: ["*.bank.example"]` to never take one |
| Secrets | Memory only, never written | Until the run ends | `--secret pw=!op read op://bank/pw@https://site` asks your own vault each time |
| Who approved what, and how long they took | The same file, each line sealed to the one before | Until you delete it | Export one run as a signed file |
| Recipients you chose to remember | The same file | 180 days, or until you press “Ask again next time” | `remember_days`, and the Agents page |
| Everyone's sign-in token | `tokens.json`, readable by the owner only | Until you replace it | `serve --new-links` |
| Who approved, changed or stopped what | The audit list, which is never cut, so that a gap would show | Until you delete the file | `customshouse export` copies it to your log system |

Values can be personal data. Under the GDPR, India's DPDP Act and similar laws, whoever runs Customshouse decides what happens to it, and has to have a reason to keep it and a date to delete it. Set `keep_days` to have old runs deleted for you.

Notifications name the agent, the kind of action and the site, and nothing else.

`customshouse report` prints counts only: no values, sites, agents or people. It is the one thing here made to be shared.

## What this is not

It is alpha software under Apache 2.0, with no warranty. It lowers the chance that an agent does something you did not ask for. It does not promise to stop every attack, nobody outside the project has audited it, and it holds no certification. Start in watch mode, and keep the limits your bank gives you.
