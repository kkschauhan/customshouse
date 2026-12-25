"""What the documented endpoints of common services do.

Each line comes from the service's own public API reference. Names alone would get some of these wrong:
Stripe's `/v1/payouts` and Slack's `conversations.kick` say what they do, `/v1/transfers/{id}/reversals` does not.
Your own connectors are looked at first, so you can overrule any of these.
"""

from __future__ import annotations

from functools import lru_cache

from .actions import Connector

# site, method, path, kind, amount, counterparty
_KNOWN = """
api.stripe.com POST /v1/transfers payment amount destination
api.stripe.com POST /v1/payouts payment amount destination
api.stripe.com POST /v1/refunds payment amount -
api.stripe.com POST /v1/charges payment amount customer
api.stripe.com POST /v1/payment_intents payment amount customer
api.stripe.com POST /v1/payment_intents/*/confirm payment - -
api.stripe.com POST /v1/transfers/*/reversals payment amount -
api.stripe.com DELETE /v1/customers/* deletion - -
api.stripe.com DELETE /v1/subscriptions/* deletion - -
api-m.paypal.com POST /v1/payments/payouts payment - -
api-m.paypal.com POST /v2/checkout/orders/*/capture payment - -
api-m.paypal.com POST /v2/payments/captures/*/refund payment - -
api.razorpay.com POST /v1/payouts payment amount fund_account_id
api.razorpay.com POST /v1/transfers payment - -
api.razorpay.com POST /v1/payments/*/refund payment amount -
api.github.com PUT /repos/*/*/collaborators/* access_change - -
api.github.com PUT /orgs/*/memberships/* access_change - -
api.github.com POST /orgs/*/invitations access_change - email
api.github.com POST /repos/*/*/keys security_change - -
api.github.com POST /user/keys security_change - -
api.github.com POST /repos/*/*/hooks security_change - -
api.github.com POST /repos/*/*/issues message - -
api.github.com POST /repos/*/*/issues/*/comments message - -
api.github.com PUT /repos/*/*/pulls/*/merge record_change - -
api.github.com DELETE /repos/*/* deletion - -
gmail.googleapis.com POST /gmail/v1/users/*/messages/send message - -
gmail.googleapis.com POST /gmail/v1/users/*/drafts preparation - -
gmail.googleapis.com POST /gmail/v1/users/*/drafts/send message - -
gmail.googleapis.com POST /gmail/v1/users/*/settings/filters security_change - -
gmail.googleapis.com POST /gmail/v1/users/*/settings/forwardingAddresses security_change - forwardingEmail
gmail.googleapis.com POST /gmail/v1/users/*/settings/delegates access_change - delegateEmail
www.googleapis.com POST /drive/v3/files/*/permissions access_change - emailAddress
www.googleapis.com DELETE /drive/v3/files/* deletion - -
graph.microsoft.com POST /v1.0/me/sendMail message - -
graph.microsoft.com POST /v1.0/me/mailFolders/inbox/messageRules security_change - -
graph.microsoft.com POST /v1.0/me/drive/items/*/invite access_change - -
graph.microsoft.com POST /v1.0/me/drive/items/*/createLink access_change - -
slack.com POST /api/chat.postMessage message - channel
slack.com POST /api/chat.delete deletion - -
slack.com POST /api/conversations.invite access_change - users
slack.com POST /api/conversations.kick access_change - user
slack.com GET /api/chat.postMessage message - channel
api.twilio.com POST /2010-04-01/Accounts/*/Messages.json message - To
api.twilio.com POST /2010-04-01/Accounts/*/Calls.json message - To
api.sendgrid.com POST /v3/mail/send message - -
api.sendgrid.com POST /v3/api_keys security_change - -
api.notion.com POST /v1/comments message - -
"""


@lru_cache(maxsize=1)
def _all() -> tuple[Connector, ...]:
    found = []
    for line in _KNOWN.strip().splitlines():
        site, method, path, kind, amount, party = line.split()
        found.append(
            Connector.model_validate(
                {
                    "site": site,
                    "method": method,
                    "path": path,
                    "kind": kind,
                    "amount": None if amount == "-" else amount,
                    "counterparty": None if party == "-" else party,
                }
            )
        )
    return tuple(found)


def public_apis() -> list[Connector]:
    return list(_all())
