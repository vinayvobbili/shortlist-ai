"""`shortlist vercel-eval` scores the same (resume, posting) pairs on several gateway models and on the scorer you use
now, then reports how close each model comes, what it costs and how often its answers are valid. Everything here is
made up (Initech, Globex, Umbrella) and runs against fakes: no network, no key, no real model."""

import json
import re
import subprocess

import pytest
from test_backends import FakeServer
from test_vercel_backend import KEY, fake_security

from shortlist_ai import backends, vercel_eval
from shortlist_ai.backends import BackendError, RequestLimit, Usage
from shortlist_ai.cli import build_parser, main
from shortlist_ai.prompts import request_text
from shortlist_ai.schema import CandidateAssessment, JobSpec, Requirement, RequirementAssessment, Resume

PRICES = {"data": [
    {"id": "acme/strict", "type": "language", "pricing": {"input": "0.000001", "output": "0.000002"}},
    {"id": "acme/lenient", "type": "language", "pricing": {"input": "0.0000005", "output": "0.000001"}},
    {"id": "acme/flipped", "type": "language", "pricing": {"input": "0.000002", "output": "0.000004"}},
    {"id": "acme/sloppy", "type": "language", "pricing": {"input": "0.000001", "output": "0.000001"}},
    {"id": "acme/refused", "type": "language", "pricing": {"input": "0.000001", "output": "0.000001"}},
    {"id": "acme/limited", "type": "language", "pricing": {"input": "0.000001", "output": "0.000001"}},
    {"id": "acme/free-lunch", "type": "language", "pricing": {"input": "0", "output": "0"}},
    {"id": "acme/no-price", "type": "image"},
]}

POSTINGS = {  # strict scores against a resume with Python and SQL: 100, 50, 0
    "initech": "Data Engineer at Initech\nRequires: python, sql\n",
    "globex": "Analyst at Globex\nRequires: python, spark\n",
    "umbrella": "Platform Engineer at Umbrella\nRequires: go, rust\n",
}


class Scripted:
    """A deterministic stand-in for a model: reads the skills from the resume and the requirements from the posting,
    and judges each by its `mood`: strict (met or not), lenient (partial where missing) or flipped (the reverse)."""
    reads_documents = False

    def __init__(self, model, name="fake", mood="strict", per_call=(1000, 500)):
        self.name, self.model, self.mood = name, model, mood
        self.usage, self.per_call = Usage(), per_call
        self.requests, self.max_requests = 0, None
        self.calls = []

    def fail(self, output_type, text):
        """Override: raise a BackendError for this call, or return None."""

    def structured(self, system, content, output_type):
        text = request_text(content)
        if self.max_requests is not None and self.requests >= self.max_requests:
            raise RequestLimit("stopped after the limit")
        self.requests += 1
        self.calls.append(output_type.__name__)
        if (error := self.fail(output_type, text)) is not None:
            raise error
        self.usage.add(*self.per_call)
        if output_type is Resume:
            line = next(x for x in text.splitlines() if x.startswith("Skills:"))
            return Resume(full_name="Pat Doe", email=None, phone=None, location=None, links=[], summary=None,
                          experience=[], education=[], certifications=[], languages=[],
                          skills=[s.strip() for s in line.split(":")[1].split(",")])
        if output_type is JobSpec:
            wanted = next(x for x in text.splitlines() if x.startswith("Requires:")).split(":")[1].split(",")
            return JobSpec(title=text.splitlines()[1].split(" at ")[0].strip(),
                           requirements=[Requirement(id=s.strip(), description=s.strip(), kind="must_have")
                                         for s in wanted])
        skills = next(x for x in text.splitlines() if x.startswith("Skills:"))
        out = []
        for req_id, description in re.findall(r"^- id=(\S+) \[\w+\]: (.+)$", text, re.M):
            hit = description.lower() in skills.lower()
            verdict = ("met" if hit else "not_met") if self.mood != "flipped" else ("not_met" if hit else "met")
            if self.mood == "lenient" and not hit:
                verdict = "partial"
            out.append(RequirementAssessment(requirement_id=req_id, verdict=verdict, reasoning="fake",
                                             evidence=[skills] if verdict != "not_met" else []))
        return CandidateAssessment(assessments=out, summary="fake")


