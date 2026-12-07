"""Exercise the real model adapter and SDK against an in-memory HTTP transport."""

import asyncio
import json
from unittest.mock import Mock

import httpx
import pytest
from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.messages import HumanMessage, ToolMessage
from openai import APITimeoutError, InternalServerError

from deepresearch_agent.agents.multi_agent.core.state import PlanContext
from deepresearch_agent.agents.multi_agent.planner.clarifier import Clarifier
from deepresearch_agent.config import settings
from deepresearch_agent.harness.coreact_controller import CoreActController, DecisionContext
from deepresearch_agent.harness.errors import AppError, ErrorCode
from deepresearch_agent.llm_gateway.gateway import SlotLimiter, build_failover_llm
from deepresearch_agent.models import get_models


def _response(*output, **fields):
    return {
        "id": "resp_test",
        "object": "response",
        "model": "test-model",
        "status": "completed",
        "output": list(output),
        "usage": {
            "input_tokens": 3,
            "input_tokens_details": {"cached_tokens": 1},
            "output_tokens": 2,
            "output_tokens_details": {"reasoning_tokens": 0},
            "total_tokens": 5,
        },
        **fields,
    }


def _text(*parts):
    return {
        "id": "msg_test", "type": "message", "role": "assistant", "status": "completed",
        "content": [{"type": "output_text", "text": part, "annotations": []} for part in parts],
    }


def _call(arguments):
    return {
        "type": "function_call", "id": "fc_item", "call_id": "call_lookup",
        "name": "lookup", "arguments": arguments, "status": "completed",
    }


def _completion(text):
    return {"choices": [{"message": {"role": "assistant", "content": text}, "finish_reason": "stop"}]}


@pytest.fixture
async def model_config():
    routes = {}
    transport = httpx.MockTransport(lambda request: routes[request.url.host](request))
    async with httpx.AsyncClient(transport=transport) as async_client:
        with httpx.Client(transport=transport) as client:
            def register(handler, **kwargs):
                config = {
                    "api_key": "test-key", "base_url": "https://mock.invalid/v1", "model": "test-model",
                    "max_retries": 0, "max_tokens": 200, "timeout": 0.1,
                    "http_client": client, "http_async_client": async_client, **kwargs,
                }
                routes[httpx.URL(config["base_url"]).host] = handler
                return config

            yield register


def _configured_model(monkeypatch, config, factory=get_models.get_llm_model):
    monkeypatch.setattr(get_models, "OPENAI_LLM_CONFIG", config)
    monkeypatch.setattr(settings, "LLM_FALLBACK_BASE_URL", "")
    return factory()


def test_responses_text_reaches_coreact_and_preserves_usage(monkeypatch, model_config):
    def handler(request):
        payload = json.loads(request.content)
        assert request.url.path == "/v1/responses"
        assert payload["input"][0]["role"] == "user"
        assert payload["max_output_tokens"] == 200
        assert "messages" not in payload and "max_tokens" not in payload
        return httpx.Response(200, json=_response(_text('{"ready_to_', 'report": true, "reason": "enough"}')))

    model = _configured_model(monkeypatch, model_config(handler, use_responses_api=True))
    message = model.invoke("Decide")
    assert message.content == '{"ready_to_report": true, "reason": "enough"}'
    assert message.usage_metadata["total_tokens"] == 5
    decision = CoreActController(llm=model).decide(DecisionContext(goal="test", source_mode="web", allow_llm=True))
    assert decision.ready_to_report and decision.source == "llm"


@pytest.mark.parametrize("responses", [False, True])
def test_clarifier_json_format_and_chat_regression(monkeypatch, model_config, responses):
    text = '{"needs_clarification": false, "questions": [], "reasoning": "clear"}'

    def handler(request):
        payload = json.loads(request.content)
        if responses:
            assert request.url.path == "/v1/responses"
            assert payload["text"]["format"] == {"type": "json_object"}
            assert "response_format" not in payload and "enable_thinking" not in payload
            return httpx.Response(200, json=_response(_text(text)))
        assert request.url.path == "/v1/chat/completions"
        assert payload["response_format"] == {"type": "json_object"}
        assert payload["enable_thinking"] is False
        assert "text" not in payload and "input" not in payload
        return httpx.Response(200, json=_completion(text))

    config = model_config(handler, **({"use_responses_api": True} if responses else {}))
    model = _configured_model(monkeypatch, config)
    result = Clarifier(llm=model).analyze(PlanContext(original_query="A precise question"))
    assert not result.needs_clarification
    assert result.raw_response == text


