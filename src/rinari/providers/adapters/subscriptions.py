"""Experimental subscription transports; inference stays inside Rinari."""

from rinari.providers.adapters.base import DiscoveredModel, ProviderHealth
from rinari.providers.adapters.listing import get_page, read_pages
from rinari.providers.adapters.openai_compatible import OpenAICompatibleAdapter
from rinari.providers.adapters.responses import OpenAIResponsesAdapter
from rinari.providers.auth import account_id

#: The subscription catalog only lists models whose `minimal_client_version`
#: the caller meets (0.144 to 0.155 on 2026-09-23), so an older value returns an
#: empty list. Rinari sends its own requests, so this names the catalog it
#: can read, not a client it imitates.
CODEX_CLIENT_VERSION = "1.0.0"
#: `visibility` values of models the catalog does not offer for selection.
HIDDEN = {"hide", "hidden"}


def chatgpt_headers(secret):
    headers = {
        "Authorization": f"Bearer {secret}",
        "User-Agent": "Rinari/0.1.0",
        "OpenAI-Beta": "responses=experimental",
    }
    account = account_id(secret or "")
    if account:
        headers["ChatGPT-Account-Id"] = account
    return headers


def codex_session_id(session_id: str) -> str:
    """A stable UUID for a Rinari conversation, as Codex CLI sends its own."""
    import uuid

    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"rinari:{session_id}"))


class CodexResponsesAdapter(OpenAIResponsesAdapter):
    def _headers(self, secret):
        return chatgpt_headers(secret)

    def request_headers(self, secret, request):
        headers = self._headers(secret)
        if request.session_id:
            # The subscription backend keeps a conversation's prompt cache by
            # this header, as Codex CLI sends it; `prompt_cache_key` alone did
            # not. Measured 2026-10-18 (plan 0.4.0 v2, V2-10): without it 0 %
            # of 8 calls came from cache, with it ~90 % from the second call.
            headers["session_id"] = codex_session_id(request.session_id)
        return headers

    def _responses_payload(self, request, *, stream, tool_aliases=None):
        payload = super()._responses_payload(request, stream=True, tool_aliases=tool_aliases)
        payload["store"] = False
        payload["instructions"] = "\n\n".join(
            m.content or "" for m in request.messages if m.role == "system"
        )
        payload["input"] = [item for item in payload["input"] if item.get("role") != "system"]
        payload["include"] = ["reasoning.encrypted_content"]
        if request.session_id:
            # Routes every call of a conversation to the same prompt cache;
            # without it each call paid for its whole prefix again.
            payload["prompt_cache_key"] = request.session_id
        payload.pop("max_output_tokens", None)
        payload.pop("temperature", None)
        return payload

    def invoke(self, request, secret, endpoint=None, *, tool_aliases=None):
        # The subscription endpoint is stream-only, even for auxiliary calls.
        return self.invoke_stream(
            request, secret, endpoint, lambda delta: None, tool_aliases=tool_aliases
        )


class ChatGPTAdapter(OpenAICompatibleAdapter):
    def _headers(self, secret):
        return chatgpt_headers(secret)

    def _responses_adapter(self):
        return CodexResponsesAdapter(client=self.client())

    def health(self, secret, endpoint=None):
        models = self.list_models(secret, endpoint)
        return ProviderHealth(
            connected=True,
            detail="Subscription model discovery succeeded; inference not tested.",
            models_discovered=len(models),
            models=models,
        )

    def listing(self, secret, endpoint=None):
        from datetime import UTC, datetime

        url = self.base_url(endpoint) + f"/models?client_version={CODEX_CLIENT_VERSION}"

        def read(model, slug):
            if not isinstance(model, dict) or model.get("visibility") in HIDDEN:
                return None
            levels = model.get("supported_reasoning_levels") or []
            levels = [v.get("effort") if isinstance(v, dict) else v for v in levels]
            levels = [v for v in levels if isinstance(v, str)]
            caps = {
                "reasoning_effort": bool(levels),
                "reasoning_levels": levels,
                "source": "provider-discovery",
                "updated_at": datetime.now(UTC).isoformat(),
            }
            if type(model.get("context_window")) is int:
                caps["max_context_tokens"] = model["context_window"]
            if isinstance(model.get("input_modalities"), list):
                caps["vision"] = "image" in model["input_modalities"]
            return DiscoveredModel(provider_model_id=slug, capabilities=caps)

        return read_pages(
            lambda cursor: get_page(self, secret, url),
            read,
            url=url,
            key="models",
            id_field="slug",
        )


