"""Mapping pickers: account and entity lists for the UI.

The lists are a **pre-filter only**. Check and preview still validates every picked entity
with ``Connector.get_state`` and the mapping store still refuses both roles and
duplicates; nothing here writes the database or switches anything.

- **Cache.** In memory only, keyed ``(slot, account)`` (``""`` for a slot's account list),
  with a short TTL. A failed list is never cached (connector principle: a failed attempt
  leaves no state). "Refresh" drops the slot's entries; editing or deleting a slot drops
  them too. Entity names persist only through ``mapping_entities.entity_name`` at apply.
- **Rows.** :func:`entity_rows` merges the platform list with the current binding and the
  other campaigns' mappings into one row per entity: which radios are offered (Triggered /
  Untriggered / Not mapped), why a row is greyed, and the "saving this switches it now"
  hint.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from agent.connectors.base import EntityInfo, EntityStatus, Listing

#: How long a fetched list is served from memory before the platform is read again.
PICKER_TTL_S = 300.0

TRIGGERED = "triggered"
UNTRIGGERED = "untriggered"
NOT_MAPPED = "none"
ROLES = (TRIGGERED, UNTRIGGERED)

#: Form field prefix of one row's radio group: ``role:<entity_id>``.
ROLE_FIELD_PREFIX = "role:"


@dataclass
class PickerResult:
    """One list for the UI: the listing, or the error that prevented it."""

    ok: bool
    listing: Listing | None = None
    error: str | None = None
    code: str | None = None
    fetched_at: datetime | None = None
    cached: bool = False

    @property
    def items(self) -> tuple[Any, ...]:
        return self.listing.items if self.listing is not None else ()


@dataclass
class _Entry:
    listing: Listing
    fetched_at: datetime
    stored: float


class PickerCache:
    """``(slot, account)`` → listing, for ``ttl_s`` seconds (monotonic)."""

    def __init__(self, *, ttl_s: float = PICKER_TTL_S,
                 monotonic: Callable[[], float] = time.monotonic) -> None:
        self._ttl = ttl_s
        self._monotonic = monotonic
        self._entries: dict[tuple[str, str], _Entry] = {}

    def get(self, slot_id: str, account_id: str = "") -> _Entry | None:
        entry = self._entries.get((slot_id, account_id))
        if entry is None:
            return None
        if self._monotonic() - entry.stored > self._ttl:
            self._entries.pop((slot_id, account_id), None)
            return None
        return entry

    def put(self, slot_id: str, account_id: str, listing: Listing,
            fetched_at: datetime) -> None:
        self._entries[(slot_id, account_id)] = _Entry(listing, fetched_at, self._monotonic())

    def drop_slot(self, slot_id: str) -> int:
        stale = [k for k in self._entries if k[0] == slot_id]
        for k in stale:
            self._entries.pop(k, None)
        return len(stale)

    def clear(self) -> None:
        self._entries.clear()

    def __len__(self) -> int:
        return len(self._entries)


# --- rows ---------------------------------------------------------------------------------

@dataclass
class EntityRow:
    entity_id: str
    name: str | None
    raw_status: str
    status: EntityStatus | None  # None: mapped here but not in the platform list
    kind: str | None = None
    current: str = NOT_MAPPED  # the role preselected on the page
    saved_role: str | None = None  # the role in this campaign's saved binding
    allowed: set[str] = field(default_factory=lambda: {TRIGGERED, UNTRIGGERED, NOT_MAPPED})
    reason: str | None = None  # why the row is greyed / what limits it
    elsewhere: list[str] = field(default_factory=list)  # "triggered in Campaign X"
    listed: bool = True

    @property
    def greyed(self) -> bool:
        return not (self.allowed & set(ROLES))

    @property
    def is_active(self) -> bool:
        return self.status is EntityStatus.ACTIVE

    @property
    def is_paused(self) -> bool:
        return self.status is EntityStatus.PAUSED

    def search_text(self) -> str:
        return " ".join(x for x in (self.entity_id, self.name or "", self.raw_status,
                                    self.kind or "") if x).lower()


def unmappable_reason(platform: str, status: EntityStatus, raw: str) -> str | None:
    """Why an entity can't be mapped, or None when it can."""
    if status.switchable:
        return None
    if status is EntityStatus.DRAFT:
        if platform == "dv360":
            return ("draft: never activated, so it can't be mapped; the connector "
                    "also refuses to enable a draft insertion order")
        return "draft: can't be mapped"
    if status is EntityStatus.ARCHIVED:
        return f"{raw or 'archived'}: archived, removed or deleted, can't be mapped"
    return f"status {raw or 'unknown'}: only ACTIVE or PAUSED can be mapped"


