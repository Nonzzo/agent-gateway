"""OpenAI-compatible chat endpoint with routing, cost accounting and telemetry.

Fixed-tier routes (baselines) plus the heuristic router with escalation on failed verification.
Retries and breakers apply to every route; failover only to `routed`, because a control group that
silently switches models is no longer a control. An optional answer cache sits in front of routing
(gateway/cache). `stream: true` returns OpenAI-style server-sent events, without escalation.
The response carries an extra "gw" block (tier, cost, latency, trace id) so the eval
harness can account for cost without scraping telemetry.
"""
import base64
import contextlib
import hmac
import json
import logging
import math
import os
import time
import uuid

from fastapi import BackgroundTasks, Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import StreamingResponse
from opentelemetry.trace import SpanKind, Status, StatusCode
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator
from pydantic import BaseModel, Field

from ..cache import AnswerCache, Embedder, Lookup, ShadowChecker, bypass_reason, partition_key, stricter
from ..config import STRICTNESS_ORDER, GatewayConfig, load_config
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


def _completion(content: str, model: str, finish_reason: str | None, prompt_tokens: int,
                completion_tokens: int, gw: dict) -> dict:
    return {
        "id": f"chatcmpl-gw-{uuid.uuid4().hex[:12]}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model,
        "choices": [{"index": 0, "message": {"role": "assistant", "content": content},
                     "finish_reason": finish_reason}],
        "usage": {"prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens,
                  "total_tokens": prompt_tokens + completion_tokens},
        "gw": gw,
    }


