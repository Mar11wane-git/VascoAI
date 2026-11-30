"""AI provider adapters against simulated provider APIs (no network, no key used).

Each provider's real HTTP layer runs: the requests it builds are checked, and scripted responses
(streamed text, reasoning, tool calls split across chunks, errors) go through its own parser.
The last tests run whole agent loops (tool call -> tool result -> answer) through these adapters."""
import asyncio
import json

import httpx
import httpx2
import pytest

from backend.agent import llm, runner
from backend.agent.llm import ProviderError, ToolCall, TurnResult, build_adapter
from backend.agent.tools import TOOLS, ToolOutput

TOOLSET = [TOOLS["calculator"], TOOLS["get_datetime"]]
HISTORY = [{"role": "user", "content": "Combien font 2+2*3 ?"}]


# ----------------------------- simulated HTTP -----------------------------

class FakeAPI:
    """Answers requests with scripted responses, in order, and records every request."""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.requests = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if not self.responses:
            raise AssertionError(f"unexpected request {request.method} {request.url}")
        r = self.responses.pop(0)
        return r(request) if callable(r) else r

    def body(self, i=-1):
        return json.loads(self.requests[i].content)


@pytest.fixture
def api(monkeypatch):
    """Every httpx.AsyncClient created by the code under test talks to the returned FakeAPI."""
    fake = FakeAPI()
    real = httpx.AsyncClient

    def client(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(fake.handler)
        return real(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", client)
    return fake


def sse(*chunks, done=True):
    body = "".join(f"data: {json.dumps(c)}\n\n" for c in chunks) + ("data: [DONE]\n\n" if done else "")
    return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=body.encode())


def oa(content=None, *, reasoning=None, calls=None, finish=None, usage=None):
    """One OpenAI-style streamed chunk."""
    delta = {}
    if content is not None:
        delta["content"] = content
    if reasoning is not None:
        delta["reasoning_content"] = reasoning
    if calls is not None:
        delta["tool_calls"] = calls
    chunk = {"choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
    if usage:
        chunk["usage"] = usage
    return chunk


def turn(adapter, tools=TOOLSET):
    async def go():
        return [ev async for ev in adapter.stream_turn(tools)]
    return asyncio.run(go())


def openai_adapter(monkeypatch, attachments=(), deep_think=False, model="gpt-5-mini"):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-openai-key-000000000000")
    return build_adapter(provider="openai", model=model, system="SYS", history=HISTORY,
                         attachments=list(attachments), deep_think=deep_think)


# ----------------------------- OpenAI-compatible -----------------------------

def test_openai_streams_text_reasoning_and_usage(api, monkeypatch):
    api.responses.append(sse(
        oa(reasoning="Je réfléchis. "),
        oa("<think>caché</think>Le résultat "),
        oa("est 8."),
        oa(finish="stop", usage={"prompt_tokens": 50, "completion_tokens": 7}),
    ))
    a = openai_adapter(monkeypatch)
    events = turn(a)
    assert "".join(e["text"] for e in events if e["type"] == "text") == "Le résultat est 8."
    assert a.last_result.reasoning == "Je réfléchis. caché"
    assert a.last_result.usage == {"input_tokens": 50, "output_tokens": 7}
    assert a.last_result.stop_reason == "stop" and a.last_result.tool_calls == []

    req = api.requests[0]
    assert str(req.url) == "https://api.openai.com/v1/chat/completions"
    assert req.headers["authorization"] == "Bearer sk-test-openai-key-000000000000"
    body = api.body()
    assert body["model"] == "gpt-5-mini" and body["stream"] is True and body["tool_choice"] == "auto"
    assert [t["function"]["name"] for t in body["tools"]] == ["calculator", "get_datetime"]
    assert body["messages"][0] == {"role": "system", "content": "SYS"}
    assert body["stream_options"] == {"include_usage": True}


def test_openai_tool_calls_split_across_chunks(api, monkeypatch):
    api.responses.append(sse(
        oa(calls=[{"index": 0, "id": "call_a", "function": {"name": "calcu", "arguments": '{"expr'}}]),
        oa(calls=[{"index": 0, "function": {"name": "lator", "arguments": 'ession": "2+2*3"}'}},
                  {"index": 1, "id": "call_b", "function": {"name": "get_datetime", "arguments": ""}}]),
        oa(finish="tool_calls"),
    ))
    a = openai_adapter(monkeypatch)
    turn(a)
    calls = a.last_result.tool_calls
    assert [(c.id, c.name, c.arguments) for c in calls] == [
        ("call_a", "calculator", '{"expression": "2+2*3"}'),
        ("call_b", "get_datetime", "{}"),
    ]
    # The results go back as tool messages tied to each call id.
    a.append_tool_results(a.last_result, [(calls[0], ToolOutput("8")), (calls[1], ToolOutput("lundi"))])
    assert a.messages[-3]["tool_calls"][0]["function"]["name"] == "calculator"
    assert a.messages[-2] == {"role": "tool", "tool_call_id": "call_a", "content": "8"}
    assert a.messages[-1] == {"role": "tool", "tool_call_id": "call_b", "content": "lundi"}


def test_openai_final_turn_without_tools_flattens_the_tool_exchange(api, monkeypatch):
    a = openai_adapter(monkeypatch)
    call = ToolCall(id="call_a", name="calculator", arguments='{"expression": "1+1"}')
    a.append_tool_results(TurnResult(tool_calls=[call]), [(call, ToolOutput("2"))])
    api.responses.append(sse(oa("2."), oa(finish="stop")))
    turn(a, tools=None)
    body = api.body()
    assert "tools" not in body
    assert all(m["role"] in ("system", "user", "assistant") for m in body["messages"])
    assert "Résultat d'outil" in json.dumps(body["messages"], ensure_ascii=False)


def test_openai_sends_photos_as_image_parts(api, monkeypatch):
    photo = {"category": "image", "filename": "p.jpg", "mime_type": "image/jpeg", "base64": "AAAA",
             "data_url": "data:image/jpeg;base64,AAAA"}
    doc = {"category": "pdf", "filename": "cv.pdf", "extracted_text": "Expérience : 5 ans"}
    api.responses.append(sse(oa("ok"), oa(finish="stop")))
    turn(openai_adapter(monkeypatch, attachments=[photo, doc]))
    last = api.body()["messages"][-1]
    kinds = [p["type"] for p in last["content"]]
    assert kinds == ["text", "image_url"]
    assert "Expérience : 5 ans" in last["content"][0]["text"]
    assert last["content"][1]["image_url"]["url"] == "data:image/jpeg;base64,AAAA"


@pytest.mark.parametrize("status,body,headers,kind,retry_after", [
    (429, {"error": {"message": "Rate limit reached"}}, {"retry-after": "7"}, "rate_limit", 7.0),
    (401, {"error": {"message": "Incorrect API key provided"}}, {}, "auth", None),
    (503, {"error": {"message": "The server is overloaded"}}, {}, "overloaded", None),
    (200, {"error": {"message": "upstream failure"}}, {}, None, None),  # 200 + JSON error body
])
def test_openai_errors_are_classified(api, monkeypatch, status, body, headers, kind, retry_after):
    api.responses.append(httpx.Response(status, json=body, headers=headers))
    with pytest.raises(ProviderError) as e:
        turn(openai_adapter(monkeypatch))
    assert e.value.status == (status if status != 200 else 502)
    if kind:
        assert e.value.kind == kind
    assert e.value.retry_after == retry_after
    assert "sk-test" not in str(e.value)


def test_model_without_tool_support_is_detected(api, monkeypatch):
    api.responses.append(httpx.Response(400, json={"error": {"message": "llama3 does not support tools"}}))
    with pytest.raises(ProviderError) as e:
        turn(openai_adapter(monkeypatch))
    assert e.value.tools_unsupported


@pytest.mark.parametrize("provider,env", [("openai", "OPENAI_API_KEY"), ("deepseek", "DEEPSEEK_API_KEY"),
                                          ("openrouter", "OPENROUTER_API_KEY")])
def test_missing_key_is_a_config_error(monkeypatch, provider, env):
    monkeypatch.setenv(env, "")
    with pytest.raises(ProviderError) as e:
        build_adapter(provider=provider, model="m", system="s", history=HISTORY, attachments=[], deep_think=False)
    assert e.value.kind == "config" and "Clé API" in str(e.value)


def test_provider_endpoints_and_options(monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "k")
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    monkeypatch.setenv("OLLAMA_BASE_URL", "http://ollama.local:11434")
    monkeypatch.delenv("VASCO_LLM_URL", raising=False)
    common = dict(system="s", history=HISTORY, attachments=[])
    ds = build_adapter(provider="deepseek", model="deepseek-chat", deep_think=True, **common)
    assert ds.endpoint == "https://api.deepseek.com/chat/completions" and ds.model == "deepseek-reasoner"
    assert ds.replay_reasoning
    orr = build_adapter(provider="openrouter", model="anthropic/claude-x", deep_think=False, **common)
    assert orr.endpoint.startswith("https://openrouter.ai/") and orr.headers["X-Title"] == "Vasco AI Agent"
    ol = build_adapter(provider="ollama", model="qwen3", deep_think=False, **common)
    assert ol.endpoint == "http://ollama.local:11434/v1/chat/completions" and ol.compact_tools
    home = build_adapter(provider="vasco_llm", model="mr1:v1", deep_think=False, **common)
    assert home.endpoint == "http://ollama.local:11434/v1/chat/completions" and home.max_tool_rounds == 3
    monkeypatch.setenv("OPENAI_API_KEY", "k")
    gpt = build_adapter(provider="openai", model="gpt-5", deep_think=True, **common)
    assert gpt.extra_body["reasoning_effort"] == "high"


# ----------------------------- Vasco Cloud (Pollinations) -----------------------------

def test_free_cloud_falls_back_when_the_key_has_no_pollen(api, monkeypatch):
    monkeypatch.setenv("POLLINATIONS_API_KEY", "pk_test_key_123456")
    api.responses += [
        httpx.Response(402, json={"error": {"message": "needs a paid balance"}}),
        sse(oa("Salam !"), oa(finish="stop")),
    ]
    a = build_adapter(provider="vasco_free", model="openai", system="s", history=HISTORY, attachments=[],
                      deep_think=False)
    events = turn(a)
    assert [e["type"] for e in events] == ["notice", "text"]
    assert api.requests[0].url.host == "gen.pollinations.ai" and "authorization" in api.requests[0].headers
    assert str(api.requests[1].url) == "https://text.pollinations.ai/openai"
    assert "authorization" not in api.requests[1].headers
    assert a.fell_back and a.max_tool_rounds == 1


def test_free_cloud_without_key_gets_one_tool_round(api, monkeypatch):
    monkeypatch.setenv("POLLINATIONS_API_KEY", "")
    a = build_adapter(provider="vasco_free", model="openai", system="s", history=HISTORY, attachments=[],
                      deep_think=True)
    assert a.endpoint == "https://text.pollinations.ai/openai" and a.max_tool_rounds == 1
    assert "ONE round of tool calls" in a.messages[0]["content"]
    assert a.extra_body["reasoning_effort"] == "high"


def test_free_cloud_keeps_errors_after_text_was_streamed(api, monkeypatch):
    """Once words reached the user, a failure is reported, not silently restarted elsewhere."""
    monkeypatch.setenv("POLLINATIONS_API_KEY", "pk_test_key_123456")

    async def cut_mid_answer():
        yield f"data: {json.dumps(oa('Début de réponse'))}\n\n".encode()
        raise httpx.ReadError("connection reset")

    api.responses.append(httpx.Response(200, headers={"content-type": "text/event-stream"},
                                        content=cut_mid_answer()))
    a = build_adapter(provider="vasco_free", model="openai", system="s", history=HISTORY, attachments=[],
                      deep_think=False)
    seen = []

    async def go():
        async for ev in a.stream_turn(TOOLSET):
            seen.append(ev)

    with pytest.raises(httpx.ReadError):
        asyncio.run(go())
    assert seen == [{"type": "text", "text": "Début de réponse"}]
    assert len(api.requests) == 1 and not a.fell_back  # no second answer glued after the first


# ----------------------------- Google Gemini -----------------------------

def gem(*parts, finish=None, usage=None):
    chunk = {"candidates": [{"content": {"role": "model", "parts": list(parts)}}]}
    if finish:
        chunk["candidates"][0]["finishReason"] = finish
    if usage:
        chunk["usageMetadata"] = usage
    return chunk


def gemini_adapter(model="gemini-3-flash", deep_think=False):
    return build_adapter(provider="gemini", model=model, system="SYS", history=HISTORY, attachments=[],
                         deep_think=deep_think)


@pytest.fixture
def gemini_key(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "AIzaTestKey000000000000000000000000000")


def test_gemini_streams_thoughts_text_and_function_calls(api, gemini_key):
    api.responses.append(sse(
        gem({"text": "Je calcule.", "thought": True}),
        gem({"text": "Voyons : "}),
        gem({"functionCall": {"name": "calculator", "args": {"expression": "2+2*3"}}, "thoughtSignature": "sig"},
            finish="STOP", usage={"promptTokenCount": 40, "candidatesTokenCount": 9, "thoughtsTokenCount": 20}),
        done=False,
    ))
    a = gemini_adapter()
    events = turn(a)
    assert [e["type"] for e in events] == ["reasoning", "text"]
    assert a.last_result.tool_calls[0].name == "calculator"
    assert a.last_result.tool_calls[0].arguments == {"expression": "2+2*3"}
    assert a.last_result.usage == {"input_tokens": 40, "output_tokens": 29}

    req = api.requests[0]
    assert "models/gemini-3-flash:streamGenerateContent" in str(req.url)
    assert req.headers["x-goog-api-key"].startswith("AIza")
    body = api.body()
    decls = body["tools"][0]["functionDeclarations"]
    assert [d["name"] for d in decls] == ["calculator", "get_datetime"]
    assert body["generationConfig"]["thinkingConfig"]["thinkingLevel"] == "low"

    # The model's parts are replayed unchanged (thought signature included), results as functionResponse.
    call = a.last_result.tool_calls[0]
    a.append_tool_results(a.last_result, [(call, ToolOutput("8"))])
    assert a.contents[-2]["parts"][-1]["thoughtSignature"] == "sig"
    assert a.contents[-1]["parts"][0]["functionResponse"]["response"] == {"result": "8", "ok": True}


def test_gemini_overloaded_model_falls_back_to_a_lighter_one(api, gemini_key):
    api.responses += [
        httpx.Response(503, json={"error": {"message": "The model is overloaded."}}),
        sse(gem({"text": "Réponse"}, finish="STOP"), done=False),
    ]
    a = gemini_adapter()
    turn(a)
    assert "gemini-3-flash:" in str(api.requests[0].url)
    assert "gemini-3.1-flash-lite:" in str(api.requests[1].url)
    assert a.model == "gemini-3.1-flash-lite" and a.last_result.text == "Réponse"


def test_gemini_rejected_request_is_retried_as_plain_text(api, gemini_key):
    api.responses += [
        httpx.Response(400, json={"error": {"message": "Function call is missing a thought_signature"}}),
        sse(gem({"text": "ok"}, finish="STOP"), done=False),
    ]
    a = gemini_adapter()
    a.contents.append({"role": "model", "parts": [{"functionCall": {"name": "calculator", "args": {}}}]})
    a.contents.append({"role": "user", "parts": [{"functionResponse": {"name": "calculator",
                                                                       "response": {"result": "8"}}}]})
    turn(a)
    retried = api.body(1)
    assert "functionCall" not in json.dumps(retried["contents"])
    assert "thinkingLevel" not in retried["generationConfig"]["thinkingConfig"]


def test_gemini_permanent_error_is_not_retried(api, gemini_key):
    api.responses.append(httpx.Response(403, json={"error": {"message": "API key not valid"}}))
    with pytest.raises(ProviderError) as e:
        turn(gemini_adapter())
    assert e.value.status == 403 and len(api.requests) == 1


# ----------------------------- Anthropic Claude -----------------------------

def anthropic_events(*events):
    body = "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events)
    # The Anthropic SDK runs on httpx2 (same API as httpx, separate package).
    return httpx2.Response(200, headers={"content-type": "text/event-stream"}, content=body.encode())


def claude_tool_turn():
    return anthropic_events(
        {"type": "message_start", "message": {
            "id": "msg_1", "type": "message", "role": "assistant", "model": "claude-opus-5-5", "content": [],
            "stop_reason": None, "stop_sequence": None, "usage": {"input_tokens": 120, "output_tokens": 1}}},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "Je calcule."}},
        {"type": "content_block_stop", "index": 0},
        {"type": "content_block_start", "index": 1,
         "content_block": {"type": "tool_use", "id": "toolu_1", "name": "calculator", "input": {}}},
        {"type": "content_block_delta", "index": 1,
         "delta": {"type": "input_json_delta", "partial_json": '{"expression": '}},
        {"type": "content_block_delta", "index": 1, "delta": {"type": "input_json_delta", "partial_json": '"2+2*3"}'}},
        {"type": "content_block_stop", "index": 1},
        {"type": "message_delta", "delta": {"stop_reason": "tool_use", "stop_sequence": None},
         "usage": {"output_tokens": 35}},
        {"type": "message_stop"},
    )