class Sloppy(Scripted):
    """Answers the Umbrella posting's score with something that isn't the schema."""

    def fail(self, output_type, text):
        if output_type is CandidateAssessment and "id=rust" in text:  # the Umbrella posting's score
            return BackendError("The fake model's output didn't validate at 4096 tokens (not the expected JSON)")


class Refused(Scripted):
    def fail(self, output_type, text):
        return BackendError("The vercel API at https://x refused the key (401): invalid", status=401)


class Limited(Scripted):
    def fail(self, output_type, text):
        return BackendError("The vercel API at https://x answered 429: rate limit", status=429)


MODELS = {"acme/strict": Scripted, "acme/lenient": lambda m: Scripted(m, mood="lenient"),
          "acme/flipped": lambda m: Scripted(m, mood="flipped"), "acme/sloppy": Sloppy,
          "acme/refused": Refused, "acme/limited": Limited}


def make_model(model, response_format="json_schema"):
    return MODELS[model](model)


def make_reference(spec):
    return Scripted(spec.partition(":")[2] or "reference", name=spec.partition(":")[0])


@pytest.fixture
def inputs(tmp_path):
    resumes = tmp_path / "in" / "resumes"
    jobs = tmp_path / "in" / "jobs"
    resumes.mkdir(parents=True)
    jobs.mkdir(parents=True)
    (resumes / "pat.txt").write_text("Pat Doe\nSkills: python, sql\n")
    for name, text in POSTINGS.items():
        (jobs / f"{name}.txt").write_text(text)
    prices = tmp_path / "models.json"
    prices.write_text(json.dumps(PRICES))
    return tmp_path


def parse(inputs, *extra, models="acme/strict"):
    return build_parser().parse_args([
        "vercel-eval", "--resume", str(inputs / "in/resumes/pat.txt"), "--jobs", str(inputs / "in/jobs"),
        "--models", models, "--against", "fake:reference", "--out", str(inputs / "out"),
        "--prices", str(inputs / "models.json"), *extra])


def go(inputs, *extra, **kw):
    code = vercel_eval.run(parse(inputs, *extra, **kw), make_model=make_model, make_reference=make_reference)
    out = inputs / "out"
    report = next(out.glob("vercel-eval-*.md")).read_text() if list(out.glob("vercel-eval-*.md")) else ""
    data = json.loads(next(out.glob("vercel-eval-*.json")).read_text()) if list(out.glob("vercel-eval-*.json")) else {}
    return code, report, data


# -- the numbers

def test_spearman_is_the_rank_correlation_and_ties_share_a_rank():
    assert vercel_eval.spearman([1, 2, 3, 4], [10, 20, 30, 40]) == pytest.approx(1.0)
    assert vercel_eval.spearman([1, 2, 3, 4], [4, 3, 2, 1]) == pytest.approx(-1.0)
    assert vercel_eval.spearman([1, 2, 2, 4], [1, 2, 2, 4]) == pytest.approx(1.0)
    assert vercel_eval.spearman([1, 2, 3, 4, 5], [2, 1, 4, 3, 5]) == pytest.approx(0.8)


def test_spearman_is_none_when_there_is_nothing_to_rank():
    assert vercel_eval.spearman([1], [1]) is None
    assert vercel_eval.spearman([5, 5, 5], [1, 2, 3]) is None  # one side never varies


def test_agreement_compares_only_the_pairs_both_scored():
    ref = {"a": 90.0, "b": 70.0, "c": 50.0, "d": 30.0}
    got = {"a": 92.0, "b": 60.0, "c": 50.0, "z": 10.0}
    agreement = vercel_eval.agreement(ref, got)
    assert agreement.n == 3
    assert agreement.mean_abs_diff == pytest.approx((2 + 10 + 0) / 3)
    assert agreement.within_5 == pytest.approx(2 / 3)
    assert agreement.spearman == pytest.approx(1.0)


def test_agreement_with_nothing_in_common_is_empty():
    agreement = vercel_eval.agreement({"a": 1.0}, {"b": 2.0})
    assert agreement.n == 0 and agreement.mean_abs_diff is None and agreement.within_5 is None


# -- prices

def test_prices_come_from_the_models_list_per_token(inputs):
    prices = vercel_eval.load_prices(inputs / "models.json")
    assert prices["acme/strict"] == (0.000001, 0.000002)
    assert prices["acme/free-lunch"] == (0.0, 0.0)
    assert "acme/no-price" not in prices


# -- where the report may go

def git(path, *args):
    subprocess.run(["git", "-C", str(path), *args], check=True, capture_output=True, env=vercel_eval.clean_git_env())


