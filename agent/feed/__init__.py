"""Feed side of the connector (protocol v3.1).

- :mod:`agent.feed.frames`: frame models, explicit allowlist, §10 validation.
- :mod:`agent.feed.client`: the WebSocket client, reconnects and close codes.
- :mod:`agent.feed.rest`: the REST client and the fallback poller.
- :mod:`agent.feed.sink`: the one delivery path both transports share.
- :mod:`agent.feed.catalogue`: the stored catalogue, display only.
- :mod:`agent.feed.health`: feed health and alerts for the UI.
"""
