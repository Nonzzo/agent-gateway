"""OpenAI-compatible chat endpoint with routing, cost accounting and telemetry.

Week 1 scope: fixed-tier routing (baselines), no retries/breakers/cache/streaming yet.
The response carries an extra "gw" block (tier, cost, latency, trace id) so the eval
harness can account for cost without scraping telemetry.
"""
import base64
import json
import time
import uuid

from fastapi import FastAPI, Header, HTTPException
from opentelemetry.trace import SpanKind, Status, StatusCode
from pydantic import BaseModel, Field

from ..config import GatewayConfig, load_config
from ..cost import compute_cost_usd
from ..providers import ChatRequest, Provider, ProviderError
from ..providers.factory import build_providers
from ..router import RouteContext, policy_for_mode
from ..telemetry import Telemetry
from ..telemetry import names as n


class Message(BaseModel):
    role: str
    content: str


class ChatCompletionRequest(BaseModel):
    model: str | None = None  # ignored: the gateway picks the tier's model
    messages: list[Message] = Field(min_length=1)
    max_tokens: int | None = None
    temperature: float | None = None
    stream: bool = False


def _http_status(err: ProviderError) -> int:
    return {"rate_limit": 429, "timeout": 504, "unsupported_parameter": 400}.get(err.error_type, 502)


def create_app(cfg: GatewayConfig | None = None, telemetry: Telemetry | None = None,
               providers: dict[str, Provider] | None = None) -> FastAPI:
    cfg = cfg or load_config()
    tel = telemetry or Telemetry()
    providers = providers or build_providers(cfg)
    app = FastAPI(title="agent-gateway")

    @app.get("/healthz")
    async def healthz():
        return {"status": "ok"}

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
        mode = x_gw_route or cfg.default_route
        try:
            policy = policy_for_mode(mode)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        metadata: dict = {}
        if x_gw_mock_oracle:
            try:
                metadata["mock_oracle"] = json.loads(base64.b64decode(x_gw_mock_oracle))
            except Exception as exc:
                raise HTTPException(400, "x-gw-mock-oracle must be base64-encoded JSON") from exc

        messages = [m.model_dump() for m in body.messages]
        with tel.tracer.start_as_current_span("gateway.request", kind=SpanKind.SERVER) as root:
            root.set_attribute(n.GEN_AI_CONVERSATION_ID, run_id)
            root.set_attribute(n.GW_TENANT, tenant)
            root.set_attribute(n.GW_ROUTE_MODE, mode)
            if x_gw_task_id:
                root.set_attribute(n.GW_TASK_ID, x_gw_task_id)

            decision = policy.decide(RouteContext(tenant=tenant, run_id=run_id, messages=messages))
            tier_cfg = cfg.tiers[decision.tier]
            provider = providers[decision.tier]
            root.set_attribute(n.GW_ROUTE_TIER, decision.tier)
            root.set_attribute(n.GW_ROUTE_REASON, decision.reason)

            req = ChatRequest(messages=messages, model=tier_cfg.model, max_tokens=body.max_tokens,
                              temperature=body.temperature, metadata=metadata)
            attrs = {n.GEN_AI_OPERATION_NAME: "chat", n.GEN_AI_PROVIDER_NAME: tier_cfg.otel_provider_name,
                     n.GEN_AI_REQUEST_MODEL: tier_cfg.model}
            common = dict(operation="chat", provider=tier_cfg.otel_provider_name,
                          request_model=tier_cfg.model, tier=decision.tier, tenant=tenant, route_mode=mode)
            t0 = time.perf_counter()
            with tel.tracer.start_as_current_span(f"chat {tier_cfg.model}", kind=SpanKind.CLIENT,
                                                  attributes=attrs) as span:
                try:
                    result = await provider.chat(req)
                except ProviderError as exc:
                    span.set_attribute(n.ERROR_TYPE, exc.error_type)
                    span.set_status(Status(StatusCode.ERROR, str(exc)))
                    tel.record_call(duration_s=time.perf_counter() - t0, error_type=exc.error_type, **common)
                    raise HTTPException(
                        _http_status(exc),
                        detail={"error_type": exc.error_type, "message": str(exc), "tier": decision.tier},
                    ) from exc
                duration_s = time.perf_counter() - t0
                cost = compute_cost_usd(tier_cfg, result.input_tokens, result.output_tokens,
                                        result.cached_input_tokens)
                span.set_attribute(n.GEN_AI_RESPONSE_MODEL, result.model)
                span.set_attribute(n.GEN_AI_USAGE_INPUT_TOKENS, result.input_tokens)
                span.set_attribute(n.GEN_AI_USAGE_OUTPUT_TOKENS, result.output_tokens)
                span.set_attribute(n.GW_COST_USD, cost)
                span.set_attribute(n.GW_USAGE_REPORTED, result.usage_reported)
                span.set_attribute(n.GW_CACHED_INPUT_TOKENS, result.cached_input_tokens)
                span.set_attribute(n.GW_TRUNCATED, result.truncated)
            tel.record_call(duration_s=duration_s, input_tokens=result.input_tokens,
                            output_tokens=result.output_tokens, cost_usd=cost,
                            usage_reported=result.usage_reported, **common)
            root.set_attribute(n.GW_COST_USD, cost)
            trace_id = format(root.get_span_context().trace_id, "032x")

        return {
            "id": f"chatcmpl-gw-{uuid.uuid4().hex[:12]}",
            "object": "chat.completion",
            "created": int(time.time()),
            "model": result.model,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": result.content},
                         "finish_reason": result.finish_reason}],
            "usage": {"prompt_tokens": result.input_tokens, "completion_tokens": result.output_tokens,
                      "total_tokens": result.input_tokens + result.output_tokens},
            "gw": {"tier": decision.tier, "route_mode": mode, "route_reason": decision.reason,
                   "cost_usd": cost, "latency_ms": duration_s * 1000.0, "trace_id": trace_id,
                   "run_id": run_id, "usage_reported": result.usage_reported,
                   "cached_input_tokens": result.cached_input_tokens, "truncated": result.truncated},
        }

    return app
