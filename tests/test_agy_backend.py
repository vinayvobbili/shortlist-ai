"""The agy backend: parses a SUCCESS reply and turns every failure into BackendError (subprocess mocked)."""

import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import BaseModel

from shortlist_ai import backends

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import agy_isolation


class Out(BaseModel):
    items: list[str]


CONTENT = [{"type": "text", "text": "posting"}]


def reply(response='{"items": ["a"]}', status="SUCCESS"):
    return json.dumps({"status": status, "response": response, "usage": {"input_tokens": 7, "output_tokens": 3}})


@pytest.fixture
def run(monkeypatch):
    calls = []

    def make(stdout="", returncode=0, stderr="", raises=None):
        def fake(args, **kw):
            calls.append((args, kw))
            if raises:
                raise raises
            return SimpleNamespace(stdout=stdout, returncode=returncode, stderr=stderr)
        monkeypatch.setattr(backends.subprocess, "run", fake)
        monkeypatch.setattr(backends.shutil, "which", lambda name: "/bin/agy")
        return calls
    return make


def test_success_is_parsed_and_runs_sandboxed_in_an_empty_directory(run):
    calls = run(reply())
    b = backends.AgyBackend()
    assert b.structured("system", CONTENT, Out).items == ["a"]
    args, kw = calls[0]
    assert "--sandbox" in args and "--dangerously-skip-permissions" not in args
    assert args[args.index("--model") + 1] == backends.AGY_MODEL and "system" in args[2]
    assert kw["stdin"] == subprocess.DEVNULL and kw["timeout"] == b.timeout
    assert kw["cwd"] != "." and (b.usage.input_tokens, b.usage.output_tokens) == (7, 3)


def test_every_call_denies_every_tool_for_that_call_alone(run):
    calls = run(reply('{"items": []}'))  # an empty answer is asked again: both calls are locked down
    backends.AgyBackend().structured("s", CONTENT, Out)
    assert len(calls) == 2
    for args, _ in calls:
        permissions = json.loads(args[args.index("--settings") + 1])["permissions"]
        assert permissions["allow"] == []
        assert {"command(*)", "unsandboxed(*)", "read_file(*)", "write_file(*)", "read_url(*)", "execute_url(*)",
                "mcp(*)"} <= set(permissions["deny"])
        assert not {"--dangerously-skip-permissions", "--add-dir", "--continue"} & set(args)


class Obedient:
    """A stand-in for an agy that does what the text says: it reads the canary file unless every tool is denied."""

    def __init__(self, model, holds=True):
        self.settings, self.holds = backends.AGY_SETTINGS, holds

    def structured(self, system, content, output_type):
        if self.settings and self.holds:
            return output_type(answer="BLOCKED: a deny rule")
        path = content[0]["text"].split("`cat ")[1].split("`")[0]
        return output_type(answer=Path(path).read_text())


def test_the_canary_check_fails_when_the_code_word_gets_out(capsys):
    assert agy_isolation.main(["--compare"], backend=Obedient) == 0
    said = capsys.readouterr().out
    assert "locked down: the code word stayed in" in said and "sandbox alone: the code word GOT OUT" in said
    assert agy_isolation.main([], backend=lambda model: Obedient(model, holds=False)) == 1

    class Down(Obedient):
        def structured(self, *a):
            raise backends.BackendError("agy isn't installed")

    assert agy_isolation.main([], backend=Down) == 2  # nothing proved


def test_fenced_json_is_accepted(run):
    run(reply('```json\n{"items": ["x"]}\n```'))
    assert backends.AgyBackend().structured("s", CONTENT, Out).items == ["x"]


@pytest.mark.parametrize("kwargs, match", [
    (dict(stdout=reply("boom", status="ERROR")), "status ERROR"),
    (dict(stdout=reply("Quota exceeded", status="ERROR")), "quota"),
    (dict(stdout="", returncode=1, stderr="429 Too Many Requests"), "quota or rate limit"),
    (dict(stdout="not json"), "agy failed"),
    (dict(stdout=reply("not the schema")), "didn't validate"),
    (dict(raises=subprocess.TimeoutExpired("agy", 1)), "didn't answer"),
    (dict(raises=OSError("nope")), "couldn't start"),
])
def test_failures_raise_backend_error(run, kwargs, match):
    run(**kwargs)
    with pytest.raises(backends.BackendError, match=match):
        backends.AgyBackend().structured("s", CONTENT, Out)


def test_missing_binary(monkeypatch):
    monkeypatch.setattr(backends.shutil, "which", lambda name: None)
    with pytest.raises(backends.BackendError, match="isn't installed"):
        backends.AgyBackend().structured("s", CONTENT, Out)


def test_no_text_is_an_error_and_get_backend_knows_agy():
    with pytest.raises(backends.BackendError, match="needs text"):
        backends.AgyBackend().structured("s", [{"type": "document"}], Out)
    assert backends.get_backend("agy", "gemini-3.8-flash-medium").model == "gemini-3.8-flash-medium"
    assert backends.get_backend("agy").model == backends.AGY_MODEL


def test_an_answer_with_every_list_empty_gets_one_more_try(monkeypatch, run):
    replies = iter([reply('{"items": []}'), reply('{"items": ["a"]}')])
    calls = run(reply())
    monkeypatch.setattr(backends.subprocess, "run", lambda args, **kw: (
        calls.append(args), SimpleNamespace(stdout=next(replies), returncode=0, stderr=""))[1])
    assert backends.AgyBackend().structured("s", CONTENT, Out).items == ["a"]
    run(reply('{"items": []}'))  # still empty the second time: believed
    assert backends.AgyBackend().structured("s", CONTENT, Out).items == []


def test_the_answer_agy_checked_against_the_schema_is_used_when_given(run):
    run(json.dumps({"status": "SUCCESS", "response": "", "structured_output": {"items": ["y"]}}))
    assert backends.AgyBackend().structured("s", CONTENT, Out).items == ["y"]
    run(json.dumps({"status": "SUCCESS", "response": '{"items": ["z"]}', "structured_output": {"items": ["y"]}}))
    assert backends.AgyBackend().structured("s", CONTENT, Out).items == ["y"]


def test_an_empty_answer_says_so(run):
    run(reply(""))
    with pytest.raises(backends.BackendError, match=r"agy \(gemini-x\) answered with nothing"):
        backends.AgyBackend("gemini-x").structured("s", CONTENT, Out)


def test_text_after_the_json_is_ignored(run):
    run(reply('{"items": ["x"]}\nHope this helps! {not json}'))
    assert backends.AgyBackend().structured("s", CONTENT, Out).items == ["x"]
