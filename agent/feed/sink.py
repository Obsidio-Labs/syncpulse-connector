"""One delivery path for both feed transports (§7.1: "both paths feed the same dedupe").

The WebSocket client and the REST poller hand every parsed frame to one :class:`FeedSink`:

- replayable frames (``event``, ``window_open``, ``window_extend``) go to the engine's
  :class:`~agent.engine.intake.WindowIntake`, which dedupes by ``event_id`` and persists frame,
  window and cursor in one transaction (§7.1, §8.1). Only windows can lead to a platform
  change, and only through the local mapping (§10);
- catalogues go to :class:`~agent.feed.catalogue.CatalogueStore` (display only);
- heartbeats, ``server_time``, gaps and feed lag go to :class:`~agent.feed.health.FeedHealth`
  (display only, §6, §10 item 7).

Nothing a transport delivers reaches anything else. The two transports never deliver at the
same time (the client stops the REST poller before it subscribes on a new WebSocket), so the
cursor only ever moves forward through one ordered stream.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import TYPE_CHECKING

from agent.activity.recorder import reset_transport, set_transport
from agent.feed.frames import Catalogue, Event, Heartbeat, WindowExtend, WindowOpen

if TYPE_CHECKING:
    from agent.engine.clock import Clock
    from agent.engine.intake import IntakeResult, WindowIntake
    from agent.feed.catalogue import CatalogueChange, CatalogueStore
    from agent.feed.health import FeedHealth

logger = logging.getLogger(__name__)


class IntakeFailedError(RuntimeError):
    """The engine could not record a frame (e.g. a database error). The transport must stop
    delivering and resume from the durable cursor, so the frame is redelivered, never skipped
    (a later frame would otherwise move the cursor past it)."""


class FeedSink:
    def __init__(
        self,
        intake: WindowIntake,
        catalogue: CatalogueStore,
        health: FeedHealth,
        clock: Clock,
    ) -> None:
        self.intake = intake
        self.catalogue_store = catalogue
        self.health = health
        self.clock = clock
        self._lag: float | None = None
        #: Events with an id above this are live (not replayed backlog). None = unknown
        #: yet (a REST session before its first full drain): no live lag is computed.
        self._live_after: int | None = None
        self.frames_delivered = 0
        #: The cursor when this delivery session started (0 = a first sync), and the
        #: expired frames refused during its replay: (count, first event_id, last event_id).
        self._replay_since = 0
        self._replay_refused: tuple[int, int, int] | None = None

    def cursor(self) -> int:
        """The durable high-water mark: the `since` of the next subscribe / REST page."""
        return self.intake.cursor()

    def new_connection(self, transport: str, *, live_after: int | None = None) -> None:
        """§7.2: `feed_lag_s` covers the most recent event received on this connection.

        ``live_after`` (display only): the feed's latest event id when this session
        started (``hello.last_event_id`` on WS); later ids are live, the rest is backlog."""
        self.flush_replay_summary()
        self._lag = None
        self._live_after = live_after
        self._replay_since = self.cursor()
        self.health.on_feed_lag(None)
        self.health.on_live_lag(None)
        logger.debug("new %s delivery session; cursor %d", transport, self.cursor())

    def mark_caught_up(self) -> None:
        """REST: the first full drain is done; from now on new events are live."""
        if self._live_after is None:
            self._live_after = self.cursor()
        self.flush_replay_summary()

    def _in_replay(self, event_id: int) -> bool:
        return self._live_after is None or event_id <= self._live_after

    def flush_replay_summary(self) -> None:
        """One line for every expired frame refused during a replay drain, instead of
        a WARNING per frame. A first sync (since=0) replays the feed's whole retention, so
        there it is expected and logged at INFO; after a reconnect it means windows ended
        while the connector was away, so WARNING."""
        if self._replay_refused is None:
            return
        count, first, last = self._replay_refused
        self._replay_refused = None
        first_sync = self._replay_since == 0
        logger.log(
            logging.INFO if first_sync else logging.WARNING,
            "replay: refused %d expired frame(s), event_ids %d to %d: their windows had "
            "already ended (%s)", count, first, last,
            "first sync, since=0: expected" if first_sync
            else f"replayed since={self._replay_since}",
        )

    @property
    def feed_lag_s(self) -> float | None:
        return self._lag

    async def replayable(
        self, frame: Event | WindowOpen | WindowExtend, transport: str
    ) -> IntakeResult:
        received = self.clock.now()
        self.health.on_frame()
        if isinstance(frame, Event):
            self._lag = round((received - frame.detected_at).total_seconds(), 3)
            self.health.on_feed_lag(self._lag)
            if self._live_after is not None and frame.event_id > self._live_after:
                self.health.on_live_lag(self._lag)
        token = set_transport(transport)
        try:
            result = await self.intake.handle(frame)
        except Exception as exc:  # noqa: BLE001
            logger.exception(
                "intake failed on %s event_id=%d via %s; resuming from cursor %d",
                frame.type, frame.event_id, transport, self.cursor(),
            )
            raise IntakeFailedError(str(exc)) from exc
        finally:
            reset_transport(token)
        self.frames_delivered += 1
        self._note_decision(frame, result, transport)
        return result

    def _note_decision(self, frame: Event | WindowOpen | WindowExtend, result: IntakeResult,
                       transport: str) -> None:
        from agent.engine.intake import Decision

        replayed = self._in_replay(frame.event_id)
        if result.decision is Decision.REFUSED_EXPIRED:
            if replayed:
                if self._replay_refused is None:
                    self._replay_refused = (1, frame.event_id, frame.event_id)
                else:
                    count, first, _ = self._replay_refused
                    self._replay_refused = (count + 1, first, frame.event_id)
            else:
                logger.warning(
                    "%s event_id=%d window %s via %s: refused, it had already ended on "
                    "receipt (live frame: check the clock skew)", frame.type, frame.event_id,
                    result.window_id, transport,
                )
        # The WebSocket backlog ends at hello.last_event_id; a live frame ends it too.
        if self._live_after is not None and frame.event_id >= self._live_after:
            self.flush_replay_summary()

    def catalogue(self, cat: Catalogue, transport: str) -> CatalogueChange | None:
        self.health.on_frame()
        try:
            change = self.catalogue_store.replace(cat)
        except Exception:  # noqa: BLE001 - display data; never stop the feed for it
            logger.exception("could not store the catalogue received via %s", transport)
            return None
        self.health.on_catalogue(change, transport)
        return change

    def heartbeat(self, hb: Heartbeat, transport: str) -> None:
        self.flush_replay_summary()  # a backlog that ended below last_event_id
        self.health.on_frame()
        self.health.on_heartbeat(hb, transport)

    def server_time(self, server_time: datetime) -> None:
        self.health.on_server_time(server_time)

    def gap(self, *, transport: str, requested_since: int | None,
            oldest_event_id: int | None, exact: bool) -> None:
        # §4.3: since = 0 (first sync) and since = null (live only) are never a gap.
        if not requested_since:
            logger.info(
                "ignoring a truncation report for since=%r (a first sync is never a gap)",
                requested_since,
            )
            return
        self.health.on_gap(transport=transport, requested_since=requested_since,
                           oldest_event_id=oldest_event_id, exact=exact)


__all__ = ["FeedSink", "IntakeFailedError"]
