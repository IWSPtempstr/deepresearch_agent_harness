from langchain_openai import OpenAIEmbeddings
from langchain_openai import ChatOpenAI
from langchain.callbacks.streaming_aiter import AsyncIteratorCallbackHandler
from langchain.callbacks.manager import AsyncCallbackManager
from langchain_core.messages import AIMessageChunk
from langchain_core.language_models.chat_models import agenerate_from_stream, generate_from_stream
from langchain_openai.chat_models.base import (
    OpenAIRefusalError,
    _construct_lc_result_from_responses_api,
    _convert_responses_chunk_to_generation_chunk,
    _is_pydantic_class,
)


import os
from contextlib import contextmanager

from deepresearch_agent.config.settings import (
    TIKTOKEN_CACHE_DIR,
    OPENAI_EMBEDDING_CONFIG,
    OPENAI_LLM_CONFIG,
)
from deepresearch_agent.models.bailian_embeddings import (
    BailianOpenAIEmbeddings,
    is_bailian_compatible_url,
)
from deepresearch_agent.models.prefix_cache import extract_usage, is_current_run_cancelled, tracker
from deepresearch_agent.harness.errors import RunCancelled


# 设置 tiktoken 缓存目录，避免每次联网拉取
def setup_cache():
    TIKTOKEN_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    os.environ["TIKTOKEN_CACHE_DIR"] = str(TIKTOKEN_CACHE_DIR)


setup_cache()

def get_embeddings_model():
    config = {k: v for k, v in OPENAI_EMBEDDING_CONFIG.items() if v}
    if is_bailian_compatible_url(config.get("base_url")):
        return BailianOpenAIEmbeddings(**config)
    return OpenAIEmbeddings(**config)


_TRANSIENT_INCOMPLETE_REASONS = frozenset({
    "server_error", "service_unavailable", "timeout", "overloaded", "upstream_error", "temporarily_unavailable",
})
_TOKEN_FIELDS = ("input_tokens", "output_tokens", "total_tokens")


class IncompleteResponseError(ValueError):
    def __init__(self, reason=None):
        self.retryable = isinstance(reason, str) and reason in _TRANSIENT_INCOMPLETE_REASONS
        self.reason = reason
        known_reason = self.retryable or reason in ("max_output_tokens", "content_filter")
        super().__init__(f"Incomplete Responses result: {reason if known_reason else 'unknown reason'}")


class ResponsesStreamEndedError(ValueError):
    """The provider stream ended without a completed response."""


def _responses_usage(response):
    return {
        key: value for key in _TOKEN_FIELDS
        if type(value := getattr(response.usage, key, None)) is int and value >= 0
    }


def _check_responses_result(response):
    usage = _responses_usage(response)
    refusal = next((
        part for item in response.output or () if item.type == "message"
        for part in item.content if part.type == "refusal"
    ), None)
    if refusal is not None:
        error = OpenAIRefusalError(refusal.refusal)
    elif response.error:
        error = ValueError(response.error)
    elif response.status == "incomplete":
        error = IncompleteResponseError(getattr(response.incomplete_details, "reason", None))
    elif response.status != "completed":
        error = ValueError("Responses result did not complete")
    else:
        return usage
    error.responses_usage = {**usage, **({"usage_unknown": True} if len(usage) != len(_TOKEN_FIELDS) else {})}
    raise error


def _with_responses_usage(response, usage):
    # LangChain's usage type requires a complete integer triple.
    if len(usage) != len(_TOKEN_FIELDS):
        return response.model_copy(update={"usage": None})
    return response


def _annotate_responses_message(message, usage, response):
    if len(usage) != len(_TOKEN_FIELDS):
        message.response_metadata.update(token_usage=usage, usage_unknown=True)
    elif message.usage_metadata is not None:
        cached = getattr(getattr(response.usage, "input_tokens_details", None), "cached_tokens", None)
        if type(cached) is int and cached >= 0:
            message.usage_metadata["input_token_details"] = {"cache_read": cached, "cached": cached}