async def test_responses_async_tool_round_trip(monkeypatch, model_config):
    def lookup(query: str) -> str:
        """Look up a value."""
        return "found " + query

    def handler(request):
        assert request.url.path == "/v1/responses"
        payload = json.loads(request.content)
        assert payload["tools"][0]["name"] == "lookup"
        assert payload["tool_choice"] == {"type": "function", "name": "lookup"}
        if len(payload["input"]) == 1:
            return httpx.Response(200, json=_response(_call('{"query": "test"}')))
        call, result = payload["input"][1:]
        assert call["type"] == "function_call" and call["id"] == "fc_item"
        assert call["name"] == "lookup" and json.loads(call["arguments"]) == {"query": "test"}
        assert call["call_id"] == "call_lookup"
        assert result == {"type": "function_call_output", "call_id": "call_lookup", "output": "found test"}
        return httpx.Response(200, json=_response(_text("Tool result received.")))

    model = _configured_model(monkeypatch, model_config(handler, use_responses_api=True))
    bound = model.bind_tools([lookup], tool_choice="lookup")
    user = HumanMessage(content="Look it up")
    reply = await bound.ainvoke([user])
    assert reply.content == ""
    assert reply.tool_calls == [{"name": "lookup", "args": {"query": "test"}, "id": "call_lookup", "type": "tool_call"}]
    call = reply.tool_calls[0]
    final = await bound.ainvoke([user, reply, ToolMessage(content=lookup(**call["args"]), tool_call_id=call["id"])])
    assert final.content == "Tool result received."


@pytest.mark.parametrize("failure", ["malformed", "timeout", "http-error", "response-error"])
def test_responses_failures_keep_sdk_and_gateway_error_semantics(model_config, failure):
    def handler(request):
        assert request.url.path == "/v1/responses"
        if failure == "malformed":
            return httpx.Response(200, json=_response(output=None))
        if failure == "timeout":
            raise httpx.ReadTimeout("mock timeout", request=request)
        if failure == "http-error":
            return httpx.Response(502, json={"error": {"message": "mock upstream error"}})
        error = {"code": "server_error", "message": "mock response error"}
        return httpx.Response(200, json=_response(status="failed", error=error))

    config = model_config(handler, use_responses_api=True)
    error_type = {"malformed": TypeError, "timeout": APITimeoutError, "http-error": InternalServerError, "response-error": ValueError}
    model = get_models.PrefixAwareChatOpenAI(**config)
    with pytest.raises(error_type[failure]):
        model.invoke("Hello")
    with pytest.raises(AppError) as exc:
        build_failover_llm(config, []).invoke("Hello")
    assert exc.value.code == ErrorCode.LLM_ALL_PROVIDERS_FAILED
    assert isinstance(exc.value.__cause__, error_type[failure])


def test_responses_malformed_arguments_are_not_executable(monkeypatch, model_config):
    def handler(request):
        assert request.url.path == "/v1/responses"
        return httpx.Response(200, json=_response(_call("{broken")))

    model = _configured_model(monkeypatch, model_config(handler, use_responses_api=True))
    message = model.invoke("Call the function")
    assert not message.tool_calls
    assert message.invalid_tool_calls[0]["id"] == "call_lookup"


