"""Mapping-entity validation against the platform.

Before an entity id is saved into a local mapping, the agent reads it from the platform with
:meth:`Connector.get_state` and accepts it only if all of these hold:

1. it exists at the mapped level inside the bound account (campaign on Google Ads, Meta and
   TikTok; insertion order on DV360);
2. its status is ACTIVE or PAUSED: never DRAFT (DV360 IOs never activated) and never
   archived/removed/deleted, or any status this build does not recognise;
3. the account the platform reports as its owner equals the mapped account.

The check is read-only and fail-soft: it never raises. Every outcome is a
:class:`EntityValidation` with a reason the UI and CLI can show. It runs for
real under DRY_RUN, because it changes nothing.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum

from agent.connectors.base import (
    Connector,
    ConnectorError,
    ConnectorErrorCode,
    EntityState,
)

logger = logging.getLogger(__name__)


class ValidationOutcome(StrEnum):
    OK = "ok"
    NOT_FOUND = "not_found"  # absent in the bound account, or not at the mapped level
    NOT_SWITCHABLE = "not_switchable"  # DRAFT, archived/removed, or an unknown status
    WRONG_ACCOUNT = "wrong_account"  # the platform names a different owning account
    ERROR = "error"  # credentials, rate limit, platform or transport failure


@dataclass(frozen=True)
class EntityValidation:
    entity_id: str
    outcome: ValidationOutcome
    detail: str
    state: EntityState | None = None
    error_code: ConnectorErrorCode | None = None

    @property
    def ok(self) -> bool:
        return self.outcome is ValidationOutcome.OK


def normalize_account_id(platform: str, account_id: str) -> str:
    """Compare-form of an account id: stripped; dashes removed on Google Ads (operators paste
    ``123-456-7890``); a leading ``act_`` removed on Meta (stored bare)."""
    value = (account_id or "").strip()
    if platform == "google_ads":
        value = value.replace("-", "")
    elif platform == "meta":
        value = value.removeprefix("act_")
    return value


async def validate_entity(
    connector: Connector, entity_id: str, *, expected_account_id: str
) -> EntityValidation:
    """Validate one entity id for a mapping on ``connector``'s platform."""
    entity_id = (entity_id or "").strip()
    platform = getattr(connector, "platform", "")
    if not entity_id:
        return EntityValidation(entity_id, ValidationOutcome.NOT_FOUND, "empty entity id")
    try:
        state = await connector.get_state(entity_id)
    except ConnectorError as exc:
        if exc.code is ConnectorErrorCode.CAMPAIGN_NOT_FOUND:
            return EntityValidation(
                entity_id, ValidationOutcome.NOT_FOUND, exc.message, error_code=exc.code
            )
        return EntityValidation(
            entity_id, ValidationOutcome.ERROR, exc.message, error_code=exc.code
        )
    except Exception as exc:  # noqa: BLE001 — fail-soft: report, never raise
        logger.exception("unexpected error validating %s entity %s", platform, entity_id)
        return EntityValidation(
            entity_id, ValidationOutcome.ERROR, f"unexpected error: {exc}",
            error_code=ConnectorErrorCode.PLATFORM_ERROR,
        )

    if not state.status.switchable:
        return EntityValidation(
            entity_id,
            ValidationOutcome.NOT_SWITCHABLE,
            f"status {state.raw_status or 'unknown'} ({state.status.value}): only ACTIVE or "
            "PAUSED entities can be mapped",
            state=state,
        )

    expected = normalize_account_id(platform, expected_account_id)
    actual = normalize_account_id(platform, state.account_id)
    if not expected or actual != expected:
        return EntityValidation(
            entity_id,
            ValidationOutcome.WRONG_ACCOUNT,
            f"belongs to account {actual or 'unknown'}, not the mapped account {expected}",
            state=state,
        )

    return EntityValidation(
        entity_id, ValidationOutcome.OK, f"{state.status.value}: {state.name or ''}".strip(),
        state=state,
    )


async def validate_entities(
    connector: Connector, entity_ids: Iterable[str], *, expected_account_id: str
) -> list[EntityValidation]:
    """Validate several ids, one at a time (a platform failure on one doesn't stop the rest).

    Duplicates (after stripping) are reported once each, in input order.
    """
    out: list[EntityValidation] = []
    seen: set[str] = set()
    for raw in entity_ids:
        entity_id = (raw or "").strip()
        if entity_id in seen:
            continue
        seen.add(entity_id)
        out.append(
            await validate_entity(connector, entity_id, expected_account_id=expected_account_id)
        )
    return out


__all__ = [
    "EntityValidation",
    "ValidationOutcome",
    "normalize_account_id",
    "validate_entity",
    "validate_entities",
]
