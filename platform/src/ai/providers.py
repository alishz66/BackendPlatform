"""Optional AI provider adapters, allowlist router, privacy gate, and deterministic mock."""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Literal, Protocol, runtime_checkable

import httpx

logger = logging.getLogger("ai.providers")

ProviderTier = Literal["local", "standard", "enterprise"]

DEFAULT_AI_PROVIDER_ALLOWLIST: tuple[str, ...] = (
    "gemini",
    "openai_compatible",
    "openrouter",
    "local",
    "mock",
)

USD_QUANT = Decimal("0.000001")

_PERSIAN_CHAR_RE = re.compile(r"[\u0600-\u06FF\u0750-\u077F\uFB50-\uFDFF\uFE70-\uFEFF]")


def contains_persian_text(text: str) -> bool:
    """Return True if text contains Persian/Arabic script characters."""
    return bool(_PERSIAN_CHAR_RE.search(text))


def quantize_usd(value: Decimal) -> Decimal:
    """Round a Decimal USD amount cleanly to NUMERIC(18, 6) precision."""
    if isinstance(value, float):
        raise TypeError("USD cost values must use Decimal, never float (SC-12).")
    return Decimal(value).quantize(USD_QUANT, rounding=ROUND_HALF_UP)


class AIProviderError(Exception):
    """Base provider execution error (never carries raw prompts or answers)."""

    def __init__(
        self,
        message: str,
        *,
        provider: str = "",
        tool_side_effect_occurred: bool = False,
    ) -> None:
        super().__init__(message)
        self.provider = provider
        self.tool_side_effect_occurred = tool_side_effect_occurred


class AIProviderUnavailableError(AIProviderError):
    """Raised when a provider is down, unreachable, or returns a transient 5xx."""


class AIProviderTimeoutError(AIProviderError):
    """Raised when a provider times out (uncertain execution — retain budget reservation!)."""


class AIProviderConfigError(AIProviderError):
    """Raised when a provider is misconfigured or missing required credentials."""


@dataclass(frozen=True, slots=True)
class ProviderCapabilities:
    """Static routing capabilities declared by a provider adapter."""

    is_external: bool
    tier: ProviderTier
    supports_tools: bool = True
    supports_persian: bool = True
    max_input_tokens: int = 8192
    max_output_tokens: int = 1024
    input_cost_per_1k_usd: Decimal = Decimal("0.000000")
    output_cost_per_1k_usd: Decimal = Decimal("0.000000")

    def estimate_cost_usd(self, *, input_tokens: int, output_tokens: int) -> Decimal:
        """Compute exact Decimal USD cost estimate rounded to Numeric(18,6)."""
        raw = (
            Decimal(max(0, input_tokens)) * self.input_cost_per_1k_usd
            + Decimal(max(0, output_tokens)) * self.output_cost_per_1k_usd
        ) / Decimal(1000)
        return quantize_usd(raw)


@dataclass(frozen=True, slots=True)
class AIProposedAction:
    """Structured HITL action suggested by a model response."""

    action: str
    target: str
    payload: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class AIProviderRequest:
    """Sanitized provider invocation request."""

    task: str
    message: str
    resource_ids: tuple[str, ...]
    max_input_tokens: int = 8192
    max_output_tokens: int = 1024
    max_steps: int = 4
    tool_limit: int = 6
    timeout_sec: float = 45.0
    requires_tools: bool = False
    requires_persian: bool = False
    is_private_data: bool = True


@dataclass(frozen=True, slots=True)
class AIProviderResponse:
    """Provider generation result using exact Decimal USD cost accounting."""

    provider: str
    model: str
    answer: str
    evidence: tuple[str, ...] = ()
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: Decimal = Decimal("0.000000")
    steps_used: int = 1
    tool_calls_used: int = 0
    tool_side_effect_occurred: bool = False
    proposal: AIProposedAction | None = None


@runtime_checkable
class AIProviderAdapter(Protocol):
    """Protocol implemented by all optional AI provider adapters."""

    @property
    def provider_id(self) -> str: ...

    @property
    def model_name(self) -> str: ...

    @property
    def capabilities(self) -> ProviderCapabilities: ...

    @property
    def configured(self) -> bool: ...

    @property
    def available(self) -> bool: ...

    async def generate(self, request: AIProviderRequest) -> AIProviderResponse: ...