def _sse_response(root, model: str, pieces, tel: Telemetry, started: float, *, ttft_labels: dict,
                  finish, on_error) -> StreamingResponse:
    """OpenAI-style chat.completion.chunk events. The last data event before [DONE] carries usage and the
    gw block, as OpenAI's include_usage chunk does. An error after the first chunk ends the stream with an
    {"error": ...} event, because the HTTP status has already been sent."""
    chunk_id = f"chatcmpl-gw-{uuid.uuid4().hex[:12]}"
    created = int(time.time())

    def event(obj: dict) -> bytes:
        return f"data: {json.dumps(obj)}\n\n".encode()

    def chunk(delta: dict, finish_reason: str | None = None) -> dict:
        return {"id": chunk_id, "object": "chat.completion.chunk", "created": created, "model": model,
                "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}]}

    async def body():
        ttft_ms = None
        try:
            yield event(chunk({"role": "assistant", "content": ""}))
            try:
                async for text in pieces:
                    if ttft_ms is None:
                        ttft_s = time.perf_counter() - started
                        ttft_ms = ttft_s * 1000.0
                        root.set_attribute(n.GW_TTFT_S, ttft_s)
                        tel.record_request_ttft(ttft_s, **ttft_labels)
                    yield event(chunk({"content": text}))
            except ProviderError as exc:
                root.set_status(Status(StatusCode.ERROR, str(exc)))
                yield event({"error": on_error(exc)})
                yield b"data: [DONE]\n\n"
                return
            finish_reason, prompt_tokens, completion_tokens, gw = finish(ttft_ms)
            yield event(chunk({}, finish_reason))
            yield event({"id": chunk_id, "object": "chat.completion.chunk", "created": created, "model": model,
                         "choices": [], "usage": {"prompt_tokens": prompt_tokens,
                                                  "completion_tokens": completion_tokens,
                                                  "total_tokens": prompt_tokens + completion_tokens},
                         "gw": gw})
            yield b"data: [DONE]\n\n"
        finally:
            root.end()

    return StreamingResponse(body(), media_type="text/event-stream",
                             headers={"cache-control": "no-cache", "x-accel-buffering": "no"})


def _build_embedder(cfg: GatewayConfig, timeout_s: float) -> Embedder:
    key_env = cfg.cache.embeddings_api_key_env
    return Embedder(cfg.cache.embeddings_base_url, cfg.cache.embeddings_model,
                    os.environ.get(key_env) if key_env else None, timeout_s)


def create_app(cfg: GatewayConfig | None = None, telemetry: Telemetry | None = None,
               providers: dict[str, Provider] | None = None, embedder: Embedder | None = None) -> FastAPI:
    cfg = cfg or load_config()
    own_telemetry = telemetry is None
    tel = telemetry or Telemetry()
    providers = providers or build_providers(cfg)
    store = Store(cfg.state_path)
    ledger = BudgetLedger(cfg.tenants, store)
    switches = Switches(cfg, store)
    caller = TierCaller(cfg, providers, tel, ledger, switches)
    tel.watch_control(ledger, switches, cfg.tenants, reachable_routes(list(cfg.tiers)))
    cache, shadow = None, None
    if cfg.cache.enabled:
        lookup_embedder = embedder
        if lookup_embedder is None and cfg.cache.strictness == "semantic":
            lookup_embedder = _build_embedder(cfg, cfg.cache.embeddings_timeout_s)
        cache = AnswerCache(cfg.cache, lookup_embedder)
        if cfg.cache.shadow.sample_rate > 0:
            # Answers are longer than questions and no client is waiting, so allow more time.
            shadow = ShadowChecker(cfg.cache.shadow, caller, embedder or _build_embedder(cfg, 15.0),
                                   ledger, switches, tel)
    @contextlib.asynccontextmanager
    async def lifespan(_app):
        yield
        if own_telemetry:
            tel.shutdown()  # sends the spans and metrics still batched, which a stop would otherwise lose

    app = FastAPI(title="agent-gateway", lifespan=lifespan)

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
                                "status": ledger.status(t)} for t in cfg.tenants},
                "cache": {"enabled": cache is not None, "entries": len(cache) if cache else 0}}

    @app.get("/admin/cache/shadow", dependencies=[Depends(require_admin)])
    async def admin_shadow():
        """Shadow-check results since start, and the latest disagreements with both answers."""
        return shadow.summary() if shadow else {"enabled": False}

    @app.delete("/admin/cache", dependencies=[Depends(require_admin)])
    async def admin_clear_cache():
        removed = cache.clear() if cache else 0
        log.warning("answer cache cleared: %d entries", removed)
        return {"removed": removed}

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
        request: Request,
        background: BackgroundTasks,
        x_gw_route: str | None = Header(default=None),
        x_gw_run_id: str | None = Header(default=None),
        x_gw_task_id: str | None = Header(default=None),
        x_gw_tenant: str | None = Header(default=None),
        x_gw_mock_oracle: str | None = Header(default=None),
        x_gw_cache: str | None = Header(default=None),
        x_gw_tool_scope: str | None = Header(default=None),
    ):
        run_id = x_gw_run_id or uuid.uuid4().hex
        tenant = x_gw_tenant or "default"
        if cfg.tenants and tenant not in cfg.tenants:
            raise HTTPException(403, {"error_type": "unknown_tenant", "message": f"unknown tenant {tenant!r}"})
        mode = x_gw_route or cfg.default_route
        try:
            policy = policy_for_mode(mode, cfg.router)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        if x_gw_cache is not None and x_gw_cache not in STRICTNESS_ORDER:
            raise HTTPException(400, f"x-gw-cache must be one of {list(STRICTNESS_ORDER)}")
        metadata: dict = {}
        if x_gw_mock_oracle:
            try:
                metadata["mock_oracle"] = json.loads(base64.b64decode(x_gw_mock_oracle))
            except Exception as exc:
                raise HTTPException(400, "x-gw-mock-oracle must be base64-encoded JSON") from exc

        messages = [m.model_dump() for m in body.messages]
        started = time.perf_counter()
        # A stream outlives this function, so the request span is ended by whoever finishes the response.
        handed_off = False
        root = None
        try:
            # A caller's W3C traceparent makes this request part of its trace (an agent run, say).
            parent = TraceContextTextMapPropagator().extract(request.headers)
            with tel.tracer.start_as_current_span("gateway.request", context=parent, kind=SpanKind.SERVER,
                                                  end_on_exit=False) as root:
                root.set_attribute(n.GEN_AI_CONVERSATION_ID, run_id)
                root.set_attribute(n.GW_TENANT, tenant)
                root.set_attribute(n.GW_ROUTE_MODE, mode)
                root.set_attribute(n.GW_STREAM, body.stream)
                if x_gw_task_id:
                    root.set_attribute(n.GW_TASK_ID, x_gw_task_id)
                trace_id = format(root.get_span_context().trace_id, "032x")

                def gw_block(**fields) -> dict:
                    out = {"tier": None, "route_mode": mode, "route_reason": None, "attempts": [],
                           "escalation_reason": None, "retries": 0, "failover_from": None, "failover_reason": None,
                           "cost_usd": 0.0, "latency_ms": (time.perf_counter() - started) * 1000.0,
                           "trace_id": trace_id, "run_id": run_id, "usage_reported": True,
                           "cached_input_tokens": 0, "peak_pricing": False, "truncated": False,
                           "cache": cache_info, "stream": body.stream}
                    out.update(fields)
                    return out

                def failed(tier: str, exc: ProviderError) -> dict:
                    root.set_attribute(n.GW_ROUTE_TIER, tier)
                    root.set_attribute(n.ERROR_TYPE, exc.error_type)
                    tel.record_request(tier=tier, tenant=tenant, route_mode=mode, error_type=exc.error_type)
                    detail = {"error_type": exc.error_type, "message": str(exc), "tier": tier}
                    if exc.backup_error:
                        detail["backup_error"] = exc.backup_error
                    return detail

                def http_error(tier: str, exc: ProviderError) -> HTTPException:
                    headers = None
                    if exc.retry_after_s is not None:
                        headers = {"Retry-After": str(math.ceil(exc.retry_after_s))}
                    return HTTPException(_http_status(exc), detail=failed(tier, exc), headers=headers)

                if refused := refusal(tenant):
                    root.set_attribute(n.ERROR_TYPE, refused.detail["error_type"])
                    tel.record_refused(tenant=tenant, route_mode=mode)
                    raise refused

                partition, lookup, cache_info = None, Lookup(), {"status": "off"}
                if cache is not None and not switches.state.cache_off:
                    tenant_level = cfg.tenants[tenant].cache if tenant in cfg.tenants else None
                    level = stricter(cfg.cache.strictness, tenant_level, x_gw_cache)
                    with tel.tracer.start_as_current_span("cache.lookup") as span:
                        if level == "off":
                            cache_info = {"status": "off"}
                        elif why := bypass_reason(cfg.cache, messages, body.temperature):
                            cache_info = {"status": "bypass", "reason": why}
                        else:
                            partition = partition_key(tenant=tenant, tool_scope=x_gw_tool_scope or "",
                                                      route_mode=mode, context=messages[:-1],
                                                      response_format=body.response_format,
                                                      max_tokens=body.max_tokens)
                            lookup = await cache.lookup(partition, messages[-1]["content"], level)
                            cache_info = ({"status": "hit", "reason": lookup.match} if lookup.entry
                                          else {"status": "miss", "reason": lookup.miss_reason})
                            cache_info["similarity"] = lookup.similarity
                        span.set_attribute(n.GW_CACHE_RESULT, cache_info["status"])
                        if reason := cache_info.get("reason"):
                            span.set_attribute(n.GW_CACHE_REASON, reason)
                        if lookup.similarity is not None:
                            span.set_attribute(n.GW_CACHE_SIMILARITY, lookup.similarity)
                    root.set_attribute(n.GW_CACHE_RESULT, cache_info["status"])
                    if cache_info["status"] != "off":
                        tel.record_cache(tenant=tenant, result=cache_info["status"], reason=cache_info["reason"],
                                         saved_usd=lookup.entry.answer["cost_usd"] if lookup.entry else 0.0)

                if lookup.entry:
                    answer = lookup.entry.answer
                    cache_info.update(age_s=round(time.monotonic() - lookup.entry.created, 1),
                                      saved_usd=answer["cost_usd"], answered_by=answer["tier"])
                    root.set_attribute(n.GW_ROUTE_TIER, "cache")
                    root.set_attribute(n.GW_COST_USD, 0.0)
                    tel.record_request(tier="cache", tenant=tenant, route_mode=mode)
                    if shadow is not None and shadow.sample():
                        cache_info["shadow_check"] = True
                        background.add_task(shadow.check, tenant=tenant, match=lookup.match,
                                            prompt_similarity=lookup.similarity, entry=lookup.entry,
                                            messages=messages, max_tokens=body.max_tokens,
                                            response_format=body.response_format, trace_id=trace_id,
                                            request_span=root.get_span_context())
                    hit = dict(tier="cache", route_reason=f"cache:{lookup.match}")
                    if body.stream:
                        async def cached_text():
                            yield answer["content"]
                        handed_off = True
                        return _sse_response(
                            root, answer["model"], cached_text(), tel, started,
                            ttft_labels=dict(tier="cache", tenant=tenant, route_mode=mode, cache="hit"),
                            finish=lambda ttft: (answer["finish_reason"], 0, 0, gw_block(**hit, ttft_ms=ttft)),
                            on_error=lambda exc: failed("cache", exc))
                    return _completion(answer["content"], answer["model"], answer["finish_reason"], 0, 0,
                                       gw_block(**hit))

                with tel.tracer.start_as_current_span("route.decide") as span:
                    decision = override(mode, tenant) or policy.decide(
                        RouteContext(tenant=tenant, run_id=run_id, messages=messages))
                    span.set_attribute(n.GW_ROUTE_TIER, decision.tier)
                    span.set_attribute(n.GW_ROUTE_REASON, decision.reason)
                root.set_attribute(n.GW_ROUTE_REASON, decision.reason)
                if decision.tier not in cfg.tiers:
                    raise HTTPException(400, f"route {mode!r} needs tier {decision.tier!r}, which is not configured")

                # model is filled in per tier by the caller
                req = ChatRequest(messages=messages, model="", max_tokens=body.max_tokens,
                                  temperature=body.temperature, metadata=metadata)
                routed = mode == HeuristicPolicy.mode

                def store(result, tier: str, cost: float) -> None:
                    # Store only answers the client could use; a cut-off or malformed one would be served again.
                    if partition is not None and verify(result, body.response_format) is None:
                        cache.put(partition, messages[-1]["content"], lookup.vector,
                                  {"content": result.content, "model": result.model, "tier": tier,
                                   "finish_reason": result.finish_reason, "cost_usd": cost})
                        cache_info["stored"] = True

                if body.stream:
                    # No escalation: the client is reading the first answer as it is written.
                    try:
                        ts = await caller.stream(decision.tier, req, tenant, failover=routed)
                    except ProviderError as exc:
                        raise http_error(decision.tier, exc) from exc

                    def finish_stream(ttft_ms: float | None):
                        result = ts.result
                        root.set_attribute(n.GW_ROUTE_TIER, ts.tier)
                        root.set_attribute(n.GW_COST_USD, ts.cost_usd)
                        tel.record_request(tier=ts.tier, tenant=tenant, route_mode=mode,
                                           usage_reported=result.usage_reported)
                        store(result, ts.tier, ts.cost_usd)
                        return result.finish_reason, result.input_tokens, result.output_tokens, gw_block(
                            tier=ts.tier, route_reason=decision.reason, attempts=[ts.tier], retries=ts.retries,
                            failover_from=ts.failover_from, failover_reason=ts.failover_reason,
                            cost_usd=ts.cost_usd, usage_reported=result.usage_reported,
                            cached_input_tokens=result.cached_input_tokens, peak_pricing=ts.peak_pricing,
                            truncated=result.truncated, ttft_ms=ttft_ms,
                            provider_ttfc_ms=ts.ttfc_s * 1000.0 if ts.ttfc_s is not None else None)

                    handed_off = True
                    return _sse_response(
                        root, cfg.tiers[ts.tier].model, ts, tel, started,
                        ttft_labels=dict(tier=ts.tier, tenant=tenant, route_mode=mode, cache=cache_info["status"]),
                        finish=finish_stream, on_error=lambda exc: failed(ts.tier, exc))

                async def attempt(tier: str) -> TierCall:
                    try:
                        return await caller.call(tier, req, tenant, failover=routed)
                    except ProviderError as exc:
                        raise http_error(tier, exc) from exc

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
                prompt_tokens = sum(a.result.input_tokens for a in attempts)
                completion_tokens = sum(a.result.output_tokens for a in attempts)
                usage_reported = all(a.result.usage_reported for a in attempts)
                root.set_attribute(n.GW_ROUTE_TIER, final.tier)
                root.set_attribute(n.GW_ESCALATED, escalation_reason is not None)
                root.set_attribute(n.GW_COST_USD, cost)
                tel.record_request(tier=final.tier, tenant=tenant, route_mode=mode, usage_reported=usage_reported,
                                   escalation_reason=escalation_reason)
                store(final.result, final.tier, cost)
                # latency includes retries, backoff and failover
                gw = gw_block(tier=final.tier, route_reason=decision.reason, attempts=[a.tier for a in attempts],
                              escalation_reason=escalation_reason, retries=sum(a.retries for a in attempts),
                              failover_from=next((a.failover_from for a in attempts if a.failover_from), None),
                              failover_reason=next((a.failover_reason for a in attempts if a.failover_reason), None),
                              cost_usd=cost, usage_reported=usage_reported,
                              cached_input_tokens=sum(a.result.cached_input_tokens for a in attempts),
                              peak_pricing=any(a.peak_pricing for a in attempts),
                              truncated=final.result.truncated)
                return _completion(final.result.content, final.result.model, final.result.finish_reason,
                                   prompt_tokens, completion_tokens, gw)
        finally:
            if root is not None and not handed_off:
                root.end()

    return app
