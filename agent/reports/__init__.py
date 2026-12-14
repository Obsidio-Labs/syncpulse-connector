"""Local reporting: triggered vs untriggered totals, rates, uplift, overlay, CSV.

- :mod:`agent.reports.engine`: pure aggregation and the backend-matching formulas.
- :mod:`agent.reports.overlay`: pure per-day detections / windows / window minutes.
- :mod:`agent.reports.data`: loads ``connector.db`` (decrypting metric rows) and calls both.
- :mod:`agent.reports.export`: the CSV export.

Read-only: nothing here writes ``connector.db`` or calls a platform or the feed.
"""