@dataclass(frozen=True, slots=True)
class HTTPProviderSpec:
    """Declarative endpoint configuration for optional external/local HTTP providers."""

    provider_id: str
    model_name: str
    base_url: str
    capabilities: ProviderCapabilities
    api_key: str | None = None
    allow_network: bool = False


class _BaseHTTPProviderAdapter:
    """Shared configurable HTTP adapter base (zero paid network calls when disabled)."""

    def __init__(self, spec: HTTPProviderSpec) -> None:
        self._spec = spec

    @property
    def provider_id(self) -> str:
        return self._spec.provider_id

    @property
    def model_name(self) -> str:
        return self._spec.model_name

    @property
    def capabilities(self) -> ProviderCapabilities:
        return self._spec.capabilities

    @property
    def configured(self) -> bool:
        if not self._spec.base_url.strip():
            return False
        return not (
            self._spec.capabilities.is_external and not (self._spec.api_key or "").strip()
        )

    @property
    def available(self) -> bool:
        return self.configured and self._spec.allow_network

    def _build_url(self) -> str:
        return self._spec.base_url.rstrip("/")

    def _build_headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self._spec.api_key:
            headers["Authorization"] = f"Bearer {self._spec.api_key}"
        return headers

    def _build_payload(self, request: AIProviderRequest) -> dict[str, Any]:
        return {
            "model": self._spec.model_name,
            "task": request.task,
            "message": request.message,
            "resource_ids": list(request.resource_ids),
            "max_tokens": request.max_output_tokens,
        }

    def _parse_response(self, data: dict[str, Any]) -> AIProviderResponse:
        raw_usage = data.get("usage")
        usage: dict[str, Any] = raw_usage if isinstance(raw_usage, dict) else {}
        in_tok = int(usage.get("prompt_tokens", usage.get("input_tokens", 0)) or 0)
        out_tok = int(usage.get("completion_tokens", usage.get("output_tokens", 0)) or 0)
        answer = str(data.get("answer", ""))
        evidence_raw = data.get("evidence", [])
        evidence = (
            tuple(str(item) for item in evidence_raw) if isinstance(evidence_raw, list) else ()
        )
        cost = self._spec.capabilities.estimate_cost_usd(
            input_tokens=in_tok,
            output_tokens=out_tok,
        )
        return AIProviderResponse(
            provider=self.provider_id,
            model=self.model_name,
            answer=answer,
            evidence=evidence,
            input_tokens=in_tok,
            output_tokens=out_tok,
            cost_usd=cost,
        )

    async def generate(self, request: AIProviderRequest) -> AIProviderResponse:
        if not self.configured:
            raise AIProviderConfigError(
                f"Provider '{self.provider_id}' is not configured.",
                provider=self.provider_id,
            )
        if not self._spec.allow_network:
            raise AIProviderUnavailableError(
                f"Network calls are disabled for provider '{self.provider_id}'.",
                provider=self.provider_id,
            )
        try:
            async with httpx.AsyncClient(timeout=request.timeout_sec) as client:
                resp = await client.post(
                    self._build_url(),
                    headers=self._build_headers(),
                    json=self._build_payload(request),
                )
        except httpx.TimeoutException as exc:
            raise AIProviderTimeoutError(
                f"Provider '{self.provider_id}' timed out.",
                provider=self.provider_id,
            ) from exc
        except httpx.HTTPError as exc:
            raise AIProviderUnavailableError(
                f"Provider '{self.provider_id}' request failed.",
                provider=self.provider_id,
            ) from exc

        if resp.status_code >= 500 or resp.status_code == 429:
            raise AIProviderUnavailableError(
                f"Provider '{self.provider_id}' returned HTTP {resp.status_code}.",
                provider=self.provider_id,
            )
        if resp.status_code >= 400:
            raise AIProviderConfigError(
                f"Provider '{self.provider_id}' rejected request with HTTP {resp.status_code}.",
                provider=self.provider_id,
            )
        payload = resp.json()
        if not isinstance(payload, dict):
            raise AIProviderUnavailableError(
                f"Provider '{self.provider_id}' returned non-object response.",
                provider=self.provider_id,
            )
        return self._parse_response(payload)