def _responses_result(response, schema, headers):
    usage = _check_responses_result(response)
    result = _construct_lc_result_from_responses_api(_with_responses_usage(response, usage), schema=schema, metadata=headers)
    message = result.generations[0].message
    _annotate_responses_message(message, usage, response)
    message.content = message.text()
    return result


class _ResponsesStream:
    def __init__(self, schema, headers):
        self.schema = schema
        self.headers = headers
        self.pending = None
        self.completed = False
        self.emitted = False

    def convert(self, event):
        if event.type == "response.refusal.done":
            raise OpenAIRefusalError(event.refusal)
        if event.type in {"response.incomplete", "response.failed", "response.completed"}:
            response = event.response
            usage = _check_responses_result(response)
            if event.type != "response.completed":
                raise ValueError("Responses stream did not complete")
            self.completed = True
            converted = _convert_responses_chunk_to_generation_chunk(
                event.model_copy(update={"response": _with_responses_usage(response, usage)}), schema=self.schema,
            )
            _annotate_responses_message(converted.message, usage, response)
        elif event.type == "error":
            raise ValueError("Responses stream returned an error")
        else:
            converted = _convert_responses_chunk_to_generation_chunk(event, schema=self.schema)
        if converted is None:
            return None
        message = converted.message
        message.content = message.text()
        if self.pending is not None:
            converted = self.pending + converted
        if not self.completed and not message.content and not message.tool_call_chunks:
            # Do not expose bookkeeping events before application-visible output.
            self.pending = converted
            return None
        self.pending = None
        self.emitted = True
        converted.message.response_metadata.update(self.headers)
        self.headers = {}
        return converted

    @contextmanager
    def guard(self):
        try:
            yield
            if not self.completed:
                raise ResponsesStreamEndedError("Responses stream ended without response.completed")
        except Exception as exc:
            if self.emitted:
                exc.responses_output_emitted = True
            raise