@pytest.fixture
def claude(monkeypatch):
    """An Anthropic SDK client whose HTTP goes to a FakeAPI (the SDK's own parsing runs)."""
    import anthropic
    fake = FakeAPI()
    key = "sk-ant-test-0000000000000000000000"
    monkeypatch.setitem(llm._ANTHROPIC_CLIENTS, key, anthropic.AsyncAnthropic(
        api_key=key, max_retries=0, http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(fake.handler))))
    monkeypatch.setenv("ANTHROPIC_API_KEY", key)
    return fake


def claude_adapter(model="claude-opus-5-5"):
    return build_adapter(provider="anthropic", model=model, system="SYS", history=HISTORY, attachments=[],
                         deep_think=False)


def test_claude_streams_text_and_tool_use(claude):
    claude.responses.append(claude_tool_turn())
    a = claude_adapter()
    events = turn(a)
    assert events == [{"type": "text", "text": "Je calcule."}]
    call = a.last_result.tool_calls[0]
    assert (call.id, call.name, call.arguments) == ("toolu_1", "calculator", {"expression": "2+2*3"})
    assert a.last_result.usage == {"input_tokens": 120, "output_tokens": 35}

    req = claude.requests[0]
    body = json.loads(req.content)
    sent_key = req.headers.get("x-api-key") or req.headers.get("authorization", "").removeprefix("Bearer ")
    assert req.url.path == "/v1/messages" and sent_key.startswith("sk-ant-test")
    assert body["thinking"]["type"] == "adaptive" and body["stream"] is True
    assert [t["name"] for t in body["tools"]] == ["calculator", "get_datetime"]
    assert all(t["eager_input_streaming"] for t in body["tools"])

    # The whole assistant content goes back unmodified, results as tool_result blocks.
    a.append_tool_results(a.last_result, [(call, ToolOutput("8"))])
    assert a.messages[-1]["content"][0] == {"type": "tool_result", "tool_use_id": "toolu_1", "content": "8",
                                            "is_error": False}


