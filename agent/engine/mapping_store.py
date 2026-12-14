"""Local mappings: per SyncPulse campaign, per platform, one binding with entity lists.

A binding is ``(campaign_ref, platform) → (auth slot, account, triggered ids, untriggered
ids)``. Only the local operator creates one (§10 item 2); nothing from the feed reaches here.

**Rules** (enforced here with readable errors, and again by the database itself):

- **One binding:** one binding (one auth slot, one account) per platform per campaign.
- **Identity:** entity identity is ``(platform, account, entity_id)``. An entity in both lists,
  twice in one list, or with the other role in any other campaign is refused. The same role in
  several campaigns is allowed (any-open-window semantics in the engine).
- **Timing:** edits take effect from the next window. A removed entity goes back to
  baseline immediately and leaves this campaign's open windows. A role or account change is
  remove + add. Saving while a window of the campaign is open is allowed, with a warning.
- **Validation:** every added entity (all of them when the auth slot changes) is read from the
  platform with ``get_state`` and accepted only if it exists at the mapped level in the bound
  account and is ACTIVE or PAUSED.

**Confirmation flow.** :meth:`MappingStore.plan_save` / :meth:`plan_delete` validate and
return a :class:`MappingPlan` that names every affected entity and what applying baseline
does to it now. Nothing is written until :meth:`MappingStore.apply` is called with
``confirmed=True``; a plan made against a mapping that has changed since is refused. Under
DRY_RUN the mapping is saved and the baseline runs through the connectors' dry-run path, so
it only logs.
"""

from __future__ import annotations

import hashlib
import logging
import sqlite3
import uuid
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from agent.connectors.validation import (
    EntityValidation,
    normalize_account_id,
    validate_entities,
)
from agent.db.schema import PLATFORMS
from agent.engine import state
from agent.engine.clock import Clock, ts
from agent.metrics import history

if TYPE_CHECKING:
    from agent.activity.recorder import ActivityRecorder
    from agent.db import Database
    from agent.engine.executor import ActionRecord, ConnectorSource, Executor

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Binding:
    campaign_ref: str
    platform: str
    auth_slot_id: str
    account_id: str
    triggered: tuple[str, ...]
    untriggered: tuple[str, ...]
    names: dict[str, str | None] = field(default_factory=dict, compare=False)

    def role_of(self, entity_id: str) -> str | None:
        if entity_id in self.triggered:
            return state.TRIGGERED
        if entity_id in self.untriggered:
            return state.UNTRIGGERED
        return None


@dataclass(frozen=True)
class EntityChange:
    """One affected entity, as the confirmation names it."""

    entity_id: str
    role: str
    change: str  # "add" | "remove"
    action: str  # what applying baseline does now: "pause" | "enable" | "none"
    name: str | None = None
    note: str = ""

    def describe(self, platform: str, account_id: str) -> str:
        verb = {"pause": "PAUSE", "enable": "ENABLE", "none": "no change"}[self.action]
        label = f"{platform} {account_id}/{self.entity_id}"
        if self.name:
            label += f" ({self.name})"
        text = f"{verb}: {label}, {self.change} as {self.role}"
        return f"{text}; {self.note}" if self.note else text


@dataclass
class MappingPlan:
    kind: str  # "save" | "delete"
    campaign_ref: str
    platform: str
    auth_slot_id: str
    account_id: str
    triggered: tuple[str, ...]
    untriggered: tuple[str, ...]
    fingerprint: str
    dry_run: bool
    errors: list[str] = field(default_factory=list)
    validations: list[EntityValidation] = field(default_factory=list)
    changes: list[EntityChange] = field(default_factory=list)
    open_windows: list[str] = field(default_factory=list)
    names: dict[str, str | None] = field(default_factory=dict)
    statuses: dict[str, str] = field(default_factory=dict)
    binding_changes: bool = False

    @property
    def ok(self) -> bool:
        return not self.errors

    @property
    def needs_write(self) -> bool:
        return bool(self.changes) or self.binding_changes

    @property
    def warning(self) -> str | None:
        """The UI warns when saving during an open window."""
        if not self.open_windows:
            return None
        return (
            f"{len(self.open_windows)} window(s) of this campaign are open. Additions take "
            "effect from the next window; removed entities go back to baseline now."
        )

    def confirmation_lines(self) -> list[str]:
        lines = [c.describe(self.platform, self.account_id) for c in self.changes]
        if self.dry_run:
            lines.append("DRY RUN: nothing will be switched; the connectors only log.")
        if self.warning:
            lines.append(f"WARNING: {self.warning}")
        return lines


