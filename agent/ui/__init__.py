"""The connector's local browser UI (Agency Edition).

A FastAPI app embedded in the connector process: setup (admin password, feed key), local
auth slots, campaign mapping, the dashboard and the Live Monitor. Served on
``http://127.0.0.1:8181`` by default (``OBSIDIO_UI_PORT`` / ``OBSIDIO_UI_BIND``). It is a
local convenience only and is not part of the feed protocol (docs/protocol.md).
"""
