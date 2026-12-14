"""The connector window engine: intake, mapping store, executor, closer, restart.

Spec: ``docs/protocol.md`` (v3.1) §7–§10.

- :mod:`agent.engine.intake`: one DB transaction per feed frame (dedupe, window semantics,
  entity capture, cursor), then hand-off to the executor.
- :mod:`agent.engine.mapping_store`: local mappings.
- :mod:`agent.engine.state`: the desired-state model on ``connector.db`` (any-open-window,
  per-platform pause gate, retry bookkeeping). No I/O.
- :mod:`agent.engine.executor`: acts on due entities through the connectors.
- :mod:`agent.engine.closer`: closes windows at ``ends_at`` and wakes on time.
- :mod:`agent.engine.restart`: the §8.4 startup path.

Nothing here touches the network except through a connector, and nothing here acts on any
feed content other than ``window_open`` / ``window_extend`` (§10).
"""
