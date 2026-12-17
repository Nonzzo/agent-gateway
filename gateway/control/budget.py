"""Daily spend per tenant, in UTC days.

Cost is known only after a call, so requests already in flight can take a tenant slightly past its
limit. The next request is refused.
"""
from __future__ import annotations

import logging
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Callable

from ..config import TenantConfig
from .store import Store

log = logging.getLogger("gateway")

OK, DEGRADED, EXHAUSTED = "ok", "degraded", "exhausted"


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def seconds_to_utc_midnight(now: datetime) -> float:
    midnight = datetime.combine(now.date() + timedelta(days=1), datetime.min.time(), tzinfo=timezone.utc)
    return (midnight - now).total_seconds()


class BudgetLedger:
    def __init__(self, tenants: dict[str, TenantConfig], store: Store, *, now: Callable[[], datetime] = utc_now):
        self._tenants = tenants
        self._store = store
        self.now = now

    def _day(self) -> str:
        return self.now().date().isoformat()

    def charge(self, tenant: str, usd: float) -> None:
        if usd > 0:
            try:
                self._store.add_spend(tenant, self._day(), usd)
            except sqlite3.Error:  # the answer is already paid for, so don't lose it over bookkeeping
                log.exception("could not record $%f of spend for tenant %s", usd, tenant)

    def spent(self, tenant: str) -> float:
        return self._store.spend(tenant, self._day())

    def limit(self, tenant: str) -> float | None:
        cfg = self._tenants.get(tenant)
        return cfg.daily_budget_usd if cfg else None

    def status(self, tenant: str) -> str:
        limit = self.limit(tenant)
        if limit is None:
            return OK
        spent = self.spent(tenant)
        if spent >= limit:
            return EXHAUSTED
        degrade_at = self._tenants[tenant].degrade_at
        return DEGRADED if degrade_at is not None and spent >= degrade_at * limit else OK
