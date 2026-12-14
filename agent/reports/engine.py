"""The report engine: pure functions over decrypted daily metric rows.

Per SyncPulse campaign and platform:

- **Sets.** The triggered set on day *d* is every entity whose ``mapping_history`` role on
  *d* was triggered; the same for untriggered. A *change day* (add, remove or role change)
  is shown but left out of every total and of uplift. A day the entity was not mapped at
  all (e.g. backfill before the mapping) is left out too and counted.
- **Totals** run over entity-days: impressions, clicks, video views, engagements and cost.
  Cost stays :class:`~decimal.Decimal` and is **never summed across currencies**: a group
  that holds more than one currency (or an unknown one next to a known one) has no single
  cost and no cost ratios; it is reported per currency instead.
- **Rates** use the definitions of :mod:`agent.metrics.exact_rates` (EXACT by default):
  ``Σ numerator ÷ Σ denominator × 100``. "Video views" and "engagements" are the numerators
  of the view and engagement definitions, so CPV / CPE use the same counts as
  the rates beside them (as the backend does for its count platforms).
- **Formulas and roundings** match SyncPulse's own reporting:

  =================  =========================================
  figure             formula
  =================  =========================================
  ctr                clicks / impressions × 100, 3 dp
  cpc                cost / clicks, 4 dp
  cpm                cost / impressions × 1000, 4 dp
  cpv                cost / video views, 6 dp
  cpe                cost / engagements, 6 dp
  engagement rate    eng_num / eng_den × 100, 3 dp
  view rate          view_num / view_den × 100, 2 dp
  cost               Σ cost, 2 dp
  uplift(t, u)       (t − u) / u × 100, none when u is 0;
                     on the UNROUNDED rates
  ==================  =========================================

  Rounding is half to even (Python's ``round``) on the exact Decimal value. Uplift is
  computed on unrounded rates and shown with 2 decimals (a display choice).

- **Deviations from the backend, on purpose.** A ratio whose denominator is 0 is *none*
  (shown "—"), where the backend returns 0; so uplift is none when either side has no
  denominator (the backend would report −100 % for a triggered set with no impressions).
  An undecryptable row is *unreadable*: counted and reported, never added as 0.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from decimal import ROUND_HALF_EVEN, Decimal, InvalidOperation
from typing import Any

from agent.metrics import exact_rates
from agent.metrics.history import CHANGED

TRIGGERED = "triggered"
UNTRIGGERED = "untriggered"
ROLES = (TRIGGERED, UNTRIGGERED)

#: Decimal places per figure (backend ``derived_metrics``; cost from the totals).
PLACES: dict[str, int] = {
    "ctr": 3, "cpc": 4, "cpm": 4, "cpv": 6, "cpe": 6, "engagement_rate": 3, "view_rate": 2,
    "cost": 2, "uplift": 2,
}

RATES = ("ctr", "engagement_rate", "view_rate")
COST_RATIOS = ("cpc", "cpm", "cpv", "cpe")


def quantize(value: Decimal | None, places: int) -> Decimal | None:
    if value is None:
        return None
    return value.quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_EVEN)


def rounded(name: str, value: Decimal | None) -> Decimal | None:
    """``value`` rounded as the backend shows ``name`` (:data:`PLACES`)."""
    return quantize(value, PLACES[name])


def uplift(t: Decimal | None, u: Decimal | None) -> Decimal | None:
    """(t − u) / u × 100; none when u is 0 or either side has no value (platform.py:953-956)."""
    if t is None or u is None or u == 0:
        return None
    return (t - u) / u * 100


def _num(value: Any) -> Decimal:
    if value is None or isinstance(value, bool):
        return Decimal(0)
    try:
        out = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return Decimal(0)
    return out if out.is_finite() else Decimal(0)


def _cost(value: Any) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        out = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return out if out.is_finite() else None


@dataclass(frozen=True)
class ReportRow:
    """One decrypted ``metric_rows`` row. ``values`` None = unreadable."""

    entity_id: str
    account_id: str
    date: str  # account day, YYYY-MM-DD
    currency: str | None
    values: Mapping[str, Any] | None
    partial: bool = False
    entity_name: str | None = None

    @property
    def unreadable(self) -> bool:
        return self.values is None


@dataclass(frozen=True)
class Figures:
    """Totals and derived figures of one group of entity-days (unrounded Decimals)."""

    entity_days: int
    impressions: int
    clicks: int
    video_views: int
    engagements: int
    currencies: tuple[str | None, ...]
    cost: Decimal | None  # None when the group mixes currencies or has no cost at all
    cost_missing_days: int
    ctr: Decimal | None
    cpc: Decimal | None
    cpm: Decimal | None
    cpv: Decimal | None
    cpe: Decimal | None
    engagement_rate: Decimal | None
    view_rate: Decimal | None
    engagement_unknown_days: int
    view_unknown_days: int

    @property
    def mixed_currency(self) -> bool:
        return len(self.currencies) > 1

    @property
    def currency(self) -> str | None:
        return self.currencies[0] if len(self.currencies) == 1 else None

    def shown(self, name: str) -> Decimal | None:
        return rounded(name, getattr(self, name))


class Bucket:
    """Accumulates readable rows of one group; :meth:`figures` derives everything."""

    def __init__(self, platform: str, mode: str) -> None:
        self.platform = platform
        self.mode = mode
        self.values: list[Mapping[str, Any]] = []
        self.currencies: set[str | None] = set()
        self.cost = Decimal(0)
        self.cost_days = 0
        self.cost_missing = 0

    def add(self, row: ReportRow) -> None:
        assert row.values is not None
        self.values.append(row.values)
        self.currencies.add(row.currency)
        cost = _cost(row.values.get("cost"))
        if cost is None:
            self.cost_missing += 1
        else:
            self.cost += cost
            self.cost_days += 1

    def figures(self) -> Figures:
        eng_def = exact_rates.definition(self.platform, exact_rates.ENGAGEMENT, self.mode)
        view_def = exact_rates.definition(self.platform, exact_rates.VIEW, self.mode)
        rows = self.values
        impressions = int(sum((_num(v.get("impressions")) for v in rows), Decimal(0)))
        clicks = int(sum((_num(v.get("clicks")) for v in rows), Decimal(0)))
        eng = exact_rates.rate_inputs(eng_def, rows)
        view = exact_rates.rate_inputs(view_def, rows)
        engagements, video_views = int(eng.numerator), int(view.numerator)
        ordered = tuple(sorted(self.currencies, key=lambda c: (c is None, c or "")))
        cost = self.cost if (len(ordered) == 1 and self.cost_days) else None
        return Figures(
            entity_days=len(rows), impressions=impressions, clicks=clicks,
            video_views=video_views, engagements=engagements, currencies=ordered,
            cost=cost, cost_missing_days=self.cost_missing,
            ctr=(Decimal(clicks) / impressions * 100) if impressions else None,
            cpc=(cost / clicks) if (cost is not None and clicks) else None,
            cpm=(cost / impressions * 1000) if (cost is not None and impressions) else None,
            cpv=(cost / video_views) if (cost is not None and video_views) else None,
            cpe=(cost / engagements) if (cost is not None and engagements) else None,
            engagement_rate=(eng.numerator / eng.denominator * 100
                             if eng.denominator > 0 else None),
            view_rate=(view.numerator / view.denominator * 100
                       if view.denominator > 0 else None),
            engagement_unknown_days=eng.unknown_days, view_unknown_days=view.unknown_days,
        )


@dataclass(frozen=True)
class Group:
    """A role's figures for a range or a day: all currencies, and per currency."""

    all: Figures
    by_currency: dict[str | None, Figures]
    unreadable: int

    @property
    def mixed_currency(self) -> bool:
        return self.all.mixed_currency