class PrefixAwareChatOpenAI(ChatOpenAI):
    """在 ChatOpenAI 基础上透传调用，并从响应 usage 中记录前缀缓存命中情况。

    前缀缓存由服务端（OpenAI/DeepSeek/vLLM 等兼容网关）自动完成。本类把
    每次调用的 input/hit/miss token 记入全局与当前
    Run 的累计器，供统计 API 与 Run usage 展示。
    """

    def _get_request_payload(self, *args, **kwargs):
        payload = super()._get_request_payload(*args, **kwargs)
        if self._use_responses_api(payload) and (extra_body := payload.get("extra_body")) and "enable_thinking" in extra_body:
            # Clarifier and other callers use this Chat Completions extension.
            remaining = {key: value for key, value in extra_body.items() if key != "enable_thinking"}
            payload.pop("extra_body")
            if remaining:
                payload["extra_body"] = remaining
        return payload

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        if not self._use_responses_api({**self._default_params, **kwargs}):
            return super()._generate(messages, stop=stop, run_manager=run_manager, **kwargs)
        if self.streaming:
            return generate_from_stream(self._stream_responses(messages, stop=stop, run_manager=run_manager, **kwargs))
        payload = self._get_request_payload(messages, stop=stop, **kwargs)
        schema = kwargs.get("response_format")
        resource = self.root_client.responses
        if schema and _is_pydantic_class(schema):
            return _responses_result(resource.parse(**payload), schema, {})
        if self.include_response_headers:
            raw = resource.with_raw_response.create(**payload)
            return _responses_result(raw.parse(), schema, {"headers": dict(raw.headers)})
        return _responses_result(resource.create(**payload), schema, {})

    async def _agenerate(self, messages, stop=None, run_manager=None, **kwargs):
        if not self._use_responses_api({**self._default_params, **kwargs}):
            return await super()._agenerate(messages, stop=stop, run_manager=run_manager, **kwargs)
        if self.streaming:
            return await agenerate_from_stream(self._astream_responses(messages, stop=stop, run_manager=run_manager, **kwargs))
        payload = self._get_request_payload(messages, stop=stop, **kwargs)
        schema = kwargs.get("response_format")
        resource = self.root_async_client.responses
        if schema and _is_pydantic_class(schema):
            return _responses_result(await resource.parse(**payload), schema, {})
        if self.include_response_headers:
            raw = await resource.with_raw_response.create(**payload)
            return _responses_result(raw.parse(), schema, {"headers": dict(raw.headers)})
        return _responses_result(await resource.create(**payload), schema, {})

    def _stream(self, messages, stop=None, run_manager=None, **kwargs):
        if self._use_responses_api({**self._default_params, **kwargs}):
            yield from self._stream_responses(messages, stop=stop, run_manager=run_manager, **kwargs)
        else:
            yield from super()._stream(messages, stop=stop, run_manager=run_manager, **kwargs)

    async def _astream(self, messages, stop=None, run_manager=None, **kwargs):
        factory = self._astream_responses if self._use_responses_api({**self._default_params, **kwargs}) else super()._astream
        async for chunk in factory(messages, stop=stop, run_manager=run_manager, **kwargs):
            yield chunk

    def _stream_responses(self, messages, stop=None, run_manager=None, **kwargs):
        schema = kwargs.get("response_format")
        payload = self._get_request_payload(messages, stop=stop, **{**kwargs, "stream": True})
        resource = self.root_client.responses
        headers = {}
        if self.include_response_headers:
            raw = resource.with_raw_response.create(**payload)
            response, headers = raw.parse(), {"headers": dict(raw.headers)}
        else:
            response = resource.create(**payload)
        state = _ResponsesStream(schema, headers)
        with state.guard(), response:
            for event in response:
                if chunk := state.convert(event):
                    if run_manager:
                        run_manager.on_llm_new_token(chunk.text, chunk=chunk)
                    yield chunk

    async def _astream_responses(self, messages, stop=None, run_manager=None, **kwargs):
        schema = kwargs.get("response_format")
        payload = self._get_request_payload(messages, stop=stop, **{**kwargs, "stream": True})
        resource = self.root_async_client.responses
        headers = {}
        if self.include_response_headers:
            raw = await resource.with_raw_response.create(**payload)
            response, headers = raw.parse(), {"headers": dict(raw.headers)}
        else:
            response = await resource.create(**payload)
        state = _ResponsesStream(schema, headers)
        with state.guard():
            async with response:
                async for event in response:
                    if chunk := state.convert(event):
                        if run_manager:
                            await run_manager.on_llm_new_token(chunk.text, chunk=chunk)
                        yield chunk

    def _record_usage(self, response) -> None:
        if response.response_metadata.get("usage_unknown"):
            tokens = response.response_metadata["token_usage"]
            if tokens:
                tracker.record(model=self.model_name or "", usage=tokens)
            return
        usage = extract_usage(response)
        if usage is not None:
            tracker.record(model=self.model_name or "", usage=usage)

    def invoke(self, *args, **kwargs):
        if is_current_run_cancelled():
            raise RunCancelled("Run 已请求取消")
        response = super().invoke(*args, **kwargs)
        self._record_usage(response)
        return response

    async def ainvoke(self, *args, **kwargs):
        if is_current_run_cancelled():
            raise RunCancelled("Run 已请求取消")
        response = await super().ainvoke(*args, **kwargs)
        self._record_usage(response)
        return response

    async def astream(self, *args, **kwargs):
        if is_current_run_cancelled():
            raise RunCancelled("Run 已请求取消")
        last_chunk = None
        async for chunk in super().astream(*args, **kwargs):
            if is_current_run_cancelled():
                raise RunCancelled("Run 已请求取消")
            if isinstance(chunk, AIMessageChunk):
                last_chunk = chunk
            yield chunk
        # 流式响应的 usage 挂在最后一个 chunk 上（langchain-openai 会聚合）
        if last_chunk is not None:
            self._record_usage(last_chunk)


