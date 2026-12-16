"""OpenAI-compatible chat endpoint with routing, cost accounting and telemetry.

Fixed-tier routes (baselines) plus the heuristic router with escalation on failed verification.
Retries and breakers apply to every route; failover only to `routed`, because a control group that
silently switches models is no longer a control. No cache or streaming yet.
The response carries an extra "gw" block (tier, cost, latency, trace id) so the eval
harness can account for cost without scraping telemetry.
"""
import base64
import hmac
import json
import logging
import math
import os
import time
import uuid

from fastapi import Depends, FastAPI, Header, HTTPException
from opentelemetry.trace import SpanKind
from pydantic import BaseModel, Field

from ..config import GatewayConfig, load_config
from ..control import BudgetLedger, Store, Switches, SwitchUpdate, seconds_to_utc_midnight
from ..providers import ChatRequest, Provider, ProviderError
from ..providers.factory import build_providers
from ..reliability import TierCall, TierCaller
from ..router import HeuristicPolicy, RouteContext, RouteDecision, policy_for_mode, reachable_routes, verify
from ..telemetry import Telemetry
from ..telemetry import names as n

log = logging.getLogger("gateway")


class Message(BaseModel):
    role: str
    content: str


class ChatCompletionRequest(BaseModel):
    model: str | None = None  # ignored: the gateway picks the tier's model
    messages: list[Message] = Field(min_length=1)
    max_tokens: int | None = None
    temperature: float | None = None
    stream: bool = False
    # OpenAI-style. The gateway checks answers against it when routing; it is not sent to providers.
    response_format: dict | None = None


def _http_status(err: ProviderError) -> int:
    return {"rate_limit": 429, "timeout": 504, "unsupported_parameter": 400,
            "circuit_open": 503, "provider_disabled": 503}.get(err.error_type, 502)