@dataclass
class _GroupAcc:
    platform: str
    mode: str
    all: Bucket = field(init=False)
    per: dict[str | None, Bucket] = field(default_factory=dict)
    unreadable: int = 0

    def __post_init__(self) -> None:
        self.all = Bucket(self.platform, self.mode)

    def add(self, row: ReportRow) -> None:
        if row.unreadable:
            self.unreadable += 1
            return
        self.all.add(row)
        if row.currency not in self.per:
            self.per[row.currency] = Bucket(self.platform, self.mode)
        self.per[row.currency].add(row)

    def group(self) -> Group:
        return Group(all=self.all.figures(),
                     by_currency={c: b.figures() for c, b in self.per.items()},
                     unreadable=self.unreadable)


@dataclass(frozen=True)
class DayRow:
    date: str
    partial: bool
    roles: dict[str, Group]
    changed: int  # entity-days on a change day (shown, left out of the totals)
    unreadable: int  # every unreadable entity-day of the date, whatever its role


@dataclass(frozen=True)
class EntityRow:
    entity_id: str
    account_id: str
    name: str | None
    role: str
    group: Group
    changed_days: int


@dataclass(frozen=True)
class PlatformReport:
    platform: str
    mode: str
    labels: dict[str, str]  # "engagement" / "view" → the definition's label
    totals: dict[str, Group]
    uplift: dict[str, Decimal | None]
    days: list[DayRow]
    entities: list[EntityRow]
    changed_entity_days: int
    outside_mapping_entity_days: int
    unreadable_entity_days: int
    currencies: tuple[str | None, ...]
    partial_dates: tuple[str, ...]

    @property
    def has_data(self) -> bool:
        return bool(self.days)


