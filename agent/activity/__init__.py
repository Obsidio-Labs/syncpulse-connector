"""The persistent, hash-chained activity log.

- :mod:`agent.activity.recorder`: builds, scrubs and writes rows (in the engine's transaction
  for decisions, batched for everything else).
- :mod:`agent.activity.calls`: one row per platform call (httpx hooks; Google Ads at the
  connector-method level), with the caller's scope.
- :mod:`agent.activity.chain`: the hash chain and its verification.
- :mod:`agent.activity.query`: the /activity page, the streamed export, the Live Monitor, disk
  usage.
- ``python -m agent.activity verify``: the integrity check from the command line.
"""

from agent.activity.recorder import ActivityRecorder

__all__ = ["ActivityRecorder"]
