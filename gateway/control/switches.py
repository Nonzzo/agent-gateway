"""Kill switches: runtime overrides for an incident. Persisted, so a crash can't undo one."""
from __future__ import annotations

from pydantic import BaseModel, ConfigDict

from ..config import GatewayConfig
from .store import Store


class SwitchState(BaseModel):
    stop_all: bool = False  # refuse every request
    force_tier: str | None = None  # send all `routed` requests to this tier
    disabled_providers: list[str] = []  # never call these; `routed` fails over
    blocked_tenants: list[str] = []
    cache_off: bool = False  # serve nothing from the answer cache and store nothing in it


class SwitchUpdate(BaseModel):
    """Only the fields that are sent change. A misspelled switch is an error, never a silent no-op."""
    model_config = ConfigDict(extra="forbid")

    stop_all: bool | None = None
    force_tier: str | None = None
    disabled_providers: list[str] | None = None
    blocked_tenants: list[str] | None = None
    cache_off: bool | None = None


class Switches:
    def __init__(self, cfg: GatewayConfig, store: Store):
        self._cfg = cfg
        self._store = store

    @property
    def state(self) -> SwitchState:
        # Read per request, so a change made through one process applies to every process on the host.
        return SwitchState.model_validate(self._store.get("switches") or {})

    def update(self, change: SwitchUpdate) -> SwitchState:
        """Raises ValueError for names that don't exist."""
        sent = change.model_dump(exclude_unset=True)
        for field in ("stop_all", "disabled_providers", "blocked_tenants", "cache_off"):
            if field in sent and sent[field] is None:
                raise ValueError(f"{field} cannot be null")
        providers = {t.otel_provider_name for t in self._cfg.tiers.values()}
        checks = [("tier", [sent["force_tier"]] if sent.get("force_tier") else [], set(self._cfg.tiers)),
                  ("provider", sent.get("disabled_providers", []), providers)]
        if self._cfg.tenants:
            checks.append(("tenant", sent.get("blocked_tenants", []), set(self._cfg.tenants)))
        for kind, names, known in checks:
            if unknown := set(names) - known:
                raise ValueError(f"unknown {kind} {sorted(unknown)}; expected one of {sorted(known)}")
        state = SwitchState.model_validate({**self.state.model_dump(), **sent})
        self._store.set("switches", state.model_dump())
        return state

    def active(self) -> dict[str, int]:
        """1 for each switch that is on; exported as a metric so a forgotten one can alert."""
        return {name: int(bool(value)) for name, value in self.state.model_dump().items()}
