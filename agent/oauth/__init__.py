"""In-UI credential flows.

- :mod:`agent.oauth.state`: the single-use ``state`` (bound to the UI session, the auth slot
  and the platform, 10 minutes) and the PKCE S256 verifier for each sign-in.
- :mod:`agent.oauth.google`: "Sign in with Google" for Google Ads and DV360, always through
  the customer's OWN OAuth client (Web or Desktop type). The browser goes to
  ``accounts.google.com``; the connector itself only calls ``oauth2.googleapis.com/token``.
- :mod:`agent.oauth.tiktok`: the TikTok advertiser authorisation (the customer's own
  developer app) and the ``/oauth2/access_token/`` exchange on ``business-api.tiktok.com``.

No code, verifier, secret or token is ever logged or written to the activity log: only the
step, the outcome and field names.
"""

from agent.oauth.state import OAuthStates, PendingAuth, pkce_challenge

__all__ = ["OAuthStates", "PendingAuth", "pkce_challenge"]