class GeminiProviderAdapter(_BaseHTTPProviderAdapter):
    """Optional Gemini HTTP adapter specification (zero key required when disabled)."""

    def __init__(
        self,
        *,
        api_key: str | None = None,
        model_name: str = "gemini-2.0-flash",
        base_url: str = "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
        allow_network: bool = False,
        tier: ProviderTier = "standard",
        input_cost_per_1k_usd: Decimal = Decimal("0.000100"),
        output_cost_per_1k_usd: Decimal = Decimal("0.000400"),
    ) -> None:
        super().__init__(
            HTTPProviderSpec(
                provider_id="gemini",
                model_name=model_name,
                base_url=base_url,
                api_key=api_key,
                allow_network=allow_network,
                capabilities=ProviderCapabilities(
                    is_external=True,
                    tier=tier,
                    supports_tools=True,
                    supports_persian=True,
                    max_input_tokens=8192,
                    max_output_tokens=1024,
                    input_cost_per_1k_usd=quantize_usd(input_cost_per_1k_usd),
                    output_cost_per_1k_usd=quantize_usd(output_cost_per_1k_usd),
                ),
            )
        )


class OpenAICompatibleProviderAdapter(_BaseHTTPProviderAdapter):
    """Optional OpenAI-compatible HTTP adapter specification."""

    def __init__(
        self,
        *,
        api_key: str | None = None,
        model_name: str = "gpt-4o-mini",
        base_url: str = "https://api.openai.com/v1/chat/completions",
        allow_network: bool = False,
        tier: ProviderTier = "standard",
        input_cost_per_1k_usd: Decimal = Decimal("0.000150"),
        output_cost_per_1k_usd: Decimal = Decimal("0.000600"),
    ) -> None:
        super().__init__(
            HTTPProviderSpec(
                provider_id="openai_compatible",
                model_name=model_name,
                base_url=base_url,
                api_key=api_key,
                allow_network=allow_network,
                capabilities=ProviderCapabilities(
                    is_external=True,
                    tier=tier,
                    supports_tools=True,
                    supports_persian=True,
                    max_input_tokens=8192,
                    max_output_tokens=1024,
                    input_cost_per_1k_usd=quantize_usd(input_cost_per_1k_usd),
                    output_cost_per_1k_usd=quantize_usd(output_cost_per_1k_usd),
                ),
            )
        )


class OpenRouterProviderAdapter(_BaseHTTPProviderAdapter):
    """Optional OpenRouter HTTP adapter specification."""

    def __init__(
        self,
        *,
        api_key: str | None = None,
        model_name: str = "openrouter/auto",
        base_url: str = "https://openrouter.ai/api/v1/chat/completions",
        allow_network: bool = False,
        tier: ProviderTier = "standard",
        input_cost_per_1k_usd: Decimal = Decimal("0.000500"),
        output_cost_per_1k_usd: Decimal = Decimal("0.001500"),
    ) -> None:
        super().__init__(
            HTTPProviderSpec(
                provider_id="openrouter",
                model_name=model_name,
                base_url=base_url,
                api_key=api_key,
                allow_network=allow_network,
                capabilities=ProviderCapabilities(
                    is_external=True,
                    tier=tier,
                    supports_tools=True,
                    supports_persian=True,
                    max_input_tokens=8192,
                    max_output_tokens=1024,
                    input_cost_per_1k_usd=quantize_usd(input_cost_per_1k_usd),
                    output_cost_per_1k_usd=quantize_usd(output_cost_per_1k_usd),
                ),
            )
        )


class LocalProviderAdapter(_BaseHTTPProviderAdapter):
    """Optional local/private endpoint HTTP adapter (is_external=False)."""

    def __init__(
        self,
        *,
        base_url: str = "",
        model_name: str = "local-instruct",
        api_key: str | None = None,
        allow_network: bool = False,
        supports_tools: bool = True,
        supports_persian: bool = True,
        max_input_tokens: int = 8192,
        max_output_tokens: int = 1024,
    ) -> None:
        super().__init__(
            HTTPProviderSpec(
                provider_id="local",
                model_name=model_name,
                base_url=base_url,
                api_key=api_key,
                allow_network=allow_network,
                capabilities=ProviderCapabilities(
                    is_external=False,
                    tier="local",
                    supports_tools=supports_tools,
                    supports_persian=supports_persian,
                    max_input_tokens=max_input_tokens,
                    max_output_tokens=max_output_tokens,
                    input_cost_per_1k_usd=Decimal("0.000000"),
                    output_cost_per_1k_usd=Decimal("0.000000"),
                ),
            )
        )