def test_a_report_may_not_go_into_a_repo_that_has_a_remote(tmp_path):
    repo = tmp_path / "public"
    (repo / "reports").mkdir(parents=True)
    git(repo, "init", "-q")
    git(repo, "remote", "add", "origin", "https://example.com/globex/public.git")
    with pytest.raises(SystemExit, match="has a remote"):
        vercel_eval.check_private(repo / "reports")


def test_a_git_hooks_environment_does_not_make_every_folder_look_like_that_repo(tmp_path, monkeypatch):
    """A pre-push hook runs with GIT_DIR set to the repo being pushed, which has a remote."""
    repo = tmp_path / "pushed"
    repo.mkdir()
    git(repo, "init", "-q")
    git(repo, "remote", "add", "origin", "https://example.com/globex/pushed.git")
    monkeypatch.setenv("GIT_DIR", str(repo / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(repo))
    vercel_eval.check_private(tmp_path / "plain" / "deeper")
    with pytest.raises(SystemExit, match="has a remote"):
        vercel_eval.check_private(repo / "reports")


def test_a_report_may_go_into_a_local_only_repo_or_a_plain_folder(tmp_path):
    local = tmp_path / "private-notes"
    local.mkdir()
    git(local, "init", "-q")
    vercel_eval.check_private(local / "new-folder")
    vercel_eval.check_private(tmp_path / "plain" / "deeper")


# -- the run

def test_it_reports_agreement_validity_latency_tokens_and_cost_per_model(inputs):
    code, report, data = go(inputs, models="acme/strict,acme/lenient,acme/flipped")
    assert code == 0
    ref = data["reference"]["scores"]
    assert sorted(ref.values()) == [0.0, 50.0, 100.0]
    strict, lenient, flipped = (data["models"][m] for m in ("acme/strict", "acme/lenient", "acme/flipped"))
    assert strict["agreement"] == pytest.approx({"n": 3, "spearman": 1.0, "mean_abs_diff": 0.0, "within_5": 1.0})
    assert lenient["agreement"]["spearman"] == pytest.approx(1.0)
    assert lenient["agreement"]["mean_abs_diff"] == pytest.approx((0 + 25 + 50) / 3)
    assert lenient["agreement"]["within_5"] == pytest.approx(1 / 3)
    assert flipped["agreement"]["spearman"] == pytest.approx(-1.0)
    assert strict["valid_share"] == 1.0 and strict["errors"] == 0 and strict["invalid"] == 0
    assert strict["median_latency_s"] >= 0
    # 1 resume + 3 postings + 3 scores = 7 calls of 1,000 in and 500 out each
    assert (strict["calls"], strict["input_tokens"], strict["output_tokens"]) == (7, 7000, 3500)
    assert strict["cost_usd"] == pytest.approx(7000 * 0.000001 + 3500 * 0.000002)
    assert strict["cost_per_1000"] == pytest.approx(strict["cost_usd"] / 3 * 1000)
    assert lenient["cost_usd"] == pytest.approx(7000 * 0.0000005 + 3500 * 0.000001)
    for model in ("acme/strict", "acme/lenient", "acme/flipped"):
        assert model in report
    assert "per 1,000 scores" in report and "Spearman" in report and "within 5" in report


def test_the_report_opens_with_a_short_answer(inputs):
    _, report, _ = go(inputs, models="acme/strict,acme/lenient,acme/flipped")
    head = report.split("\n\n## ")[0]
    assert "acme/strict" in head and "closest" in head.lower()
    assert "cheapest" in head.lower() and "acme/lenient" in head


def test_the_current_scorer_is_the_reference_and_is_reported_too(inputs):
    _, report, data = go(inputs)
    assert data["reference"]["backend"] == "fake:reference"
    assert "reference" in report.lower()
    assert data["reference"]["cost_usd"] is None  # no per-token price: a subscription or a local model


def test_a_model_that_answers_off_schema_lowers_its_valid_share_and_keeps_going(inputs):
    code, _, data = go(inputs, models="acme/strict,acme/sloppy")
    sloppy = data["models"]["acme/sloppy"]
    assert code == 0
    assert sloppy["invalid"] == 1 and sloppy["valid_share"] == pytest.approx(6 / 7)
    assert sloppy["agreement"]["n"] == 2 and len(sloppy["errors_by_pair"]) == 1
    assert "validate" in next(iter(sloppy["errors_by_pair"].values()))


def test_a_refused_key_stops_the_run_and_no_later_model_is_called(inputs):
    code, report, data = go(inputs, models="acme/refused,acme/strict")
    assert code == 2
    assert "acme/strict" not in data["models"]
    assert "INCOMPLETE" in report and "key" in report.lower()
    assert KEY not in report


def test_a_rate_limited_model_is_skipped_after_its_retries_and_the_others_go_on(inputs):
    code, report, data = go(inputs, models="acme/limited,acme/strict")
    limited = data["models"]["acme/limited"]
    assert limited["halted"].startswith("rate limited")
    assert limited["calls"] == 0 and limited["agreement"]["n"] == 0
    assert data["models"]["acme/strict"]["agreement"]["n"] == 3
    assert code == 2 and "INCOMPLETE" in report  # a model that scored nothing makes the run incomplete


def failing(status, said):
    class Failing(Scripted):
        def fail(self, output_type, text):
            return BackendError(f"The vercel API at https://x answered {status}: {said}", status=status)

    return Failing


def run_with(inputs, name, backend, *extra):
    args = parse(inputs, *extra, models=f"{name},acme/strict")
    code = vercel_eval.run(args, make_model=lambda m, f="": (backend if m == name else Scripted)(m),
                           make_reference=make_reference)
    return code, json.loads(next((inputs / "out").glob("*.json")).read_text())


def test_a_payment_or_budget_error_stops_the_whole_run(inputs):
    code, data = run_with(inputs, "acme/limited", failing(402, "quota_for_entity_exceeded"))
    assert code == 2 and data["not_run"] == ["acme/strict"]
    assert data["models"]["acme/limited"]["halted"].startswith("payment or budget error")


@pytest.mark.parametrize(("status", "said"), [
    (403, "This model is not available on the free tier"),
    (403, "Free credits temporarily have restricted access due to abuse."),
    (400, "No providers that disallow prompt training available for model: acme/limited"),
])
def test_a_refusal_about_one_model_skips_only_that_model(inputs, status, said):
    code, data = run_with(inputs, "acme/limited", failing(status, said))
    assert code == 2 and data["not_run"] == []
    assert data["models"]["acme/limited"]["halted"]
    assert data["models"]["acme/strict"]["agreement"]["n"] == 3


def test_a_run_killed_partway_keeps_the_models_it_finished(inputs):
    class Killed(Scripted):
        def fail(self, output_type, text):
            raise KeyboardInterrupt

    args = parse(inputs, models="acme/strict,acme/lenient")
    with pytest.raises(KeyboardInterrupt):
        vercel_eval.run(args, make_model=lambda m, f="": (Killed if m == "acme/lenient" else Scripted)(m),
                        make_reference=make_reference)
    data = json.loads(next((inputs / "out").glob("*.json")).read_text())
    assert data["models"]["acme/strict"]["agreement"]["n"] == 3
    assert data["not_run"] == ["acme/lenient"] and "still running" in data["incomplete"]
    assert "INCOMPLETE" in next((inputs / "out").glob("*.md")).read_text()
    assert sorted(p.suffix for p in (inputs / "out").iterdir()) == [".json", ".md"]


def test_each_call_prints_a_progress_line(inputs, capsys):
    go(inputs)
    assert "acme/strict: call 7 ok in" in capsys.readouterr().err


def test_a_failed_call_prints_why(inputs, capsys):
    go(inputs, models="acme/limited")
    assert "acme/limited: call 1 failed (BackendError: The vercel API at https://x answered 429" in (
        capsys.readouterr().err)


def test_an_earlier_reports_reference_is_reused_without_scoring_it_again(inputs):
    go(inputs)
    (earlier,) = (inputs / "out").glob("*.json")
    saved = earlier.rename(inputs / "earlier.json")
    for old in (inputs / "out").iterdir():
        old.unlink()

    def never(spec):
        raise AssertionError("the reference was scored again")

    args = parse(inputs, "--reference-from", str(saved), "--sample", "2", models="acme/lenient")
    assert vercel_eval.run(args, make_model=make_model, make_reference=never) == 0
    data = json.loads(next((inputs / "out").glob("*.json")).read_text())
    assert len(data["reference"]["scores"]) == 2 and data["models"]["acme/lenient"]["agreement"]["n"] == 2
    assert "scores reused from earlier.json" in data["reference"]["backend"]


def test_a_saved_reference_must_be_the_same_scorer_and_cover_every_pair(inputs):
    go(inputs, "--sample", "2")
    (saved,) = (inputs / "out").glob("*.json")
    with pytest.raises(SystemExit, match="no score for 1 pair"):
        vercel_eval.run(parse(inputs, "--reference-from", str(saved)), make_model=make_model,
                        make_reference=make_reference)
    args = parse(inputs, "--reference-from", str(saved), "--sample", "2")
    args.against = "other:scorer"
    with pytest.raises(SystemExit, match="not --against other:scorer"):
        vercel_eval.run(args, make_model=make_model, make_reference=make_reference)


def test_the_reasoning_effort_reaches_the_gateway_and_the_report(inputs, gateway, monkeypatch):
    monkeypatch.setattr(vercel_eval, "keychain_key", lambda service, what: KEY)
    made = vercel_eval.vercel_maker("medium")("acme/strict")
    made.base_url = gateway.url
    args = parse(inputs, "--reasoning-effort", "medium")
    assert vercel_eval.run(args, make_model=lambda m, f="": made, make_reference=make_reference) == 0
    assert all(body["reasoning"] == {"effort": "medium"} for _, body in gateway.requests)
    assert all(body["max_tokens"] == 16384 for _, body in gateway.requests)
    assert "Reasoning effort asked of the gateway models: medium." in next((inputs / "out").glob("*.md")).read_text()


def test_a_reference_that_scores_nothing_sends_the_resume_to_no_model(inputs):
    def refused(spec):
        return Refused("reference")

    code = vercel_eval.run(parse(inputs), make_model=make_model, make_reference=refused)
    data = json.loads(next((inputs / "out").glob("*.json")).read_text())
    assert code == 2 and data["models"] == {} and data["requests"] == 0


def test_the_reference_spend_limit_starts_no_call_once_reached(inputs):
    def pricey(spec):
        return Scripted("claude-sonnet-5-5", name="claude", per_call=(1_000_000, 0))  # $2 a call

    args = parse(inputs, "--against-max-usd", "3", "--against-workers", "1")
    args.against = "claude:claude-sonnet-5-5"
    code = vercel_eval.run(args, make_model=make_model, make_reference=pricey)
    data = json.loads(next((inputs / "out").glob("*.json")).read_text())
    assert code == 2 and data["reference"]["calls"] == 2
    assert data["reference"]["halted"].startswith("spend limit reached ($4.00 of $3.00)")


def test_a_spend_limit_needs_a_priced_reference_model(inputs):
    with pytest.raises(SystemExit, match="needs a reference model with a price"):
        go(inputs, "--against-max-usd", "3")


def test_the_report_lists_who_serves_each_model_and_their_data_flags(inputs):
    vercel_eval.run(parse(inputs), make_model=make_model, make_reference=make_reference,
                    providers_of=lambda m: [{"name": "globexcloud", "no_training": True, "zdr": False}])
    report = next((inputs / "out").glob("*.md")).read_text()
    assert "globexcloud (no training: yes, zero data retention: no)" in report


def test_the_claude_reference_reads_its_key_from_the_keychain_item_named(monkeypatch):
    monkeypatch.setattr(backends.sys, "platform", "darwin")
    calls = fake_security(monkeypatch, key="made-up-anthropic-key")
    backend = vercel_eval.reference_backend("claude:claude-sonnet-5-5", "initech-anthropic")
    assert backend.model == "claude-sonnet-5-5" and backend.client.api_key == "made-up-anthropic-key"
    assert "initech-anthropic" in calls[0]


def test_the_request_guard_stops_the_run_and_marks_it_incomplete(inputs):
    code, report, data = go(inputs, "--max-requests", "9", models="acme/strict,acme/lenient")
    assert code == 2
    assert "INCOMPLETE" in report and "9 requests" in report
    assert data["models"]["acme/strict"]["agreement"]["n"] == 3  # its 7 calls fit
    assert data["models"]["acme/lenient"]["halted"].startswith("request limit")
    assert data["requests"] == 9


def test_a_model_the_gateway_does_not_list_is_refused_before_any_call(inputs):
    with pytest.raises(SystemExit, match="acme/typo"):
        go(inputs, models="acme/strict,acme/typo")
    assert not (inputs / "out").exists() or not list((inputs / "out").glob("*.md"))


def test_sample_takes_a_repeatable_subset_of_the_postings(inputs):
    _, _, first = go(inputs, "--sample", "2")
    for old in (inputs / "out").iterdir():
        old.unlink()
    _, _, second = go(inputs, "--sample", "2")
    assert len(first["reference"]["scores"]) == 2
    assert first["reference"]["scores"] == second["reference"]["scores"]


def test_inputs_are_only_read(inputs):
    before = {p: p.read_bytes() for p in (inputs / "in").rglob("*") if p.is_file()}
    go(inputs, models="acme/strict,acme/lenient")
    assert {p: p.read_bytes() for p in (inputs / "in").rglob("*") if p.is_file()} == before
    assert sorted(p.name for p in (inputs / "in").rglob("*")) == sorted(
        ["resumes", "jobs", "pat.txt", *[f"{n}.txt" for n in POSTINGS]])


def test_the_report_is_written_where_asked_and_nowhere_else(inputs):
    go(inputs)
    assert sorted(p.suffix for p in (inputs / "out").iterdir()) == [".json", ".md"]


# -- the real backend, end to end, against a fake gateway

@pytest.fixture
def gateway():
    fake = FakeServer()
    fake.reply = lambda body: (200, answer(body))
    yield fake
    fake.httpd.shutdown()
    fake.httpd.server_close()


def answer(body):
    """What the gateway's model says, by the schema the request asks for."""
    system = " ".join(m["content"] for m in body["messages"])
    schema = body["response_format"]["json_schema"]["name"]
    skills = ["python", "sql"]
    if schema == "Resume":
        text = {"full_name": "Pat Doe", "email": None, "phone": None, "location": None, "links": [], "summary": None,
                "experience": [], "education": [], "skills": skills, "certifications": [], "languages": []}
    elif schema == "JobSpec":
        text = {"title": "Engineer", "requirements": [{"id": "python", "description": "python", "kind": "must_have"}]}
    else:
        line = next(x for x in system.splitlines() if x.startswith("Skills:"))
        text = {"assessments": [{"requirement_id": "python", "verdict": "met", "evidence": [line], "reasoning": "ok"}],
                "summary": "fine"}
    return {"choices": [{"message": {"role": "assistant", "content": json.dumps(text)}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 20}}


def test_a_gateway_model_is_called_with_its_id_and_the_key_and_scores_through_the_whole_pipeline(inputs, gateway):
    def make(model, response_format="json_schema"):
        return backends.VercelBackend(model, api_key=KEY, url=gateway.url, response_format=response_format)

    args = parse(inputs, models="acme/strict")
    code = vercel_eval.run(args, make_model=make, make_reference=make_reference)
    assert code == 0
    assert {body["model"] for _, body in gateway.requests} == {"acme/strict"}
    assert {h["Authorization"] for h in gateway.headers} == {f"Bearer {KEY}"}
    data = json.loads(next((inputs / "out").glob("*.json")).read_text())
    assert data["models"]["acme/strict"]["valid_share"] == 1.0
    assert data["requests"] == len(gateway.requests) > 0
    assert KEY not in json.dumps(data) and KEY not in next((inputs / "out").glob("*.md")).read_text()


def test_a_missing_keychain_key_stops_before_any_call_with_the_command_to_store_it(inputs, monkeypatch):
    monkeypatch.setattr(backends.sys, "platform", "darwin")
    fake_security(monkeypatch, returncode=44)
    with pytest.raises(SystemExit) as caught:
        main(["vercel-eval", "--resume", str(inputs / "in/resumes/pat.txt"), "--jobs", str(inputs / "in/jobs"),
              "--models", "acme/strict", "--against", "agy", "--out", str(inputs / "out"),
              "--prices", str(inputs / "models.json")])
    assert 'security add-generic-password -s vercel-ai-gateway -a "$USER" -w' in str(caught.value)
    assert not (inputs / "out").exists()


def test_the_defaults_name_gateway_models_with_structured_output_and_the_cheap_ones_first():
    assert "amazon/ergo-1.0" in vercel_eval.DEFAULT_MODELS
    assert "alibaba/qwen3.7-flash" in vercel_eval.DEFAULT_MODELS
    assert len(set(vercel_eval.DEFAULT_MODELS)) == len(vercel_eval.DEFAULT_MODELS) >= 5
    assert all("/" in m and not m.endswith("-batch") for m in vercel_eval.DEFAULT_MODELS)