def test_responses_can_fail_over_to_chat_completions(model_config):
    attempted = []

    def primary(request):
        assert request.url.path == "/v1/responses"
        attempted.append("responses")
        return httpx.Response(502, json={"error": {"message": "mock upstream error"}})

    def fallback(request):
        assert request.url.path == "/v1/chat/completions"
        attempted.append("chat")
        assert json.loads(request.content)["response_format"] == {"type": "json_object"}
        return httpx.Response(200, json=_completion('{"ok": true}'))

    model = build_failover_llm(
        model_config(primary, use_responses_api=True),
        [model_config(fallback, base_url="https://fallback.invalid/v1")],
    )
    assert model.bind(response_format={"type": "json_object"}).invoke("Return JSON").content == '{"ok": true}'
    assert attempted == ["responses", "chat"]


async def test_responses_stream_yields_text_chunks(monkeypatch, model_config):
    def handler(request):
        assert request.url.path == "/v1/responses"
        assert json.loads(request.content)["stream"] is True
        events = [
            {"type": "response.output_text.delta", "content_index": 0, "delta": "Hello "},
            {"type": "response.output_text.delta", "content_index": 0, "delta": "world"},
            {"type": "response.completed", "response": _response(_text("Hello world"))},
        ]
        body = "".join(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n" for event in events)
        return httpx.Response(200, content=body, headers={"Content-Type": "text/event-stream"})

    model = _configured_model(monkeypatch, model_config(handler, use_responses_api=True), get_models.get_stream_llm_model)
    chunks = list(model.stream("Hello"))
    assert "".join(chunk.content for chunk in chunks) == "Hello world"
    chunks = [chunk async for chunk in model.astream("Hello")]
    assert "".join(chunk.content for chunk in chunks) == "Hello world"
    assert chunks[-1].usage_metadata["total_tokens"] == 5


def _gateway(model_config, primary, fallback=None, *, streaming=False, **kwargs):
    attempted = []

    def respond(label, response):
        def handler(request):
            attempted.append(label)
            return response(request)
        return handler

    model = build_failover_llm(
        model_config(respond("primary", primary), use_responses_api=True, streaming=streaming),
        [model_config(respond("backup", fallback or (lambda _: httpx.Response(200, json=_completion("backup")))),
                      base_url="https://fallback.invalid/v1")],
        **kwargs,
    )
    return model, attempted


def _sse(*events):
    body = "".join(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n" for event in events)
    return httpx.Response(200, content=body, headers={"Content-Type": "text/event-stream"})


@pytest.mark.parametrize("mode", ["invoke", "ainvoke", "stream", "astream"])
async def test_rel07_refusal_propagates_without_fallback(model_config, mode):
    def primary(_):
        item = {**_text(), "content": [{"type": "refusal", "refusal": "declined"}]}
        if "stream" in mode:
            return _sse({"type": "response.completed", "response": _response(item)})
        return httpx.Response(200, json=_response(item))

    model, attempted = _gateway(model_config, primary)
    with pytest.raises(Exception, match="declined") as exc:
        if mode == "stream":
            list(model.stream("prompt"))
        elif mode == "astream":
            _ = [chunk async for chunk in model.astream("prompt")]
        elif mode == "ainvoke":
            await model.ainvoke("prompt")
        else:
            model.invoke("prompt")
    assert type(exc.value).__name__ == "OpenAIRefusalError"
    assert attempted == ["primary"]


@pytest.mark.parametrize("reason", ["max_output_tokens", "content_filter", None, "", "Timeout", "other"])
async def test_rel07_nontransient_incomplete_is_never_success(model_config, reason):
    def primary(_):
        fields = {} if reason is None else {"incomplete_details": {"reason": reason}}
        return httpx.Response(200, json=_response(_text("partial"), status="incomplete", **fields))

    model, attempted = _gateway(model_config, primary)
    with pytest.raises(Exception) as exc:
        await model.ainvoke("prompt")
    assert type(exc.value).__name__ == "IncompleteResponseError"
    assert attempted == ["primary"]


@pytest.mark.parametrize("reason", ["server_error", "service_unavailable", "timeout", "overloaded", "upstream_error", "temporarily_unavailable"])
def test_rel07_transient_incomplete_falls_back_once(model_config, reason):
    model, attempted = _gateway(model_config, lambda _: httpx.Response(200, json=_response(
        status="incomplete", incomplete_details={"reason": reason},
    )))
    assert model.invoke("prompt").content == "backup"
    assert attempted == ["primary", "backup"]


@pytest.mark.parametrize("mode", ["stream", "astream"])
@pytest.mark.parametrize("prefix", [False, True])
async def test_rel07_stream_eof_never_succeeds(model_config, mode, prefix):
    def primary(_):
        events = [{"type": "response.created", "response": _response(status="in_progress")}]
        if prefix:
            events.append({"type": "response.output_text.delta", "content_index": 0, "delta": "partial"})
        return _sse(*events)

    model, attempted = _gateway(model_config, primary, lambda _: httpx.Response(502))
    chunks = []
    with pytest.raises(Exception) as exc:
        if mode == "stream":
            for chunk in model.stream("prompt"):
                chunks.append(chunk.content)
        else:
            async for chunk in model.astream("prompt"):
                chunks.append(chunk.content)
    assert "".join(chunks) == ("partial" if prefix else "")
    assert attempted == (["primary"] if prefix else ["primary", "backup"])
    if not prefix:
        assert isinstance(exc.value, AppError)
        assert exc.value.code == ErrorCode.LLM_ALL_PROVIDERS_FAILED


@pytest.mark.parametrize("mode", ["invoke", "ainvoke"])
async def test_rel07_streaming_invoke_does_not_replay_emitted_callbacks(model_config, mode):
    tokens = []

    class Capture(BaseCallbackHandler):
        def on_llm_new_token(self, token, **kwargs):
            tokens.append(token)

    model, attempted = _gateway(model_config, lambda _: _sse(
        {"type": "response.output_text.delta", "content_index": 0, "delta": "partial"},
    ), streaming=True)
    config = {"callbacks": [Capture()]}
    with pytest.raises(ValueError, match="without response.completed"):
        if mode == "ainvoke":
            await model.ainvoke("prompt", config=config)
        else:
            model.invoke("prompt", config=config)
    assert tokens == ["partial"]
    assert attempted == ["primary"]


@pytest.mark.parametrize("mode", ["invoke", "ainvoke", "stream", "astream"])
@pytest.mark.parametrize("usage, known", [(None, {}), ({"input_tokens": 0, "total_tokens": 9}, {"input_tokens": 0, "total_tokens": 9})])
async def test_rel07_unknown_usage_readback(model_config, mode, usage, known):
    def primary(_):
        response = _response(_text("ok"), usage=usage)
        if "stream" in mode:
            return _sse({"type": "response.completed", "response": response})
        return httpx.Response(200, json=response)

    recorder = Mock()
    model, attempted = _gateway(model_config, primary, recorder=recorder)
    if mode == "stream":
        message = list(model.stream("prompt"))[-1]
    elif mode == "astream":
        message = [chunk async for chunk in model.astream("prompt")][-1]
    elif mode == "ainvoke":
        message = await model.ainvoke("prompt")
    else:
        message = model.invoke("prompt")
    assert attempted == ["primary"]
    assert message.response_metadata["usage_unknown"] is True
    assert message.response_metadata["token_usage"] == known
    recorder.record.assert_called_once()
    assert recorder.record.call_args.kwargs["usage"] == {**known, "usage_unknown": True}


@pytest.mark.parametrize("stream", [False, True])
async def test_rel07_cancellation_while_queued_leaves_no_slot_or_dispatch(model_config, stream):
    limiter = SlotLimiter(max_concurrency=1, queue_timeout_seconds=0.15)
    model, attempted = _gateway(model_config, lambda _: httpx.Response(502), limiter=limiter)

    async def invoke():
        if stream:
            return [chunk async for chunk in model.astream("queued")]
        return await model.ainvoke("queued")

    with limiter.slot():
        queued = asyncio.create_task(invoke())
        await asyncio.sleep(0.02)
        assert not queued.done()
        queued.cancel()
        with pytest.raises(asyncio.CancelledError):
            await queued
    await asyncio.sleep(0.04)  # Allow a stale thread handoff to acquire the released slot.
    with limiter.slot():
        pass
    assert limiter._counts == {}
    assert not attempted