def _in_range(day: str, date_from: str | None, date_to: str | None) -> bool:
    return (date_from is None or day >= date_from) and (date_to is None or day <= date_to)


def build_platform_report(platform: str, rows: Iterable[ReportRow],
                          roles: Mapping[tuple[str, str, str], str], *,
                          mode: str = exact_rates.DEFAULT_MODE,
                          date_from: str | None = None,
                          date_to: str | None = None) -> PlatformReport:
    """Aggregate one platform of one campaign.

    ``roles`` maps ``(account_id, entity_id, day)`` to ``triggered`` / ``untriggered`` /
    :data:`~agent.metrics.history.CHANGED`; a row whose key is absent was not mapped that
    day. ``date_from`` / ``date_to`` (inclusive, account days) filter the rows.
    """
    mode = exact_rates.resolve_mode(mode)
    totals = {r: _GroupAcc(platform, mode) for r in ROLES}
    per_day: dict[str, dict[str, _GroupAcc]] = {}
    day_changed: dict[str, int] = {}
    day_unreadable: dict[str, int] = {}
    day_partial: dict[str, bool] = {}
    per_entity: dict[tuple[str, str, str], _GroupAcc] = {}
    entity_names: dict[tuple[str, str], str | None] = {}
    entity_changed: dict[tuple[str, str], int] = {}
    changed = outside = unreadable = 0
    currencies: set[str | None] = set()
    for row in rows:
        if not _in_range(row.date, date_from, date_to):
            continue
        key = (row.account_id, row.entity_id)
        if row.entity_name:
            entity_names[key] = row.entity_name
        else:
            entity_names.setdefault(key, None)
        if row.unreadable:
            unreadable += 1
            day_unreadable[row.date] = day_unreadable.get(row.date, 0) + 1
        role = roles.get((row.account_id, row.entity_id, row.date))
        if role is None:
            outside += 1
            continue
        day_partial[row.date] = day_partial.get(row.date, False) or row.partial
        per_day.setdefault(row.date, {r: _GroupAcc(platform, mode) for r in ROLES})
        if role == CHANGED:
            changed += 1
            day_changed[row.date] = day_changed.get(row.date, 0) + 1
            entity_changed[key] = entity_changed.get(key, 0) + 1
            continue
        if role not in totals:
            outside += 1
            continue
        if not row.unreadable:
            currencies.add(row.currency)
        totals[role].add(row)
        per_day[row.date][role].add(row)
        acc = per_entity.setdefault((row.account_id, row.entity_id, role),
                                    _GroupAcc(platform, mode))
        acc.add(row)
    groups = {r: totals[r].group() for r in ROLES}
    lift = {name: uplift(getattr(groups[TRIGGERED].all, name),
                         getattr(groups[UNTRIGGERED].all, name)) for name in RATES}
    days = [
        DayRow(date=d, partial=day_partial.get(d, False),
               roles={r: accs[r].group() for r in ROLES},
               changed=day_changed.get(d, 0), unreadable=day_unreadable.get(d, 0))
        for d, accs in sorted(per_day.items())
    ]
    entities = [
        EntityRow(entity_id=e, account_id=a, name=entity_names.get((a, e)), role=role,
                  group=acc.group(), changed_days=entity_changed.get((a, e), 0))
        for (a, e, role), acc in sorted(per_entity.items(),
                                        key=lambda kv: (ROLES.index(kv[0][2]), kv[0][1]))
    ]
    # Entities seen only on change days still get a row, so the table names them.
    seen = {(x.account_id, x.entity_id) for x in entities}
    for (a, e), n in sorted(entity_changed.items()):
        if (a, e) not in seen:
            entities.append(EntityRow(entity_id=e, account_id=a, name=entity_names.get((a, e)),
                                      role=CHANGED,
                                      group=_GroupAcc(platform, mode).group(),
                                      changed_days=n))
    defs = exact_rates.DEFINITIONS[mode][platform]
    return PlatformReport(
        platform=platform, mode=mode,
        labels={k: v.label for k, v in defs.items()},
        totals=groups, uplift=lift, days=days, entities=entities,
        changed_entity_days=changed, outside_mapping_entity_days=outside,
        unreadable_entity_days=unreadable,
        currencies=tuple(sorted(currencies, key=lambda c: (c is None, c or ""))),
        partial_dates=tuple(sorted(d for d, p in day_partial.items() if p)),
    )


__all__ = [
    "Bucket", "COST_RATIOS", "DayRow", "EntityRow", "Figures", "Group", "PLACES",
    "PlatformReport", "RATES", "ROLES", "ReportRow", "TRIGGERED", "UNTRIGGERED",
    "build_platform_report", "quantize", "rounded", "uplift",
]