@pytest.mark.parametrize("status,kind", [(401, "auth"), (429, "rate_limit"), (529, "overloaded"), (404, None)])
def test_claude_errors_are_classified(claude, status, kind):
    claude.responses.append(httpx2.Response(
        status, headers={"retry-after": "3"},
        json={"type": "error", "error": {"type": "x", "message": "simulated failure"}}))
    with pytest.raises(ProviderError) as e:
        turn(claude_adapter())
    assert e.value.status == status
    if kind:
        assert e.value.kind == kind
    if status == 429:
        assert e.value.retry_after == 3.0


# ----------------------------- whole agent loops -----------------------------

def run_agent(**kw):
    async def go():
        return [ev async for ev in runner.run_agent(
            messages=HISTORY, attachments=[], deep_think=False, web_search=False, image_mode=False,
            custom_system_prompt="", **kw)]
    return asyncio.run(go())


def test_agent_loop_through_openai_calls_the_tool_and_answers(api, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-openai-key-000000000000")
    api.responses += [
        sse(oa(calls=[{"index": 0, "id": "call_1", "function": {"name": "calculator",
                                                               "arguments": '{"expression": "2+2*3"}'}}]),
            oa(finish="tool_calls")),
        sse(oa("2+2*3 = 8."), oa(finish="stop", usage={"prompt_tokens": 10, "completion_tokens": 5})),
    ]
    events = run_agent(provider="openai", model="gpt-5-mini")
    types = [e["type"] for e in events]
    assert types[0] == "start" and types[-1] == "done"
    start = next(e for e in events if e["type"] == "tool_start")
    end = next(e for e in events if e["type"] == "tool_end")
    assert start["name"] == "calculator" and end["ok"] and "8" in end["summary"] + end["preview"]
    assert "".join(e["text"] for e in events if e["type"] == "text") == "2+2*3 = 8."
    # The second request carried the tool result back to the model, tied to its call.
    tool_msgs = [m for m in api.body(1)["messages"] if m["role"] == "tool"]
    assert tool_msgs[0]["tool_call_id"] == "call_1" and "8" in tool_msgs[0]["content"]


def test_agent_loop_through_gemini_with_parallel_calls(api, monkeypatch, gemini_key):
    api.responses += [
        sse(gem({"functionCall": {"name": "calculator", "args": {"expression": "6*7"}}},
                {"functionCall": {"name": "get_datetime", "args": {"timezone": "Africa/Casablanca"}}},
                finish="STOP"), done=False),
        sse(gem({"text": "42, et il est l'heure du thé."}, finish="STOP"), done=False),
    ]
    events = run_agent(provider="gemini", model="gemini-3-flash")
    ends = [e for e in events if e["type"] == "tool_end"]
    assert len(ends) == 2 and all(e["ok"] for e in ends)
    responses = [p["functionResponse"] for p in api.body(1)["contents"][-1]["parts"] if "functionResponse" in p]
    assert [r["name"] for r in responses] == ["calculator", "get_datetime"]  # same order as the calls
    assert "42" in responses[0]["response"]["result"]
    assert events[-1]["type"] == "done"


def test_agent_loop_through_claude(claude):
    claude.responses += [claude_tool_turn(), anthropic_events(
        {"type": "message_start", "message": {
            "id": "msg_2", "type": "message", "role": "assistant", "model": "claude-opus-5-5", "content": [],
            "stop_reason": None, "stop_sequence": None, "usage": {"input_tokens": 200, "output_tokens": 1}}},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "Ça fait 8."}},
        {"type": "content_block_stop", "index": 0},
        {"type": "message_delta", "delta": {"stop_reason": "end_turn", "stop_sequence": None},
         "usage": {"output_tokens": 6}},
        {"type": "message_stop"},
    )]
    events = run_agent(provider="anthropic", model="claude-opus-5-5")
    assert [e["name"] for e in events if e["type"] == "tool_start"] == ["calculator"]
    assert events[-1]["type"] == "done"
    second = json.loads(claude.requests[1].content)["messages"]
    assert second[-1]["content"][0]["type"] == "tool_result" and "8" in second[-1]["content"][0]["content"]


