# Settings and API

Everything here is optional. `customshouse serve` works with no settings at all.

## The settings file

`customshouse serve --config plane.yaml`

```yaml
people:
  - { name: maria, roles: [operator, admin, finance] }  # operator approves, admin changes rules
  - { name: kenji, roles: [finance] }           # any other role is yours, for use in rules
  - { name: scheduler, roles: [service] }       # may ask to start work, never approve it

notify: ["https://hooks.slack.com/services/..."] # told when something waits. Names the agent and site, no values
wait_minutes: 30          # how long a request waits for an answer. After that it is not sent
remember_days: 180        # after this, an approved account is asked about again
duplicate_days: 7         # ask before paying the same party the same sum again. 0 turns it off

keep_days: 90             # delete runs older than this. Left out, nothing is deleted
pictures: until-decided   # or keep, or off
private_sites: ["*.bank.example"]  # never take a picture here

sources:                  # pages whose contents may be acted on. Only ones your own staff can change
  - { page: "https://erp.example/invoices/approved/*", label: Approved invoices }

connectors:               # what an address does, when its name doesn't say
  - { site: "*.erp.example", path: /x/9f3.do, kind: payment, amount: f_22, counterparty: f_07 }

upstream_proxy: http://proxy.corp:3128  # if browsers have to go through one
drills: 0.05              # plant a test after about one decision in twenty
release_after_timeout: [preparation]    # small steps that may go when nobody answers

rules: |
  @id("large-payments") @hold("finance") @approvals("2")
  forbid (principal, action == Action::"payment", resource)
  when { context has amount && context.amount > 5000 };
```

Kinds of action: `payment`, `message`, `access_change`, `security_change`, `deletion`, `record_change`, `submission`, `sign_in`, `preparation`.

## The API

Send `Authorization: Bearer TOKEN`. The token is the one in your sign-in link. It stays the same after a restart, and `--new-links` replaces it.

| Call | Does |
| --- | --- |
| `POST /api/sessions` | Opens a browser. Send `agent`, `task`, `start`, and if needed `sites` and `watch` |
| `GET /api/sessions/{run}` | Its state and addresses |
| `DELETE /api/sessions/{run}` | Closes it |
| `GET /api/actions?limit=200` | What happened, newest first |
| `POST /api/decide` | Approves or declines. Send `run`, `n`, `digest`, `yes`, and if you like `remember` |
| `GET /api/report` | Counts only, safe to share |
| `GET /api/evidence/{run}` | One run as a signed file |

`task` is what the user asked for, in their words. It decides everything, so pass it on as it was written. The reply has:

- `cdp_url`, for an agent on the same machine
- `ws_url`, for an agent on another one. The key in it opens that one browser
- `declaration`, what the agent may do, and how often
- `note`, when the task gives it nothing to do but look

"Pay all the open invoices" allows many payments, "pay these 3 invoices" allows three, and "pay the invoice" allows one. Each is still checked value by value.

## Your log system

`customshouse export --days 1` prints every action and decision as JSON lines. Unlike the report, it contains values.
