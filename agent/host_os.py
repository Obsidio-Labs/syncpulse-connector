"""The VM's operating system age (display only).

On Google Cloud, ``deploy/gcp/install.sh`` and ``update.sh`` write three values into the VM's
start-up file: the boot image (``OBSIDIO_HOST_OS_IMAGE``), Google's publish date of it
(``OBSIDIO_HOST_OS_IMAGE_DATE``) and the day ``update.sh`` last refreshed the image or found
it current (``OBSIDIO_HOST_OS_CHECKED_DATE``). The dashboard and the go-live checks ask for
``update.sh --os-only`` when the last check is more than :data:`MAX_AGE_DAYS` old.
Off Google Cloud (Docker, development) the values are unset and nothing is shown.

Container-Optimized OS automatic updates stay off on purpose: they reboot at a time of their
own choosing and could stop the connector during a window. ``update.sh`` waits for open
windows first.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime

from agent.config import AgentSettings

#: Days after the last refresh / check before the notice shows.
MAX_AGE_DAYS = 30

NOTICE_CODE = "HOST_OS_OLD"


def _date(raw: str | None) -> date | None:
    if not raw:
        return None
    try:
        return date.fromisoformat(raw.strip()[:10])
    except ValueError:
        return None


@dataclass(frozen=True)
class HostOs:
    image: str | None
    image_date: date | None
    checked_date: date | None
    today: date

    @property
    def known(self) -> bool:
        return self.checked_date is not None or self.image is not None

    @property
    def days_since_check(self) -> int | None:
        if self.checked_date is None:
            return None
        return (self.today - self.checked_date).days

    @property
    def stale(self) -> bool:
        days = self.days_since_check
        return days is not None and days > MAX_AGE_DAYS

    def notice(self) -> dict[str, str] | None:
        """The dashboard alert, or None."""
        if not self.stale:
            return None
        return {
            "level": "warning",
            "code": NOTICE_CODE,
            "message": (
                f"The connector's operating system was last updated or checked "
                f"{self.days_since_check} days ago. Run update.sh --os-only from Cloud Shell: "
                "it waits until no window is open, installs a newer system image if Google "
                "published one, and restarts the connector."
            ),
        }


def host_os(settings: AgentSettings, now: datetime) -> HostOs:
    return HostOs(
        image=(settings.host_os_image or "").strip() or None,
        image_date=_date(settings.host_os_image_date),
        checked_date=_date(settings.host_os_checked_date),
        today=now.date(),
    )


__all__ = ["MAX_AGE_DAYS", "NOTICE_CODE", "HostOs", "host_os"]