def create_app(cfg: GatewayConfig | None = None, telemetry: Telemetry | None = None,
               providers: dict[str, Provider] | None = None) -> FastAPI:
    cfg = cfg or load_config()
    tel = telemetry or Telemetry()
    providers = providers or build_providers(cfg)
    store = Store(cfg.state_path)
    ledger = BudgetLedger(cfg.tenants, store)
    switches = Switches(cfg, store)
    caller = TierCaller(cfg, providers, tel, ledger, switches)
    tel.watch_control(ledger, switches, cfg.tenants, reachable_routes(list(cfg.tiers)))
    app = FastAPI(title="agent-gateway")

    @app.get("/healthz")
    async def healthz():
        return {"status": "ok"}

    def require_admin(authorization: str | None = Header(default=None)) -> None:
        token = os.environ.get("GW_ADMIN_TOKEN")
        if not token:
            raise HTTPException(403, "admin API is off: set GW_ADMIN_TOKEN to turn it on")
        if not hmac.compare_digest((authorization or "").encode(), f"Bearer {token}".encode()):
            raise HTTPException(401, "bad or missing admin token", headers={"WWW-Authenticate": "Bearer"})

    @app.get("/admin/status", dependencies=[Depends(require_admin)])
    async def admin_status():
        return {"switches": switches.state, "breakers": {p: b.state for p, b in caller.breakers.items()},
                "budgets": {t: {"spent_usd": ledger.spent(t), "limit_usd": ledger.limit(t),
                                "status": ledger.status(t)} for t in cfg.tenants}}

    @app.patch("/admin/switches", dependencies=[Depends(require_admin)])
    async def admin_switches(change: SwitchUpdate):
        try:
            state = switches.update(change)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        log.warning("kill switches changed: %s", state.model_dump())
        return state

    def refusal(tenant: str) -> HTTPException | None:
        """Why this tenant may not call right now, if so."""
        state = switches.state
        if state.stop_all:
            return HTTPException(503, {"error_type": "stopped", "message": "the gateway is stopped by an operator"})
        if tenant in state.blocked_tenants:
            return HTTPException(403, {"error_type": "tenant_blocked", "message": f"tenant {tenant!r} is blocked"})
        if ledger.status(tenant) == "exhausted":
            wait = math.ceil(seconds_to_utc_midnight(ledger.now()))
            return HTTPException(429, {"error_type": "budget_exceeded",
                                       "message": f"tenant {tenant!r} has used its daily budget of "
                                                  f"${ledger.limit(tenant):g}; it resets at 00:00 UTC"},
                                 headers={"Retry-After": str(wait)})
        return None

    def override(mode: str, tenant: str) -> RouteDecision | None:
        """Operator or budget decisions that replace the router's. Fixed routes are never redirected."""
        if mode != HeuristicPolicy.mode:
            return None
        if forced := switches.state.force_tier:
            return RouteDecision(forced, "switch:force_tier")
        if ledger.status(tenant) == "degraded":
            return RouteDecision(cfg.router.cheap_tier, "budget:degraded")
        return None

    @app.post("/v1/chat/completions")
    async def chat_completions(
        body: ChatCompletionRequest,
        x_gw_route: str | None = Header(default=None),
        x_gw_run_id: str | None = Header(default=None),
        x_gw_task_id: str | None = Header(default=None),
        x_gw_tenant: str | None = Header(default=None),
        x_gw_mock_oracle: str | None = Header(default=None),
    ):
        if body.stream:
            raise HTTPException(400, "streaming is not supported yet (TTFT tracking lands in week 3)")
        run_id = x_gw_run_id or uuid.uuid4().hex
        tenant = x_gw_tenant or "default"
        if cfg.tenants and tenant not in cfg.tenants:
            raise HTTPException(403, {"error_type": "unknown_tenant", "message": f"unknown tenant {tenant!r}"})
        mode = x_gw_route or cfg.default_route
        try:
            policy = policy_for_mode(mode, cfg.router)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        metadata: dict = {}
        if x_gw_mock_oracle:
            try:
                metadata["mock_oracle"] = json.loads(base64.b64decode(x_gw_mock_oracle))
            except Exception as exc:
                raise HTTPException(400, "x-gw-mock-oracle must be base64-encoded JSON") from exc

        messages = [m.model_dump() for m in body.messages]
        started = time.perf_counter()
        with tel.tracer.start_as_current_span("gateway.request", kind=SpanKind.SERVER) as root:
            root.set_attribute(n.GEN_AI_CONVERSATION_ID, run_id)
            root.set_attribute(n.GW_TENANT, tenant)
            root.set_attribute(n.GW_ROUTE_MODE, mode)
            if x_gw_task_id:
                root.set_attribute(n.GW_TASK_ID, x_gw_task_id)
            trace_id = format(root.get_span_context().trace_id, "032x")

            if refused := refusal(tenant):
                root.set_attribute(n.ERROR_TYPE, refused.detail["error_type"])
                tel.record_refused(tenant=tenant, route_mode=mode)
                raise refused

            with tel.tracer.start_as_current_span("route.decide") as span:
                decision = override(mode, tenant) or policy.decide(RouteContext(tenant=tenant, run_id=run_id, messages=messages))
                span.set_attribute(n.GW_ROUTE_TIER, decision.tier)
                span.set_attribute(n.GW_ROUTE_REASON, decision.reason)
            root.set_attribute(n.GW_ROUTE_REASON, decision.reason)
            if decision.tier not in cfg.tiers:
                raise HTTPException(400, f"route {mode!r} needs tier {decision.tier!r}, which is not configured")

            async def attempt(tier: str) -> TierCall:
                # model is filled in per tier by the caller
                req = ChatRequest(messages=messages, model="", max_tokens=body.max_tokens,
                                  temperature=body.temperature, metadata=metadata)
                try:
                    return await caller.call(tier, req, tenant, failover=mode == HeuristicPolicy.mode)
                except ProviderError as exc:
                    root.set_attribute(n.GW_ROUTE_TIER, tier)
                    root.set_attribute(n.ERROR_TYPE, exc.error_type)
                    tel.record_request(tier=tier, tenant=tenant, route_mode=mode, error_type=exc.error_type)
                    detail = {"error_type": exc.error_type, "message": str(exc), "tier": tier}
                    if exc.backup_error:
                        detail["backup_error"] = exc.backup_error
                    headers = None
                    if exc.retry_after_s is not None:
                        headers = {"Retry-After": str(math.ceil(exc.retry_after_s))}
                    raise HTTPException(_http_status(exc), detail=detail, headers=headers) from exc

            attempts = [await attempt(decision.tier)]
            escalation_reason = None
            # After a failover the strong tier may have answered already; asking it again is waste.
            if decision.escalate_to and attempts[0].tier != decision.escalate_to:
                with tel.tracer.start_as_current_span("verify") as span:
                    escalation_reason = verify(attempts[0].result, body.response_format)
                    span.set_attribute(n.GW_VERIFY_RESULT, escalation_reason or "ok")
                if escalation_reason:
                    attempts.append(await attempt(decision.escalate_to))

            final = attempts[-1]
            # The client pays for every answered call, so cost and tokens cover all of them.
            cost = sum(a.cost_usd for a in attempts)
            latency_s = time.perf_counter() - started  # includes retries, backoff and failover
            prompt_tokens = sum(a.result.input_tokens for a in attempts)
            completion_tokens = sum(a.result.output_tokens for a in attempts)
            usage_reported = all(a.result.usage_reported for a in attempts)
            root.set_attribute(n.GW_ROUTE_TIER, final.tier)
            root.set_attribute(n.GW_ESCALATED, escalation_reason is not None)
            root.set_attribute(n.GW_COST_USD, cost)
            tel.record_request(tier=final.tier, tenant=tenant, route_mode=mode, usage_reported=usage_reported,
                               escalation_reason=escalation_reason)

        return {
            "id": f"chatcmpl-gw-{uuid.uuid4().hex[:12]}",
            "object": "chat.completion",
            "created": int(time.time()),
            "model": final.result.model,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": final.result.content},
                         "finish_reason": final.result.finish_reason}],
            "usage": {"prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens,
                      "total_tokens": prompt_tokens + completion_tokens},
            "gw": {"tier": final.tier, "route_mode": mode, "route_reason": decision.reason,
                   "attempts": [a.tier for a in attempts], "escalation_reason": escalation_reason,
                   "retries": sum(a.retries for a in attempts),
                   "failover_from": next((a.failover_from for a in attempts if a.failover_from), None),
                   "failover_reason": next((a.failover_reason for a in attempts if a.failover_reason), None),
                   "cost_usd": cost, "latency_ms": latency_s * 1000.0, "trace_id": trace_id,
                   "run_id": run_id, "usage_reported": usage_reported,
                   "cached_input_tokens": sum(a.result.cached_input_tokens for a in attempts),
                   "peak_pricing": any(a.peak_pricing for a in attempts),
                   "truncated": final.result.truncated},
        }

    return app