def test_hallucinated_tool_and_bad_arguments_go_back_to_the_model(api, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-openai-key-000000000000")
    api.responses += [
        sse(oa(calls=[{"index": 0, "id": "c1", "function": {"name": "send_email", "arguments": "{}"}},
                      {"index": 1, "id": "c2", "function": {"name": "calculator", "arguments": '{"expression": '}}]),
            oa(finish="tool_calls")),
        sse(oa("Je ne peux pas envoyer d'e-mail."), oa(finish="stop")),
    ]
    events = run_agent(provider="openai", model="gpt-5-mini")
    ends = {e["id"]: e for e in events if e["type"] == "tool_end"}
    assert not ends["c1"]["ok"] and not ends["c2"]["ok"]
    results = {m["tool_call_id"]: m["content"] for m in api.body(1)["messages"] if m["role"] == "tool"}
    assert set(results) == {"c1", "c2"} and all(results.values())  # each failure explained to the model
    assert events[-1]["type"] == "done"


def test_model_without_tools_answers_directly(api, monkeypatch):
    monkeypatch.setenv("OLLAMA_BASE_URL", "http://ollama.local:11434")
    api.responses += [
        httpx.Response(400, json={"error": {"message": "registry.ollama.ai/library/gemma does not support tools"}}),
        sse(oa("Salam, labas ?"), oa(finish="stop")),
    ]
    events = run_agent(provider="ollama", model="gemma")
    assert any(e["type"] == "notice" and "outils" in e["message"] for e in events)
    assert "tools" not in api.body(1)
    assert events[-1]["type"] == "done"