class MockAIProvider:
    """Deterministic zero-network provider for dev/test with outage/timeout simulation."""

    def __init__(
        self,
        *,
        provider_id: str = "mock",
        model_name: str = "mock-v1",
        is_external: bool = False,
        tier: ProviderTier = "local",
        supports_tools: bool = True,
        supports_persian: bool = True,
        max_input_tokens: int = 8192,
        max_output_tokens: int = 1024,
        input_cost_per_1k_usd: Decimal = Decimal("0.000000"),
        output_cost_per_1k_usd: Decimal = Decimal("0.000000"),
        simulate_outage: bool = False,
        simulate_timeout: bool = False,
        tool_side_effect_occurred: bool = False,
        answer_template: str = "Mock answer for task '{task}'",
        evidence: Sequence[str] = (),
        input_tokens: int = 40,
        output_tokens: int = 20,
        cost_usd: Decimal | None = None,
        steps_used: int = 1,
        tool_calls_used: int = 0,
        proposal: AIProposedAction | None = None,
        delay_sec: float = 0.0,
        mark_unavailable: bool = False,
    ) -> None:
        self._provider_id = provider_id
        self._model_name = model_name
        self._capabilities = ProviderCapabilities(
            is_external=is_external,
            tier=tier,
            supports_tools=supports_tools,
            supports_persian=supports_persian,
            max_input_tokens=max_input_tokens,
            max_output_tokens=max_output_tokens,
            input_cost_per_1k_usd=quantize_usd(input_cost_per_1k_usd),
            output_cost_per_1k_usd=quantize_usd(output_cost_per_1k_usd),
        )
        self.simulate_outage = simulate_outage
        self.simulate_timeout = simulate_timeout
        self.tool_side_effect_occurred = tool_side_effect_occurred
        self.answer_template = answer_template
        self.evidence = tuple(evidence)
        self.input_tokens = input_tokens
        self.output_tokens = output_tokens
        self.cost_usd = quantize_usd(cost_usd) if cost_usd is not None else None
        self.steps_used = steps_used
        self.tool_calls_used = tool_calls_used
        self.proposal = proposal
        self.delay_sec = delay_sec
        self.mark_unavailable = mark_unavailable
        self.call_count = 0

    @property
    def provider_id(self) -> str:
        return self._provider_id

    @property
    def model_name(self) -> str:
        return self._model_name

    @property
    def capabilities(self) -> ProviderCapabilities:
        return self._capabilities

    @property
    def configured(self) -> bool:
        return True

    @property
    def available(self) -> bool:
        return not self.mark_unavailable

    async def generate(self, request: AIProviderRequest) -> AIProviderResponse:
        self.call_count += 1
        if self.delay_sec > 0:
            await asyncio.sleep(self.delay_sec)
        if self.simulate_timeout:
            raise AIProviderTimeoutError(
                f"Simulated timeout on '{self._provider_id}'.",
                provider=self._provider_id,
                tool_side_effect_occurred=self.tool_side_effect_occurred,
            )
        if self.simulate_outage:
            raise AIProviderUnavailableError(
                f"Simulated outage on '{self._provider_id}'.",
                provider=self._provider_id,
                tool_side_effect_occurred=self.tool_side_effect_occurred,
            )
        computed_cost = (
            self.cost_usd
            if self.cost_usd is not None
            else self._capabilities.estimate_cost_usd(
                input_tokens=self.input_tokens,
                output_tokens=self.output_tokens,
            )
        )
        return AIProviderResponse(
            provider=self._provider_id,
            model=self._model_name,
            answer=self.answer_template.format(task=request.task),
            evidence=self.evidence,
            input_tokens=self.input_tokens,
            output_tokens=self.output_tokens,
            cost_usd=computed_cost,
            steps_used=self.steps_used,
            tool_calls_used=self.tool_calls_used,
            tool_side_effect_occurred=self.tool_side_effect_occurred,
            proposal=self.proposal,
        )


@dataclass(frozen=True, slots=True)
class RoutingResult:
    """Eligible provider candidates split by privacy gate diagnosis."""

    candidates: tuple[AIProviderAdapter, ...]
    blocked_by_privacy: bool = False


