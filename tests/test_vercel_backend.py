"""The Vercel AI Gateway preset is the OpenAI-compatible backend with the gateway's url and a key read from the macOS
Keychain. Everything here runs against a fake local server and a fake `security`: no network, no real key."""

import subprocess

import pytest
from test_backends import FULL, POSTING, FakeServer, Out, completion

from shortlist_ai import backends

KEY = "vck_made-up-test-key"


@pytest.fixture
def server():
    fake = FakeServer()
    yield fake
    fake.httpd.shutdown()
    fake.httpd.server_close()


@pytest.fixture
def mac(monkeypatch):
    monkeypatch.setattr(backends.sys, "platform", "darwin")


def make(server, **kw):
    backend = backends.VercelBackend("amazon/ergo-1.0", api_key=KEY, url=server.url, **kw)
    backend.sleep = lambda seconds: None
    return backend


def fake_security(monkeypatch, *, key=KEY, returncode=0):
    """Replace `security find-generic-password`: records the command line, answers with `key`."""
    calls = []

    def run(args, **kw):
        calls.append(args)
        return subprocess.CompletedProcess(args, returncode, stdout=f"{key}\n" if not returncode else "",
                                           stderr="" if not returncode else "could not be found")

    monkeypatch.setattr(backends.subprocess, "run", run)
    return calls


def test_the_gateway_is_the_default_url_and_the_name_is_vercel():
    backend = backends.VercelBackend("amazon/ergo-1.0", api_key=KEY)
    assert backend.url == "https://ai-gateway.vercel.sh/v1" == backends.VERCEL_URL
    assert backend.name == "vercel" and backend.model == "amazon/ergo-1.0"
    assert backend.reads_documents is False


def test_it_posts_to_chat_completions_with_the_bearer_key_and_the_model_id(server):
    assert make(server).structured("sys", POSTING, Out).items == ["a", "b", "c"]
    (path, body), = server.requests
    assert path == "/v1/chat/completions"
    assert server.headers[0]["Authorization"] == f"Bearer {KEY}"
    assert body["model"] == "amazon/ergo-1.0"
    assert body["response_format"]["type"] == "json_schema"
    assert body["response_format"]["json_schema"]["strict"] is True
    assert body["providerOptions"] == {"gateway": {"disallowPromptTraining": True}}
    assert "reasoning" not in body  # only OpenRouter takes that field; the gateway gets none


def test_structured_output_reads_fenced_json_and_the_schema_goes_in_the_prompt(server):
    server.reply = lambda body: (200, completion(f"```json\n{FULL}\n```"))
    assert make(server).structured("sys", POSTING, Out).items == ["a", "b", "c"]
    assert '"items"' in server.requests[0][1]["messages"][0]["content"]


def test_the_schema_is_sent_as_openais_strict_mode_wants_it(server):
    make(server).structured("sys", POSTING, Out)
    schema = server.requests[0][1]["response_format"]["json_schema"]["schema"]
    assert schema["additionalProperties"] is False and schema["required"] == list(schema["properties"])


def test_a_strict_schema_closes_nested_objects_and_keeps_field_names_that_look_like_keywords():
    given = {"type": "object", "properties": {"default": {"type": "string", "default": "x"},
                                             "rows": {"type": "array", "items": {"$ref": "#/$defs/Row"}}},
             "$defs": {"Row": {"type": "object", "properties": {"n": {"type": "integer"}}}}}
    strict = backends.strict_schema(given)
    assert strict["required"] == ["default", "rows"]
    assert strict["properties"]["default"] == {"type": "string"}
    assert strict["$defs"]["Row"]["required"] == ["n"] and strict["$defs"]["Row"]["additionalProperties"] is False
    assert "required" not in given  # the original is left alone


def test_a_response_format_can_be_loosened(server):
    make(server, response_format="json_object").structured("sys", POSTING, Out)
    assert server.requests[0][1]["response_format"] == {"type": "json_object"}


@pytest.mark.parametrize("code", [401, 403])
def test_a_refused_key_is_a_backend_error_with_the_status(server, code):
    server.reply = lambda body: (code, {"error": {"message": "invalid api key"}})
    with pytest.raises(backends.BackendError, match=r"vercel API at http://\S+ refused the key") as caught:
        make(server).structured("sys", POSTING, Out)
    assert caught.value.status == code
    assert KEY not in str(caught.value)


def test_a_429_waits_what_retry_after_says_then_goes_on(server):
    replies = iter([(429, {"error": {"message": "slow down"}}, {"Retry-After": "3"}), (200, completion(FULL))])
    server.reply = lambda body: next(replies)
    waits = []
    backend = make(server)
    backend.sleep = waits.append
    assert backend.structured("sys", POSTING, Out).items == ["a", "b", "c"]
    assert waits == [3.0]
    assert backend.requests == 2