class CopilotAdapter(OpenAICompatibleAdapter):
    def listing(self, secret, endpoint=None):
        from datetime import UTC, datetime

        from rinari.providers.metadata import claude_reasoning

        url = self.base_url(endpoint) + "/models"

        def read(entry, model_id):
            if (
                not isinstance(entry, dict)
                or entry.get("model_picker_enabled") is False
                or (entry.get("policy") or {}).get("state") == "disabled"
            ):
                return None
            remote = entry.get("capabilities") or {}
            supports, limits = remote.get("supports") or {}, remote.get("limits") or {}
            endpoints = entry.get("supported_endpoints") or []
            transport = (
                "anthropic"
                if "/v1/messages" in endpoints
                else "responses"
                if "/responses" in endpoints
                else "chat"
                if "/chat/completions" in endpoints
                else "unsupported-copilot-route"
            )
            caps = {
                "transport": transport,
                "route_supported": transport != "unsupported-copilot-route",
                "source": "provider-discovery",
                "updated_at": datetime.now(UTC).isoformat(),
            }
            for key in ("streaming", "tool_calls", "vision"):
                if type(supports.get(key)) is bool:
                    caps[key] = supports[key]
            for source, target in (
                ("max_context_window_tokens", "max_context_tokens"),
                ("max_prompt_tokens", "max_input_tokens"),
                ("max_output_tokens", "max_output_tokens"),
            ):
                if type(limits.get(source)) is int and limits[source] > 0:
                    caps[target] = limits[source]
            levels = supports.get("reasoning_effort")
            if isinstance(levels, list):
                caps.update(
                    reasoning_effort=bool(levels),
                    reasoning_levels=[x for x in levels if isinstance(x, str)],
                )
            elif transport == "anthropic":
                mode, levels = claude_reasoning(model_id)
                caps.update(
                    reasoning_effort=bool(mode), reasoning_mode=mode, reasoning_levels=levels
                )
            return DiscoveredModel(provider_model_id=model_id, capabilities=caps)

        return read_pages(lambda cursor: get_page(self, secret, url), read, url=url)

    def _headers(self, secret):
        return {
            "Authorization": f"Bearer {secret}",
            "User-Agent": "Rinari/0.1.0",
            "X-GitHub-Api-Version": "2026-06-01",
            "Openai-Intent": "conversation-edits",
        }

    def _responses_adapter(self):
        owner = self

        class Responses(OpenAIResponsesAdapter):
            def _headers(self, secret):
                return owner._headers(secret)

            def request_headers(self, secret, request):
                return owner.request_headers(secret, request)

        return Responses(client=self.client())

    def request_headers(self, secret, request):
        headers = self._headers(secret)
        headers["x-initiator"] = (
            "user" if request.messages and request.messages[-1].role == "user" else "agent"
        )
        if any(message.images for message in request.messages):
            headers["Copilot-Vision-Request"] = "true"
        if request.session_id:
            headers["X-Interaction-Id"] = request.session_id
        return headers

    def _anthropic_adapter(self):
        from rinari.providers.adapters.anthropic import API_VERSION, AnthropicAdapter

        owner = self

        class Messages(AnthropicAdapter):
            # Copilot proxies Claude; breakpoints are its own business.
            prompt_caching = False

            def request_headers(self, secret, request):
                return {**owner.request_headers(secret, request), "anthropic-version": API_VERSION}

        return Messages(client=self.client())
