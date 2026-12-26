"""Optional AI gateway module: routing, atomic budgets, and OpenAPI v4.0.0 endpoints."""

from ai.manifest import AI_PERMISSIONS, build_ai_router, get_ai_manifest
from ai.models import AI_RUN_STATES, AI_TASKS, AIBudgetRecord, AIRunRecord
from ai.providers import (
    DEFAULT_AI_PROVIDER_ALLOWLIST,
    AIProposedAction,
    AIProviderAdapter,
    AIProviderConfigError,
    AIProviderError,
    AIProviderRequest,
    AIProviderResponse,
    AIProviderRouter,
    AIProviderTimeoutError,
    AIProviderUnavailableError,
    GeminiProviderAdapter,
    LocalProviderAdapter,
    MockAIProvider,
    OpenAICompatibleProviderAdapter,
    OpenRouterProviderAdapter,
    ProviderCapabilities,
    quantize_usd,
)
from ai.service import AIBudgetExceededError, AIConfig, AIService

__all__ = [
    "AI_PERMISSIONS",
    "AI_RUN_STATES",
    "AI_TASKS",
    "DEFAULT_AI_PROVIDER_ALLOWLIST",
    "AIBudgetExceededError",
    "AIBudgetRecord",
    "AIConfig",
    "AIProposedAction",
    "AIProviderAdapter",
    "AIProviderConfigError",
    "AIProviderError",
    "AIProviderRequest",
    "AIProviderResponse",
    "AIProviderRouter",
    "AIProviderTimeoutError",
    "AIProviderUnavailableError",
    "AIRunRecord",
    "AIService",
    "GeminiProviderAdapter",
    "LocalProviderAdapter",
    "MockAIProvider",
    "OpenAICompatibleProviderAdapter",
    "OpenRouterProviderAdapter",
    "ProviderCapabilities",
    "build_ai_router",
    "get_ai_manifest",
    "quantize_usd",
]