def test_a_429_that_never_lifts_is_a_backend_error_with_the_status(server):
    server.reply = lambda body: (429, {"error": {"message": "rate limit exceeded"}})
    backend = make(server)
    with pytest.raises(backends.BackendError, match="answered 429: rate limit exceeded") as caught:
        backend.structured("sys", POSTING, Out)
    assert caught.value.status == 429
    assert backend.requests == backend.RETRIES + 1


def test_a_429_that_asks_for_a_long_wait_is_not_waited_out(server):
    server.reply = lambda body: (429, {"error": "daily limit"}, {"Retry-After": "3600"})
    backend = make(server)
    with pytest.raises(backends.BackendError) as caught:
        backend.structured("sys", POSTING, Out)
    assert caught.value.status == 429 and backend.requests == 1


@pytest.mark.parametrize("code", [500, 502])
def test_a_5xx_is_a_backend_error_with_the_status(server, code):
    server.reply = lambda body: (code, {"error": {"message": "upstream broke"}})
    with pytest.raises(backends.BackendError, match=rf"answered {code}: upstream broke") as caught:
        make(server).structured("sys", POSTING, Out)
    assert caught.value.status == code


def test_output_that_is_not_the_schema_is_a_failure(server):
    server.reply = lambda body: (200, completion("sorry, I can't do that"))
    with pytest.raises(backends.BackendError, match="didn't validate"):
        make(server).structured("sys", POSTING, Out)


def test_usage_is_counted(server):
    backend = make(server)
    backend.structured("sys", POSTING, Out)
    assert (backend.usage.calls, backend.usage.input_tokens, backend.usage.output_tokens) == (1, 120, 30)


# -- the key comes from the macOS Keychain

def test_the_key_is_read_from_the_keychain_item_and_sent_as_the_bearer(server, mac, monkeypatch):
    calls = fake_security(monkeypatch)
    backend = backends.VercelBackend("amazon/ergo-1.0", url=server.url)
    assert calls == [["security", "find-generic-password", "-s", "vercel-ai-gateway", "-w"]]
    backend.structured("sys", POSTING, Out)
    assert server.headers[0]["Authorization"] == f"Bearer {KEY}"


def test_the_key_is_not_in_the_repr_or_the_attributes_a_log_line_would_print(mac, monkeypatch):
    fake_security(monkeypatch)
    backend = backends.VercelBackend("amazon/ergo-1.0")
    assert KEY not in repr(backend) and KEY not in str(backend.__dict__.get("who", ""))
    assert KEY not in backend.who and KEY not in backend.label


def test_a_missing_key_says_in_plain_words_how_to_store_it(mac, monkeypatch):
    fake_security(monkeypatch, returncode=44)
    with pytest.raises(backends.BackendError) as caught:
        backends.VercelBackend("amazon/ergo-1.0")
    text = str(caught.value)
    assert "no Vercel AI Gateway key" in text and "vercel-ai-gateway" in text
    assert 'security add-generic-password -s vercel-ai-gateway -a "$USER" -w' in text
    assert "\n" not in text


def test_an_empty_keychain_answer_is_a_missing_key(mac, monkeypatch):
    fake_security(monkeypatch, key="  ")
    with pytest.raises(backends.BackendError, match="no Vercel AI Gateway key"):
        backends.VercelBackend("amazon/ergo-1.0")


def test_without_the_security_tool_it_says_the_keychain_is_macos_only(monkeypatch):
    monkeypatch.setattr(backends.sys, "platform", "linux")
    with pytest.raises(backends.BackendError, match="macOS Keychain"):
        backends.VercelBackend("amazon/ergo-1.0")


def test_a_key_given_by_the_caller_never_touches_the_keychain(monkeypatch):
    calls = fake_security(monkeypatch)
    backends.VercelBackend("amazon/ergo-1.0", api_key=KEY)
    assert calls == []


def test_get_backend_builds_the_preset_and_needs_a_model(mac, monkeypatch):
    fake_security(monkeypatch)
    backend = backends.get_backend("vercel", "alibaba/qwen3.7-flash")
    assert isinstance(backend, backends.VercelBackend) and backend.model == "alibaba/qwen3.7-flash"
    with pytest.raises(ValueError, match="model id"):
        backends.get_backend("vercel")


# -- the request guard

def test_max_requests_stops_before_sending_one_more(server):
    backend = make(server)
    backend.max_requests = 2
    backend.structured("sys", POSTING, Out)
    backend.structured("sys", POSTING, Out)
    with pytest.raises(backends.RequestLimit, match="2 requests"):
        backend.structured("sys", POSTING, Out)
    assert len(server.requests) == 2 and backend.requests == 2


def test_a_429s_retries_count_against_max_requests(server):
    server.reply = lambda body: (429, {"error": "slow"}, {"Retry-After": "0"})
    backend = make(server)
    backend.max_requests = 3
    with pytest.raises(backends.RequestLimit):
        backend.structured("sys", POSTING, Out)
    assert len(server.requests) == 3


def test_there_is_no_limit_by_default(server):
    backend = make(server)
    for _ in range(5):
        backend.structured("sys", POSTING, Out)
    assert backend.requests == 5 and backend.max_requests is None
