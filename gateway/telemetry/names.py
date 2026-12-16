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
GEN_AI_TOKEN_TYPE = "gen_ai.token.type"
ERROR_TYPE = "error.type"

METRIC_TOKEN_USAGE = "gen_ai.client.token.usage"
METRIC_OPERATION_DURATION = "gen_ai.client.operation.duration"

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

METRIC_REQUESTS = "gw.requests"
METRIC_COST = "gw.cost.usd"