class AIProviderRouter:
    """Allowlist, privacy, capability, capacity, and same-tier fallback router."""

    def __init__(
        self,
        providers: Sequence[AIProviderAdapter] = (),
        *,
        allowlist: Sequence[str] = DEFAULT_AI_PROVIDER_ALLOWLIST,
        external_data_allowed: bool = False,
    ) -> None:
        self._providers: tuple[AIProviderAdapter, ...] = tuple(providers)
        self._allowlist: frozenset[str] = frozenset(
            p.strip().lower() for p in allowlist if p.strip()
        )
        self._external_data_allowed = external_data_allowed

    def select_candidates(self, request: AIProviderRequest) -> RoutingResult:
        """Filter configured, allowlisted, available providers matching all constraints."""
        eligible: list[AIProviderAdapter] = []
        blocked_by_privacy = False

        for adapter in self._providers:
            if adapter.provider_id.lower() not in self._allowlist:
                continue
            if not adapter.configured or not adapter.available:
                continue
            cap = adapter.capabilities
            if request.requires_tools and not cap.supports_tools:
                continue
            if request.requires_persian and not cap.supports_persian:
                continue
            if request.max_input_tokens > cap.max_input_tokens:
                continue
            if request.max_output_tokens > cap.max_output_tokens:
                continue
            if request.is_private_data and not self._external_data_allowed and cap.is_external:
                blocked_by_privacy = True
                continue
            eligible.append(adapter)

        return RoutingResult(
            candidates=tuple(eligible),
            blocked_by_privacy=blocked_by_privacy and not eligible,
        )

    def same_tier_chain(
        self,
        candidates: Sequence[AIProviderAdapter],
    ) -> tuple[AIProviderAdapter, ...]:
        """Restrict fallback strictly to the primary provider's exact privacy and tier."""
        if not candidates:
            return ()
        primary = candidates[0]
        p_cap = primary.capabilities
        return tuple(
            adapter
            for adapter in candidates
            if adapter.capabilities.is_external == p_cap.is_external
            and adapter.capabilities.tier == p_cap.tier
        )

    async def generate_with_fallback(
        self,
        request: AIProviderRequest,
        candidates: Sequence[AIProviderAdapter],
    ) -> AIProviderResponse:
        """Execute primary provider with controlled same-tier fallback and timeout isolation."""
        chain = self.same_tier_chain(candidates)
        if not chain:
            raise AIProviderUnavailableError("No eligible AI providers available.")

        last_error: AIProviderUnavailableError | None = None
        for idx, adapter in enumerate(chain):
            try:
                async with asyncio.timeout(request.timeout_sec):
                    return await adapter.generate(request)
            except TimeoutError as exc:
                logger.warning(
                    "ai_provider_timeout",
                    extra={"provider": adapter.provider_id, "model": adapter.model_name},
                )
                raise AIProviderTimeoutError(
                    f"Provider '{adapter.provider_id}' exceeded timeout.",
                    provider=adapter.provider_id,
                ) from exc
            except AIProviderTimeoutError:
                logger.warning(
                    "ai_provider_timeout",
                    extra={"provider": adapter.provider_id, "model": adapter.model_name},
                )
                raise
            except AIProviderUnavailableError as exc:
                last_error = exc
                logger.warning(
                    "ai_provider_unavailable",
                    extra={
                        "provider": adapter.provider_id,
                        "model": adapter.model_name,
                        "attempt_index": idx,
                        "tool_side_effect": exc.tool_side_effect_occurred,
                    },
                )
                # Never retry/fallback after any tool side effect may have executed.
                if exc.tool_side_effect_occurred:
                    raise
                continue

        assert last_error is not None
        raise last_error


__all__ = [
    "DEFAULT_AI_PROVIDER_ALLOWLIST",
    "USD_QUANT",
    "AIProposedAction",
    "AIProviderAdapter",
    "AIProviderConfigError",
    "AIProviderError",
    "AIProviderRequest",
    "AIProviderResponse",
    "AIProviderRouter",
    "AIProviderTimeoutError",
    "AIProviderUnavailableError",
    "GeminiProviderAdapter",
    "HTTPProviderSpec",
    "LocalProviderAdapter",
    "MockAIProvider",
    "OpenAICompatibleProviderAdapter",
    "OpenRouterProviderAdapter",
    "ProviderCapabilities",
    "ProviderTier",
    "RoutingResult",
    "contains_persian_text",
    "quantize_usd",
]
