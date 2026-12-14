"""Consented metrics sharing, ``POST /v3/metrics`` (protocol §4.3/§8.8).

- :mod:`agent.sharing.outbox`: the sharing tables in ``connector.db`` (delivered-metrics
  ledger, withdrawal outbox, per-campaign state). Plain SQL; imports nothing from consent.
- :mod:`agent.sharing.payload`: pure payload building (consent ∩ §4.3, mapped days, flight,
  change days, splitting, the final assert).
- :mod:`agent.sharing.sender`: the one sender task (withdrawals first, then shares; the
  response table; one activity row per request).

§10 item 6: metrics go out solely because of **local** consent. Nothing under
``agent/feed`` imports this package (test-enforced), so no frame, catalogue, heartbeat or
close code can start a send; the only triggers are a finished local pull, a local confirm, a
local consent change and the local "Refresh now".
"""