@dataclass(frozen=True)
class ApplyResult:
    applied: bool
    reason: str = ""
    actions: list[ActionRecord] = field(default_factory=list)


class MappingError(ValueError):
    pass


class MappingStore:
    def __init__(
        self,
        db: Database,
        connectors: ConnectorSource,
        clock: Clock,
        *,
        dry_run: bool,
        executor: Executor | None = None,
        on_applied: Callable[[], None] | None = None,
        activity: ActivityRecorder | None = None,
    ) -> None:
        self._db = db
        self._connectors = connectors
        self._clock = clock
        self._dry_run = dry_run
        self._executor = executor
        self._on_applied = on_applied
        self._activity = activity

    # --- reads --------------------------------------------------------------------------

    def binding(self, campaign_ref: str, platform: str) -> Binding | None:
        return self._binding(self._db.query, campaign_ref, platform)

    def bindings(self, campaign_ref: str) -> dict[str, Binding]:
        out: dict[str, Binding] = {}
        for row in self._db.query(
            "SELECT platform FROM mapping_bindings WHERE campaign_ref = ? ORDER BY platform",
            (campaign_ref,),
        ):
            b = self.binding(campaign_ref, row["platform"])
            if b is not None:
                out[b.platform] = b
        return out

    def mapped_campaigns(self) -> list[str]:
        return [
            r["campaign_ref"]
            for r in self._db.query(
                "SELECT DISTINCT campaign_ref FROM mapping_bindings ORDER BY campaign_ref"
            )
        ]

    @staticmethod
    def _binding(query, campaign_ref: str, platform: str) -> Binding | None:
        rows = query(
            "SELECT id, auth_slot_id, account_id FROM mapping_bindings "
            "WHERE campaign_ref = ? AND platform = ?",
            (campaign_ref, platform),
        )
        rows = list(rows)
        if not rows:
            return None
        b = rows[0]
        ents = list(query(
            "SELECT entity_id, role, entity_name FROM mapping_entities WHERE binding_id = ? "
            "ORDER BY id",
            (b["id"],),
        ))
        return Binding(
            campaign_ref=campaign_ref,
            platform=platform,
            auth_slot_id=b["auth_slot_id"],
            account_id=b["account_id"],
            triggered=tuple(e["entity_id"] for e in ents if e["role"] == state.TRIGGERED),
            untriggered=tuple(e["entity_id"] for e in ents if e["role"] == state.UNTRIGGERED),
            names={e["entity_id"]: e["entity_name"] for e in ents},
        )

    # --- plan ---------------------------------------------------------------------------

    async def plan_save(
        self,
        campaign_ref: str,
        platform: str,
        *,
        auth_slot_id: str,
        account_id: str,
        triggered: Iterable[str],
        untriggered: Iterable[str],
    ) -> MappingPlan:
        """Validate a binding and list what saving it would change (writes nothing)."""
        campaign_ref = _canonical_ref(campaign_ref)
        account = normalize_account_id(platform, account_id) if platform else ""
        trig, trig_errors = _clean_list(triggered, "triggered")
        untrig, untrig_errors = _clean_list(untriggered, "untriggered")
        current = self.binding(campaign_ref, platform) if campaign_ref else None
        plan = MappingPlan(
            kind="save", campaign_ref=campaign_ref, platform=platform,
            auth_slot_id=(auth_slot_id or "").strip(), account_id=account,
            triggered=trig, untriggered=untrig, fingerprint=_fingerprint(current),
            dry_run=self._dry_run, errors=[*trig_errors, *untrig_errors],
        )
        if not campaign_ref:
            plan.errors.append("campaign_ref must be a canonical UUID")
        if platform not in PLATFORMS:
            plan.errors.append(f"unknown platform {platform!r}")
        if not plan.auth_slot_id:
            plan.errors.append("an auth slot is required")
        if not account:
            plan.errors.append("an account id is required")
        both = sorted(set(trig) & set(untrig))
        if both:
            plan.errors.append(f"in both lists: {', '.join(both)}")
        if not trig and not untrig:
            plan.errors.append("no entities: delete the binding instead")
        if plan.errors:
            return plan

        # Entities with the other role in another campaign.
        for entity_id in (*trig, *untrig):
            role = state.TRIGGERED if entity_id in trig else state.UNTRIGGERED
            for other in self._db.query(
                "SELECT b.campaign_ref, e.role FROM mapping_entities e "
                "JOIN mapping_bindings b ON b.id = e.binding_id "
                "WHERE e.platform = ? AND e.account_id = ? AND e.entity_id = ? "
                "AND b.campaign_ref <> ?",
                (platform, account, entity_id, campaign_ref),
            ):
                if other["role"] != role:
                    plan.errors.append(
                        f"{entity_id} is {other['role']} in campaign {other['campaign_ref']}; an "
                        "entity can't have both roles"
                    )
        if plan.errors:
            return plan

        # Diff (an account change is remove + add).
        old_pairs: set[tuple[str, str]] = set()
        if current is not None and current.account_id == account:
            old_pairs = {(e, state.TRIGGERED) for e in current.triggered} | {
                (e, state.UNTRIGGERED) for e in current.untriggered
            }
        new_pairs = {(e, state.TRIGGERED) for e in trig} | {(e, state.UNTRIGGERED) for e in untrig}
        removed: list[tuple[str, str, str]] = []  # (entity_id, role, account)
        if current is not None and current.account_id != account:
            removed = [(e, state.TRIGGERED, current.account_id) for e in current.triggered] + [
                (e, state.UNTRIGGERED, current.account_id) for e in current.untriggered
            ]
        else:
            removed = [(e, r, account) for (e, r) in sorted(old_pairs - new_pairs)]
        added = [p for p in sorted(new_pairs - old_pairs)]
        slot_changed = current is not None and current.auth_slot_id != plan.auth_slot_id
        plan.binding_changes = current is None or slot_changed or current.account_id != account

        # Validation through the binding's own connector.
        to_validate = [e for e, _ in added]
        if slot_changed:
            to_validate = list(dict.fromkeys([*trig, *untrig]))
        if to_validate:
            try:
                connector, reason = self._connectors.get_with_reason(
                    plan.auth_slot_id, platform, account
                )
            except Exception as exc:  # noqa: BLE001
                connector, reason = None, exc
            if connector is None:
                plan.errors.append(
                    f"auth slot {plan.auth_slot_id} can't be used for {platform} account "
                    f"{account}: {getattr(reason, 'value', reason)}"
                )
                return plan
            plan.validations = await validate_entities(
                connector, to_validate, expected_account_id=account
            )
            for v in plan.validations:
                if not v.ok:
                    plan.errors.append(f"{v.entity_id}: {v.outcome.value}: {v.detail}")
                elif v.state is not None:
                    plan.names[v.entity_id] = v.state.name
                    plan.statuses[v.entity_id] = v.state.raw_status
        if plan.errors:
            return plan

        open_here = self._open_windows(campaign_ref)
        plan.open_windows = open_here
        names = current.names if current else {}
        for entity_id, role, acct in removed:
            plan.changes.append(self._change(
                campaign_ref, platform, acct, entity_id, role, "remove",
                names.get(entity_id), open_here,
            ))
        for entity_id, role in added:
            plan.changes.append(self._change(
                campaign_ref, platform, account, entity_id, role, "add",
                plan.names.get(entity_id), open_here,
            ))
        return plan

    async def plan_delete(self, campaign_ref: str, platform: str) -> MappingPlan:
        campaign_ref = _canonical_ref(campaign_ref)
        current = self.binding(campaign_ref, platform) if campaign_ref else None
        plan = MappingPlan(
            kind="delete", campaign_ref=campaign_ref, platform=platform,
            auth_slot_id=current.auth_slot_id if current else "",
            account_id=current.account_id if current else "",
            triggered=(), untriggered=(), fingerprint=_fingerprint(current),
            dry_run=self._dry_run,
        )
        if current is None:
            plan.errors.append(f"no {platform} binding for campaign {campaign_ref}")
            return plan
        plan.binding_changes = True
        plan.open_windows = self._open_windows(campaign_ref)
        for entity_id, role in [(e, state.TRIGGERED) for e in current.triggered] + [
            (e, state.UNTRIGGERED) for e in current.untriggered
        ]:
            plan.changes.append(self._change(
                campaign_ref, platform, current.account_id, entity_id, role, "remove",
                current.names.get(entity_id), plan.open_windows,
            ))
        return plan

    def _open_windows(self, campaign_ref: str) -> list[str]:
        return [
            r["window_id"]
            for r in self._db.query(
                "SELECT window_id FROM windows WHERE campaign_ref = ? AND state = 'open' "
                "AND ends_at > ? ORDER BY ends_at",
                (campaign_ref, ts(self._clock.now())),
            )
        ]

    def _change(
        self, campaign_ref, platform, account, entity_id, role, change, name, open_here
    ) -> EntityChange:
        verb = "pause" if state.baseline(role) == state.PAUSED else "enable"
        notes: list[str] = []
        holders = [
            r["campaign_ref"]
            for r in self._db.query(
                "SELECT DISTINCT w.campaign_ref FROM window_entities we "
                "JOIN windows w ON w.window_id = we.window_id "
                "WHERE w.state = 'open' AND w.ends_at > ? AND w.campaign_ref <> ? "
                "AND we.platform = ? AND we.account_id = ? AND we.entity_id = ? AND we.role = ?",
                (ts(self._clock.now()), campaign_ref, platform, account, entity_id, role),
            )
        ]
        if holders:
            verb = "none"
            notes.append(
                "kept in its windowed state by an open window of campaign "
                f"{', '.join(holders)} until that window ends"
            )
        if change == "remove" and open_here:
            in_open = self._db.query(
                f"SELECT 1 FROM window_entities WHERE platform = ? AND account_id = ? "
                f"AND entity_id = ? AND window_id IN ({','.join('?' for _ in open_here)})",
                (platform, account, entity_id, *open_here),
            )
            if in_open:
                notes.append("leaves the open window of this campaign now")
        if change == "add" and open_here:
            notes.append("joins from the next window")
        return EntityChange(entity_id, role, change, verb, name, "; ".join(notes))

    # --- apply --------------------------------------------------------------------

    async def apply(self, plan: MappingPlan, *, confirmed: bool) -> ApplyResult:
        """Write the plan and apply baseline to the affected entities, only if confirmed."""
        if not confirmed:
            logger.info(
                "mapping %s %s/%s not applied: not confirmed", plan.kind, plan.campaign_ref,
                plan.platform,
            )
            return ApplyResult(False, "not confirmed")
        if not plan.ok:
            return ApplyResult(False, "plan has errors: " + "; ".join(plan.errors))
        now = self._clock.now()
        try:
            with self._db.transaction() as conn:
                current = self._binding(
                    lambda sql, p=(): conn.execute(sql, p).fetchall(),
                    plan.campaign_ref, plan.platform,
                )
                if _fingerprint(current) != plan.fingerprint:
                    return ApplyResult(False, "the mapping changed since this plan; plan again")
                self._write(conn, plan, current, now)
                if self._activity is not None:
                    # The operator's confirmed change, in the transaction that writes it.
                    verb = "saved" if plan.kind == "save" else "removed"
                    self._activity.add(conn, self._activity.make(
                        "operator", "mapping_applied", actor="operator", at=now,
                        summary=f"mapping {verb} for {plan.platform} (account "
                                f"{plan.account_id or '-'}): {len(plan.triggered)} triggered, "
                                f"{len(plan.untriggered)} untriggered; "
                                f"{len(plan.changes)} change(s) confirmed",
                        campaign_ref=plan.campaign_ref, platform=plan.platform,
                        account=plan.account_id or None, result="applied",
                        detail={"kind": plan.kind, "auth_slot_id": plan.auth_slot_id,
                                "triggered": list(plan.triggered),
                                "untriggered": list(plan.untriggered),
                                "changes": [c.describe(plan.platform, plan.account_id)
                                            for c in plan.changes],
                                "open_windows": plan.open_windows},
                    ))
        except sqlite3.IntegrityError as exc:
            logger.warning("mapping %s refused by the database: %s", plan.campaign_ref, exc)
            return ApplyResult(False, f"refused by the database: {exc}")

        for line in plan.confirmation_lines():
            logger.info("mapping %s %s: %s", plan.campaign_ref, plan.platform, line)
        if plan.dry_run and plan.changes:
            logger.warning(
                "DRY RUN: mapping saved; baseline for %d entit(ies) runs through the dry-run "
                "path only (logs, no platform change)", len(plan.changes),
            )
        actions: list[ActionRecord] = []
        if self._executor is not None:
            actions = await self._executor.run_due()
        if self._on_applied is not None:
            self._on_applied()
        return ApplyResult(True, "applied", actions)

    def _write(self, conn: sqlite3.Connection, plan: MappingPlan, current: Binding | None,
               now) -> None:
        now_s = ts(now)
        open_here = [
            r["window_id"]
            for r in conn.execute(
                "SELECT window_id FROM windows WHERE campaign_ref = ? AND state = 'open'",
                (plan.campaign_ref,),
            )
        ]

        def leave_open_windows(account: str, entity_id: str) -> None:
            if open_here:
                conn.execute(
                    f"DELETE FROM window_entities WHERE platform = ? AND account_id = ? "
                    f"AND entity_id = ? AND window_id IN ({','.join('?' for _ in open_here)})",
                    (plan.platform, account, entity_id, *open_here),
                )

        removals = [c for c in plan.changes if c.change == "remove"]
        additions = [c for c in plan.changes if c.change == "add"]
        old_account = current.account_id if current else plan.account_id
        old_slot = current.auth_slot_id if current else plan.auth_slot_id

        binding_id = None
        if current is not None:
            binding_id = conn.execute(
                "SELECT id FROM mapping_bindings WHERE campaign_ref = ? AND platform = ?",
                (plan.campaign_ref, plan.platform),
            ).fetchone()["id"]

        for c in removals:
            key = state.EntityKey(plan.platform, old_account, c.entity_id)
            if binding_id is not None:
                conn.execute(
                    "DELETE FROM mapping_entities WHERE binding_id = ? AND entity_id = ?",
                    (binding_id, c.entity_id),
                )
            leave_open_windows(old_account, c.entity_id)
            state.owe_restore(conn, key, role=c.role, auth_slot_id=old_slot, now=now)
            # Close the entity's history span in the same transaction.
            history.record_removed(conn, campaign_ref=plan.campaign_ref,
                                   platform=plan.platform, account_id=old_account,
                                   entity_id=c.entity_id, now=now)

        if plan.kind == "delete" or (current is not None and current.account_id != plan.account_id):
            conn.execute("DELETE FROM mapping_bindings WHERE id = ?", (binding_id,))
            binding_id = None
        if plan.kind == "delete":
            return

        if binding_id is None:
            binding_id = conn.execute(
                "INSERT INTO mapping_bindings (campaign_ref, platform, auth_slot_id, account_id, "
                "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
                (plan.campaign_ref, plan.platform, plan.auth_slot_id, plan.account_id, now_s,
                 now_s),
            ).lastrowid
        elif current is not None and current.auth_slot_id != plan.auth_slot_id:
            conn.execute(
                "UPDATE mapping_bindings SET auth_slot_id = ?, updated_at = ? WHERE id = ?",
                (plan.auth_slot_id, now_s, binding_id),
            )
        else:
            conn.execute(
                "UPDATE mapping_bindings SET updated_at = ? WHERE id = ?", (now_s, binding_id)
            )

        for c in additions:
            key = state.EntityKey(plan.platform, plan.account_id, c.entity_id)
            conn.execute(
                "INSERT INTO mapping_entities (binding_id, platform, account_id, entity_id, role, "
                "entity_name, validated_status, validated_at, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (binding_id, plan.platform, plan.account_id, c.entity_id, c.role,
                 plan.names.get(c.entity_id), plan.statuses.get(c.entity_id), now_s, now_s),
            )
            history.record_added(conn, campaign_ref=plan.campaign_ref, platform=plan.platform,
                                 account_id=plan.account_id, entity_id=c.entity_id,
                                 role=c.role, entity_name=plan.names.get(c.entity_id),
                                 now=now)
            state.owe_restore(conn, key, role=c.role, auth_slot_id=plan.auth_slot_id, now=now)


def _canonical_ref(value: str) -> str:
    try:
        parsed = uuid.UUID(str(value))
    except (ValueError, TypeError, AttributeError):
        return ""
    return str(parsed) if str(parsed) == value else ""


def _clean_list(values: Iterable[str], label: str) -> tuple[tuple[str, ...], list[str]]:
    out: list[str] = []
    errors: list[str] = []
    for raw in values or ():
        value = str(raw).strip()
        if not value:
            continue
        if value in out:
            errors.append(f"{value} is listed twice in {label}")
            continue
        out.append(value)
    return tuple(out), errors


def _fingerprint(binding: Binding | None) -> str:
    if binding is None:
        return "none"
    text = "|".join([
        binding.auth_slot_id, binding.account_id,
        ",".join(sorted(binding.triggered)), ",".join(sorted(binding.untriggered)),
    ])
    return hashlib.sha256(text.encode()).hexdigest()


__all__ = [
    "MappingStore",
    "MappingPlan",
    "MappingError",
    "EntityChange",
    "Binding",
    "ApplyResult",
]
