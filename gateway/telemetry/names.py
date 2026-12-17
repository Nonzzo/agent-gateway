"""Single source of truth for telemetry names.

The OpenTelemetry GenAI semantic conventions are still in Development status and have
moved between repositories, so every gen_ai.* name lives here. Before you publish, re-check
these against https://github.com/open-telemetry/semantic-conventions-genai and record the
version you verified in the README. Gateway-specific attributes use the gw.* namespace.
"""
# --- OTel GenAI conventions (verify; status: Development) ---
GEN_AI_OPERATION_NAME = "gen_ai.operation.name"
GEN_AI_PROVIDER_NAME = "gen_ai.provider.name"
GEN_AI_REQUEST_MODEL = "gen_ai.request.model"
GEN_AI_RESPONSE_MODEL = "gen_ai.response.model"
GEN_AI_USAGE_INPUT_TOKENS = "gen_ai.usage.input_tokens"
GEN_AI_USAGE_OUTPUT_TOKENS = "gen_ai.usage.output_tokens"
GEN_AI_CONVERSATION_ID = "gen_ai.conversation.id"
GEN_AI_TOKEN_MODALITY = "gen_ai.token.modality"  # "text" for everything this gateway sends
GEN_AI_RESPONSE_TIME_TO_FIRST_CHUNK = "gen_ai.response.time_to_first_chunk"  # span, seconds
ERROR_TYPE = "error.type"

# Checked 2026-12-17 in open-telemetry/semantic-conventions-genai (status: Development). These replaced
# gen_ai.client.operation.duration (now only for non-inference operations) and gen_ai.client.token.usage.
METRIC_INFERENCE_DURATION = "gen_ai.client.inference.duration"
METRIC_INPUT_TOKENS = "gen_ai.client.inference.usage.input_tokens"  # all prompt tokens, cached included
METRIC_OUTPUT_TOKENS = "gen_ai.client.inference.usage.output_tokens"  # reasoning included
METRIC_CACHE_READ_TOKENS = "gen_ai.client.inference.usage.cache_read.input_tokens"  # subset of input
# Checked 2026-12-17 in open-telemetry/semantic-conventions-genai: from the start of the call (retries
# included) to the first chunk carrying output, reasoning included. Streaming calls only.
METRIC_TIME_TO_FIRST_CHUNK = "gen_ai.client.inference.time_to_first_chunk"

# --- gateway-specific ---
GW_TENANT = "gw.tenant"
GW_TASK_ID = "gw.task.id"  # span-only: too high-cardinality for metrics
GW_ROUTE_MODE = "gw.route.mode"
GW_ROUTE_TIER = "gw.route.tier"
GW_ROUTE_REASON = "gw.route.reason"
GW_COST_USD = "gw.cost.usd"
GW_USAGE_REPORTED = "gw.usage.reported"
GW_CACHED_INPUT_TOKENS = "gw.usage.cached_input_tokens"
GW_TRUNCATED = "gw.truncated"
GW_OUTCOME = "gw.outcome"
GW_TIER = "gw.tier"
GW_ESCALATED = "gw.escalated"
GW_ATTEMPT = "gw.attempt"  # 1-based; above 1 is a retry
GW_FAILOVER_FROM = "gw.failover.from"
GW_FAILOVER_TO = "gw.failover.to"
GW_SWITCH = "gw.switch"
GW_PEAK = "gw.peak_pricing"
GW_BREAKER_STATE = "gw.breaker.state"
GW_VERIFY_RESULT = "gw.verify.result"  # "ok" or the failure reason
GW_STREAM = "gw.stream"  # span-only: the client asked for a stream
GW_TTFT_S = "gw.time_to_first_token"  # span-only, seconds: request arrival to first answer text sent
GW_CACHE_RESULT = "gw.cache.result"  # hit | miss | bypass | off
GW_CACHE_REASON = "gw.cache.reason"  # exact/semantic for hits, else why not
GW_CACHE_SIMILARITY = "gw.cache.similarity"  # span-only
GW_SHADOW_RESULT = "gw.shadow.result"  # agree | disagree | unusable | error
GW_SHADOW_HOW = "gw.shadow.how"  # span-only: identical | json | similar | different | error type
GW_SHADOW_SIMILARITY = "gw.shadow.similarity"  # span-only: answer vs answer

METRIC_REQUESTS = "gw.requests"
METRIC_COST = "gw.cost.usd"
METRIC_ESCALATIONS = "gw.escalations"
METRIC_RETRIES = "gw.retries"
METRIC_FAILOVERS = "gw.failovers"
METRIC_BREAKER_STATE = "gw.breaker.state"
METRIC_BUDGET_LIMIT = "gw.budget.limit.usd"
METRIC_BUDGET_SPENT = "gw.budget.spent.usd"
METRIC_SWITCH_ACTIVE = "gw.switch.active"
METRIC_BREAKER_TRANSITIONS = "gw.breaker.transitions"
METRIC_CACHE_LOOKUPS = "gw.cache.lookups"
METRIC_CACHE_SAVED = "gw.cache.saved.usd"
METRIC_CACHE_SHADOW = "gw.cache.shadow.checks"
# From the request reaching the gateway to the first answer text sent to the client (streams only).
METRIC_REQUEST_TTFT = "gw.request.time_to_first_token"