def entity_rows(
    platform: str,
    listed: Iterable[EntityInfo],
    *,
    saved: dict[str, str],
    saved_names: dict[str, str | None] | None = None,
    elsewhere: dict[str, list[tuple[str, str]]] | None = None,
    campaign_names: dict[str, str] | None = None,
    selected: dict[str, str] | None = None,
    listed_ok: bool = True,
) -> list[EntityRow]:
    """One row per entity, in display order (pickable first, then by name).

    ``saved``: this campaign's binding on the listed account, ``entity_id → role``.
    ``elsewhere``: ``entity_id → [(campaign_ref, role), …]`` of the same platform and
    account in OTHER campaigns (the other role is not offered; the same role is).
    ``selected``: roles typed on the page before (a re-render keeps them).
    ``listed_ok``: False when the platform list could not be read, so a saved entity
    missing from it is not called "no longer listed".
    """
    saved_names = saved_names or {}
    elsewhere = elsewhere or {}
    campaign_names = campaign_names or {}
    rows: dict[str, EntityRow] = {}
    for info in listed:
        rows[info.entity_id] = EntityRow(
            entity_id=info.entity_id, name=info.name, raw_status=info.raw_status,
            status=info.status, kind=info.kind,
        )
    for entity_id, role in saved.items():
        if entity_id not in rows:
            rows[entity_id] = EntityRow(
                entity_id=entity_id, name=saved_names.get(entity_id), raw_status="",
                status=None, listed=False,
                reason=("mapped here, but the platform no longer lists it as active or "
                        "paused in this account (archived, removed or moved?)"
                        if listed_ok else None),
            )
    for row in rows.values():
        row.saved_role = saved.get(row.entity_id)
        if row.status is not None:
            reason = unmappable_reason(platform, row.status, row.raw_status)
            if reason is not None:
                row.reason = reason
                row.allowed = {NOT_MAPPED}
        for other_ref, other_role in elsewhere.get(row.entity_id, []):
            label = campaign_names.get(other_ref) or other_ref
            row.elsewhere.append(f"{other_role} in {label}")
            forbidden = UNTRIGGERED if other_role == TRIGGERED else TRIGGERED
            row.allowed.discard(forbidden)
        if row.saved_role is not None:
            # The saved role stays selectable, so an unchanged mapping round-trips.
            row.allowed.add(row.saved_role)
        wanted = (selected or {}).get(row.entity_id, row.saved_role or NOT_MAPPED)
        row.current = wanted if wanted in row.allowed else NOT_MAPPED
    return sorted(rows.values(), key=lambda r: (r.greyed and r.saved_role is None,
                                                not r.listed, (r.name or "").lower(),
                                                r.entity_id))


def roles_from_form(form: Any) -> tuple[list[str], list[str]]:
    """``role:<id>`` radio values → (triggered, untriggered), in form order."""
    triggered: list[str] = []
    untriggered: list[str] = []
    for key in form.keys():
        if not str(key).startswith(ROLE_FIELD_PREFIX):
            continue
        entity_id = str(key)[len(ROLE_FIELD_PREFIX):].strip()
        value = str(form.get(key, ""))
        if not entity_id:
            continue
        if value == TRIGGERED:
            triggered.append(entity_id)
        elif value == UNTRIGGERED:
            untriggered.append(entity_id)
    return triggered, untriggered


__all__ = [
    "EntityRow",
    "NOT_MAPPED",
    "PICKER_TTL_S",
    "PickerCache",
    "PickerResult",
    "ROLE_FIELD_PREFIX",
    "TRIGGERED",
    "UNTRIGGERED",
    "entity_rows",
    "roles_from_form",
    "unmappable_reason",
]