def get_llm_model(*, model=None, temperature=None, max_tokens=None):
    from deepresearch_agent.config import settings

    config = {k: v for k, v in OPENAI_LLM_CONFIG.items() if v is not None and v != ""}
    if model:
        config["model"] = model
    if temperature is not None:
        config["temperature"] = temperature
    if max_tokens is not None:
        config["max_tokens"] = max_tokens
    # P1-5：配置了备用 provider 时走网关（failover/限流/计量在传输层）；
    # 未配置则保持原有直连路径，行为零变化
    if settings.LLM_FALLBACK_BASE_URL and settings.LLM_FALLBACK_API_KEY:
        from deepresearch_agent.config.settings import LLM_PROVIDER_COOLDOWN_SECONDS
        from deepresearch_agent.llm_gateway import build_failover_llm, default_limiter, get_recorder
        from deepresearch_agent.llm_gateway.gateway import ProviderHealth

        fallback_config = {
            "base_url": settings.LLM_FALLBACK_BASE_URL,
            "api_key": settings.LLM_FALLBACK_API_KEY,
            "model": settings.LLM_FALLBACK_MODEL or config.get("model"),
        }
        if config.get("temperature") is not None:
            fallback_config["temperature"] = config["temperature"]
        if config.get("max_tokens") is not None:
            fallback_config["max_tokens"] = config["max_tokens"]
        return build_failover_llm(
            config, [fallback_config],
            limiter=default_limiter(),
            health=ProviderHealth(base_cooldown_seconds=LLM_PROVIDER_COOLDOWN_SECONDS),
            recorder=get_recorder(),
        )
    return PrefixAwareChatOpenAI(**config)

def get_stream_llm_model():
    callback_handler = AsyncIteratorCallbackHandler()
    # 将回调handler放进AsyncCallbackManager中
    manager = AsyncCallbackManager(handlers=[callback_handler])

    config = {k: v for k, v in OPENAI_LLM_CONFIG.items() if v is not None and v != ""}
    config.update({"streaming": True, "callbacks": manager})
    return PrefixAwareChatOpenAI(**config)

def count_tokens(text):
    """简单通用的token计数"""
    if not text:
        return 0
    
    model_name = (OPENAI_LLM_CONFIG.get("model") or "").lower()
    
    # 如果是deepseek，使用transformers
    if 'deepseek' in model_name:
        try:
            from transformers import AutoTokenizer
            tokenizer = AutoTokenizer.from_pretrained("deepseek-ai/DeepSeek-V3")
            return len(tokenizer.encode(text))
        except:
            pass
    
    # 如果是gpt，使用tiktoken
    if 'gpt' in model_name:
        try:
            import tiktoken
            encoding = tiktoken.get_encoding("cl100k_base")
            return len(encoding.encode(text))
        except:
            pass
    
    # 备用方案：简单计算
    chinese = len([c for c in text if '\u4e00' <= c <= '\u9fff'])
    english = len(text) - chinese
    return chinese + english // 4

if __name__ == '__main__':
    # 测试llm
    llm = get_llm_model()
    print(llm.invoke("你好"))

    # 由于langchain版本问题，这个目前测试会报错
    # llm_stream = get_stream_llm_model()
    # print(llm_stream.invoke("你好"))

    # 测试embedding
    test_text = "你好，这是一个测试。"
    embeddings = get_embeddings_model()
    print(embeddings.embed_query(test_text))

    # 测试计数
    test_text = "Hello 你好世界"
    tokens = count_tokens(test_text)
    print(f"Token计数: '{test_text}' = {tokens} tokens")
