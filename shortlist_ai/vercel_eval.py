"""`shortlist vercel-eval`: score the same (resume, posting) pairs on several Vercel AI Gateway models and on the scorer
you use now, and report for each model how close it comes to that scorer, how often its answers are valid, how fast
it is and what it costs.

Read-only: it reads the resume and posting files you name and writes one report (a .md and a .json) to --out. Nothing
else is touched, and there is no cache, so every number comes from calls this run made. The report holds scores of
real postings against a real resume: --out must not be inside a git repo that has a remote.

The whole pipeline runs on each model, as in use: it extracts the resume and each posting, then scores every pair.
The cost therefore includes those extraction calls, spread over the pairs. Prices are the gateway's public per-token
prices (its model list needs no key); caching and batch discounts are not applied, so a cost is an upper bound."""

import json
import os
import random
import re
import statistics
import subprocess
import sys
import threading
import time
import urllib.request
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path

from .backends import (
    CLAUDE_MODEL,
    PRICES,
    VERCEL_KEYCHAIN,
    VERCEL_URL,
    BackendError,
    ClaudeBackend,
    RequestLimit,
    VercelBackend,
    _rejected_answer,
    get_backend,
    keychain_key,
)
from .extract import extract_job, load_job_spec
from .pipeline import match_jobs

# Language models on the gateway that return structured output, picked from its public model list (2026-12):
# the two named up front, the cheapest few that aren't a free preview or a batch listing, one cheap model from the
# family the scorer is tuned on, and one strong model as the ceiling. Prices are USD per million tokens in/out.
DEFAULT_MODELS = (
    "amazon/ergo-1.0",              # 1M context, reasoning; 1.00 / 3.00
    "alibaba/qwen3.7-flash",        # 991K context, reasoning; 0.03 / 0.13
    "mistral/mistral-nemo",         # 131K context; the cheapest real language model with it: 0.029 / 0.03
    "openai/gpt-oss-20b",           # 131K context, reasoning, open weights; 0.03 / 0.14
    "anthropic/claude-haiku-5.5",   # 1M context; 0.10 / 0.50
    "anthropic/claude-sonnet-5.5",  # 1M context; 2.00 / 10.00: the strong reference model
)
MAX_REQUESTS = 400  # default cap on gateway requests for a run, retries counted; about 40 postings on 6 models
WITHIN = 5.0        # points: "close enough" for the share-within figure


def say(msg: str):
    print(f"  {msg}", file=sys.stderr, flush=True)


# -- the numbers

def _ranks(values: list[float]) -> list[float]:
    """Each value's rank, 1 for the smallest; equal values share the average of their ranks."""
    order = sorted(range(len(values)), key=lambda i: values[i])
    ranks = [0.0] * len(values)
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and values[order[j + 1]] == values[order[i]]:
            j += 1
        for k in range(i, j + 1):
            ranks[order[k]] = (i + j) / 2 + 1
        i = j + 1
    return ranks


def spearman(xs: list[float], ys: list[float]) -> float | None:
    """Spearman's rank correlation, or None for fewer than two pairs or a side that never varies."""
    if len(xs) < 2 or len(xs) != len(ys):
        return None
    rx, ry = _ranks(list(xs)), _ranks(list(ys))
    mx, my = statistics.fmean(rx), statistics.fmean(ry)
    cov = sum((a - mx) * (b - my) for a, b in zip(rx, ry, strict=True))
    spread = (sum((a - mx) ** 2 for a in rx) * sum((b - my) ** 2 for b in ry)) ** 0.5
    return cov / spread if spread else None


@dataclass
class Agreement:
    n: int                          # pairs both scorers scored
    spearman: float | None
    mean_abs_diff: float | None     # points on the 0-100 score
    within_5: float | None          # share of those pairs within 5 points


def agreement(reference: dict[str, float], got: dict[str, float]) -> Agreement:
    """How `got` compares with `reference` on the pairs both scored."""
    common = sorted(set(reference) & set(got))
    if not common:
        return Agreement(0, None, None, None)
    ref, mine = [reference[p] for p in common], [got[p] for p in common]
    diffs = [abs(a - b) for a, b in zip(ref, mine, strict=True)]
    return Agreement(len(common), spearman(ref, mine), statistics.fmean(diffs),
                     sum(d <= WITHIN for d in diffs) / len(diffs))


# -- prices

def load_prices(source: Path | None = None) -> dict[str, tuple[float, float]]:
    """{model id: (USD per input token, USD per output token)} from the gateway's model list: the file `source`
    (a saved copy), or the public list at the gateway, which needs no key. Models with no price are left out."""
    if source is not None:
        listing = json.loads(Path(source).read_text())
    else:
        request = urllib.request.Request(f"{VERCEL_URL}/models", headers={"User-Agent": "shortlist-ai"})
        with urllib.request.urlopen(request, timeout=30) as reply:
            listing = json.loads(reply.read())
    prices = {}
    for model in listing.get("data", []):
        price = model.get("pricing") or {}
        try:
            prices[model["id"]] = (float(price["input"]), float(price["output"]))
        except (KeyError, TypeError, ValueError):
            continue
    return prices


def load_providers(model: str) -> list[dict]:
    """Who serves a gateway model, from its public endpoint list (no key): [{name, no_training, zdr}], where
    no_training and zdr are the gateway's own flags (None when it doesn't say). Empty when the list can't be read."""
    request = urllib.request.Request(f"{VERCEL_URL}/models/{model}/endpoints", headers={"User-Agent": "shortlist-ai"})
    try:
        with urllib.request.urlopen(request, timeout=30) as reply:
            listing = json.loads(reply.read())
        return [{"name": e.get("provider_name"), "no_training": e.get("has_no_training"), "zdr": e.get("has_zdr")}
                for e in listing["data"]["endpoints"]]
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return []


# -- where the report may go

def clean_git_env() -> dict:
    """The environment without GIT_DIR, GIT_WORK_TREE and the like: a git hook (pre-push) sets them to the repo being
    pushed, and `git -C folder` would then answer about that repo whatever the folder is."""
    return {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}


def check_private(out: Path):
    """Refuse an --out inside a git repo that has a remote: the report holds a real resume's scores against real
    postings, and a repo with a remote can be pushed (or made public). A local-only repo or a plain folder is fine."""
    here = Path(out).expanduser().resolve()
    while not here.exists():
        here = here.parent
    try:
        top = subprocess.run(["git", "-C", str(here), "rev-parse", "--show-toplevel"], capture_output=True,
                             text=True, timeout=30, env=clean_git_env())
        if top.returncode:
            return
        remotes = subprocess.run(["git", "-C", top.stdout.strip(), "remote"], capture_output=True, text=True,
                                 timeout=30, env=clean_git_env()).stdout.split()
    except (OSError, subprocess.TimeoutExpired):
        return
    if remotes:
        raise SystemExit(f"Error: --out {out} is inside the git repo {top.stdout.strip()}, which has a remote "
                         f"({', '.join(remotes)}); the report holds scores of real postings, so pick a private "
                         "folder with no remote")


# -- measuring one backend

class Meter:
    """A backend that records what each call did: whether the answer was valid structured output, how long it took,
    and why a backend stopped answering. A refused key, a payment or budget error (402) or a used-up request limit
    ends the whole run; a 429 that outlasted its retries, a model the free tier doesn't cover, one with no provider
    that meets the no-training rule, or one the gateway doesn't serve ends only this model's. With max_usd, no call
    starts once the tokens used so far cost that much (priced by shortlist-ai's table). Once stopped it sends
    nothing more."""

    def __init__(self, backend, max_usd: float | None = None, label: str | None = None):
        self.backend = backend
        self.max_usd = max_usd
        self.label = label                # with one, each call prints a progress line
        self.name, self.model, self.reads_documents = backend.name, backend.model, backend.reads_documents
        self.seconds: list[float] = []   # per call the model answered, valid or not
        self.valid = self.invalid = self.failed = 0
        self.halted: str | None = None
        self.stop_all = False
        self._lock = threading.Lock()

    def structured(self, system, content, output_type):
        if self.max_usd is not None and (spent := self.backend.usage.cost_usd(self.model)) >= self.max_usd:
            self._note(f"spend limit reached (${spent:.2f} of ${self.max_usd:.2f})")
        if self.halted:
            raise BackendError(f"not sent: {self.halted}")
        start = time.monotonic()
        try:
            result = self.backend.structured(system, content, output_type)
        except RequestLimit as e:
            self._note(halted=f"request limit reached ({e})", stop_all=True)
            raise
        except BackendError as e:
            self._failed(e, time.monotonic() - start)
            self._progress(f"failed ({_brief(e)[:200]})", time.monotonic() - start)
            raise
        with self._lock:
            self.valid += 1
            self.seconds.append(time.monotonic() - start)
        self._progress("ok", time.monotonic() - start)
        return result

    def _progress(self, outcome: str, seconds: float):
        if self.label:
            say(f"{self.label}: call {self.valid + self.invalid + self.failed} {outcome} in {seconds:.0f}s")

    def _note(self, halted: str, stop_all: bool = False):
        with self._lock:
            self.halted = self.halted or halted
            self.stop_all = self.stop_all or stop_all

    def _failed(self, e: BackendError, seconds: float):
        if e.status == 403 and _MODEL_REFUSED.search(str(e)):
            self._note(f"this model isn't open to the key or the free tier (403): {_brief(e)}")
        elif e.status in (401, 403):
            self._note(f"key refused ({e.status}): {_brief(e)}", stop_all=True)
        elif e.status == 429:
            self._note("rate limited (429) and the retries ran out")
        elif e.status == 402:
            self._note(f"payment or budget error (402): {_brief(e)}", stop_all=True)
        elif e.status == 400 and "disallow prompt training" in str(e):
            self._note("no provider of this model meets the no-prompt-training rule (400)")
        elif e.status == 404:
            self._note("the gateway doesn't serve this model (404)")
        invalid = _rejected_answer(e) or any(w in str(e) for w in ("didn't validate", "answered with nothing"))
        with self._lock:
            if invalid:
                self.invalid += 1
                self.seconds.append(seconds)
            else:
                self.failed += 1


# How the gateway words a 403 that is about one model (not in the free tier, restricted, or off an allowlist).
_MODEL_REFUSED = re.compile(r"free[ -]?(tier|credits?)|restricted|allow-?list", re.IGNORECASE)


def _pair(resume: Path, job_id: str) -> str:
    return f"{resume.stem} / {job_id}"


def _brief(e: Exception) -> str:
    return f"{type(e).__name__}: {e}"[:300]


def score_pairs(backend, resumes: list[Path], jobs: list[Path], context: str | None,
                workers: int = 1) -> tuple[dict, dict]:
    """Score every resume against every posting on `backend`: ({pair: score}, {pair: why it failed})."""
    scores: dict[str, float] = {}
    errors: dict[str, str] = {}
    specs = {}
    for job in jobs:
        try:
            specs[job.stem] = load_job_spec(job) if job.suffix.lower() == ".json" else extract_job(job, backend)
        except Exception as e:
            errors.update({_pair(r, job.stem): _brief(e) for r in resumes})
    for resume in resumes if specs else []:
        try:
            matches = match_jobs(resume, specs, backend, context=context, workers=workers)
        except Exception as e:  # the resume itself couldn't be read or extracted
            errors.update({_pair(resume, job_id): _brief(e) for job_id in specs})
            continue
        scores.update({_pair(resume, m.job_id): m.result.score for m in matches.matches})
        errors.update({_pair(resume, job_id): why for job_id, why in matches.errors.items()})
    return scores, errors


@dataclass
class Run:
    model: str                      # what the report calls it: a gateway model id, or the reference's name
    backend: str
    meter: Meter
    scores: dict
    errors: dict
    input_tokens: int
    output_tokens: int
    requests: int
    cost_usd: float | None

    def summary(self, reference: dict | None, attempted: int) -> dict:
        m = self.meter
        answered = m.valid + m.invalid
        per_1000 = self.cost_usd / len(self.scores) * 1000 if self.cost_usd is not None and self.scores else None
        return {
            "backend": self.backend,
            "pairs_attempted": attempted, "pairs_scored": len(self.scores),
            "agreement": asdict(agreement(reference, self.scores)) if reference is not None else None,
            "calls": answered, "valid": m.valid, "invalid": m.invalid, "errors": m.failed,
            "valid_share": m.valid / answered if answered else None,
            "median_latency_s": statistics.median(m.seconds) if m.seconds else None,
            "input_tokens": self.input_tokens, "output_tokens": self.output_tokens, "requests": self.requests,
            "cost_usd": self.cost_usd, "cost_per_1000": per_1000,
            "halted": m.halted, "scores": self.scores, "errors_by_pair": self.errors,
        }


def measure(label: str, backend, resumes, jobs, context, prices, gateway: bool = True, workers: int = 1,
            max_usd: float | None = None) -> Run:
    """Run the pairs on one backend and keep what it cost: the gateway's per-token prices for a gateway model (and
    for a reference that is one), otherwise shortlist-ai's own price table (a subscription or local model has none)."""
    meter = Meter(backend, max_usd, label)
    scores, errors = score_pairs(meter, resumes, jobs, context, workers)
    usage = getattr(backend, "usage", None)
    tokens_in, tokens_out = (usage.input_tokens, usage.output_tokens) if usage else (0, 0)
    if (gateway or backend.name == "vercel") and backend.model in prices:
        price_in, price_out = prices[backend.model]
        cost = tokens_in * price_in + tokens_out * price_out
    else:
        cost = (usage.cost_usd(backend.model) or None) if usage else None
    return Run(label, f"{backend.name}:{backend.model}", meter, scores, errors, tokens_in, tokens_out,
               getattr(backend, "requests", 0), cost)


# -- the report

def _pct(x: float | None) -> str:
    return "n/a" if x is None else f"{100 * x:.0f}%"


def _num(x: float | None, fmt: str) -> str:
    return "n/a" if x is None else format(x, fmt)


def _money(x: float | None) -> str:
    return "n/a" if x is None else f"${x:.4f}" if x < 1 else f"${x:,.2f}"


def render(data: dict, incomplete: list[str]) -> str:
    """The report as Markdown: the answer first, then one block per scorer, then every pair."""
    ref = data["reference"]
    models = data["models"]
    scored = {m: s for m, s in models.items() if s["agreement"]["n"] > 0}
    out = [f"# Gateway models against {ref['backend']}", ""]
    if scored:
        best = min(scored, key=lambda m: (scored[m]["agreement"]["mean_abs_diff"],
                                          -(-2 if scored[m]["agreement"]["spearman"] is None
                                            else scored[m]["agreement"]["spearman"])))
        a = scored[best]["agreement"]
        out.append(f"- Closest to the reference: {best}, off by {a['mean_abs_diff']:.1f} points on average, "
                   f"within {WITHIN:g} on {_pct(a['within_5'])} of {a['n']} pairs, "
                   f"Spearman {_num(a['spearman'], '.2f')}.")
        priced = {m: s for m, s in scored.items() if s["cost_per_1000"] is not None}
        if priced:
            cheap = min(priced, key=lambda m: priced[m]["cost_per_1000"])
            out.append(f"- Cheapest per 1,000 scores: {cheap}, {_money(priced[cheap]['cost_per_1000'])} "
                       f"(agreement: off by {priced[cheap]['agreement']['mean_abs_diff']:.1f} points).")
    else:
        out.append("- No model scored a pair the reference also scored.")
    if incomplete:
        out.append(f"- INCOMPLETE RUN: {'; '.join(incomplete)}.")
    out += ["", "## Setup", "",
            f"- {data['resumes']} resume(s) by {data['postings']} posting(s) = {data['pairs']} pairs, scored whole: "
            "each model extracts the resume and every posting, then scores each pair.",
            f"- Cost is the gateway's public per-token price times the tokens used, extraction included, divided by "
            f"the pairs scored: a cost per 1,000 scores. No caching or batch discount is applied, so it is an upper "
            f"bound. {data['requests']} gateway requests were sent (limit {data['max_requests']}).",
            "- Reasoning effort asked of the gateway models: "
            f"{data.get('reasoning_effort') or 'not set (each default)'}.",
            "- Agreement is measured on the pairs both scorers scored: Spearman rank correlation, mean absolute "
            f"difference in points on the 0-100 score, and the share within {WITHIN:g} points.",
            "- Valid structured output is the share of answered calls whose answer matched the schema; an HTTP error "
            "(429, 5xx) is counted as an error, not as an invalid answer.", ""]

    def block(name: str, s: dict, is_ref: bool = False):
        out.append("## Reference: your scorer today" if is_ref else f"## {name}")
        out.append("")
        out.append(f"- Backend: {s['backend']}; scored {s['pairs_scored']} of {s['pairs_attempted']} pairs.")
        if not is_ref:
            a = s["agreement"]
            out.append(f"- Agreement with the reference ({a['n']} pairs): Spearman {_num(a['spearman'], '.2f')}, "
                       f"mean difference {_num(a['mean_abs_diff'], '.1f')} points, "
                       f"within {WITHIN:g} points on {_pct(a['within_5'])}.")
        out.append(f"- Valid structured output: {_pct(s['valid_share'])} ({s['valid']} valid, {s['invalid']} invalid, "
                   f"{s['errors']} calls that failed with an error).")
        out.append(f"- Median latency: {_num(s['median_latency_s'], '.1f')} s per call.")
        out.append(f"- Tokens: {s['input_tokens']:,} in, {s['output_tokens']:,} out.")
        out.append(f"- Cost: {_money(s['cost_usd'])} for the run; {_money(s['cost_per_1000'])} per 1,000 scores"
                   + (" (no per-token price: a subscription, a local model or an unlisted id)"
                      if s["cost_usd"] is None else "") + ".")
        if s.get("providers"):
            said = {True: "yes", False: "no", None: "not said"}
            out.append("- Providers, by the gateway's public list (requests go only to ones that don't train): "
                       + "; ".join(f"{p['name']} (no training: {said[p['no_training']]}, zero data retention: "
                                   f"{said[p['zdr']]})" for p in s["providers"]) + ".")
        if s["halted"]:
            out.append(f"- Stopped: {s['halted']}.")
        for pair, why in list(s["errors_by_pair"].items())[:3]:
            out.append(f"- Failed {pair}: {why}")
        out.append("")

    block("Reference", ref, is_ref=True)
    for name, s in models.items():
        block(name, s)
    for name in data["not_run"]:
        why = "Not run yet." if "still running" in incomplete else "Not run: the run stopped first."
        out += [f"## {name}", "", f"- {why}", ""]
    out += ["## Every pair", "", "Scores out of 100, the reference first; a dash means it failed.", ""]
    for pair in sorted(ref["scores"], key=lambda p: -ref["scores"][p]):
        cells = [f"reference {ref['scores'][pair]:.0f}"] + [
            f"{n} {s['scores'][pair]:.0f}" if pair in s["scores"] else f"{n} -" for n, s in models.items()]
        out.append(f"- {pair}: " + ", ".join(cells))
    return "\n".join(out) + "\n"


# -- the command

def vercel_maker(reasoning_effort: str | None = None):
    """A function that builds a gateway backend for a model id, with the key read from the Keychain once, now: a
    missing key fails here, before any call is made."""
    key = keychain_key(VERCEL_KEYCHAIN, "Vercel AI Gateway")
    return lambda model, response_format="json_schema": VercelBackend(
        model, api_key=key, response_format=response_format, reasoning_effort=reasoning_effort)


def reference_backend(spec: str, anthropic_keychain: str | None = None):
    """`name` or `name:model` (claude, local, agy, vercel:<id>) as the scorer you use now. anthropic_keychain: for
    claude, the macOS Keychain item with the API key (else the SDK's own environment variables)."""
    name, _, model = spec.partition(":")
    if name == "claude" and anthropic_keychain:
        import anthropic

        return ClaudeBackend(model or CLAUDE_MODEL,
                             client=anthropic.Anthropic(api_key=keychain_key(anthropic_keychain, "Anthropic API")))
    return get_backend(name, model or None)


def saved_reference(report: Path, against: str, resumes: list[Path], jobs: list[Path]) -> dict:
    """The reference block of an earlier report (its .json), cut to this run's pairs, so they aren't paid for twice.
    Refused unless it is the same --against scorer and it scored every pair; its tokens and cost stay as that run's."""
    try:
        saved = json.loads(Path(report).expanduser().read_text(encoding="utf-8"))["reference"]
        backend, scores = saved["backend"], saved["scores"]
    except (OSError, ValueError, KeyError, TypeError) as e:
        raise SystemExit(f"Error: --reference-from {report} isn't a vercel-eval .json report "
                         f"({type(e).__name__})") from None
    if backend.partition(" ")[0] != against and not (":" not in against and backend.startswith(f"{against}:")):
        raise SystemExit(f"Error: --reference-from was scored by {backend}, not --against {against}")
    wanted = [_pair(r, j.stem) for r in resumes for j in jobs]
    if missing := [p for p in wanted if p not in scores]:
        raise SystemExit(f"Error: --reference-from has no score for {len(missing)} pair(s), such as {missing[0]}")
    return {**saved, "backend": f"{backend.partition(' ')[0]} (scores reused from {Path(report).name})",
            "scores": {p: scores[p] for p in wanted}, "pairs_attempted": len(wanted), "pairs_scored": len(wanted),
            "errors_by_pair": {}, "halted": None}


def run(args, make_model=None, make_reference=None, providers_of=None) -> int:
    """The command. make_model(model_id, response_format) and make_reference(spec) build the backends (the
    gateway's, with the Keychain key, and --against's) and providers_of(model_id) lists who serves a model; tests
    pass fakes. Returns the exit code: 0, or 2 when the run stopped early or a model scored nothing, with the report
    marked INCOMPLETE."""
    from .cli import _job_paths
    from .documents import SUPPORTED

    check_private(args.out)
    resumes = [Path(p) for p in args.resume]
    for p in resumes:
        if p.suffix.lower() not in SUPPORTED or not p.is_file():
            raise SystemExit(f"Error: {p} isn't a resume file ({', '.join(sorted(SUPPORTED))})")
    if len({p.stem for p in resumes}) != len(resumes):
        raise SystemExit("Error: two resumes share a name; rename one so the report can tell them apart")
    jobs = _job_paths(args.jobs)
    if args.sample and args.sample < len(jobs):
        jobs = sorted(random.Random(args.seed).sample(jobs, args.sample))
    models = [m.strip() for m in args.models.split(",") if m.strip()]
    if not models or len(set(models)) != len(models):
        raise SystemExit("Error: --models is a comma-separated list of distinct gateway model ids")
    context = args.context.read_text(encoding="utf-8") if args.context else None

    try:
        prices = load_prices(args.prices)
    except (OSError, ValueError) as e:
        say(f"couldn't read the gateway's model list ({type(e).__name__}); costs will read n/a")
        prices = {}
    if prices and (unknown := [m for m in models if m not in prices]):
        raise SystemExit(f"Error: not in the gateway's model list (or no price): {', '.join(unknown)}")

    max_usd = args.against_max_usd
    if max_usd is not None and args.against.partition(":")[2] not in PRICES:
        raise SystemExit(f"Error: --against-max-usd needs a reference model with a price here ({', '.join(PRICES)})")
    reused = saved_reference(args.reference_from, args.against, resumes, jobs) if args.reference_from else None

    make_model = make_model or vercel_maker(args.reasoning_effort)  # a missing Keychain key stops here, unspent
    make_reference = make_reference or (lambda spec: reference_backend(spec, args.anthropic_keychain))
    providers_of = providers_of or (load_providers if args.prices is None else lambda model: [])
    pairs = len(resumes) * len(jobs)

    out = Path(args.out).expanduser()
    out.mkdir(parents=True, exist_ok=True)
    stem = out / f"vercel-eval-{datetime.now():%Y%m%d-%H%M%S}"
    summaries, incomplete, used, stopped = {}, [], 0, False

    def save(notes: list[str]):
        """Write the report with what is measured so far: a run that is killed keeps every model it finished."""
        not_run = [m for m in models if m not in summaries]
        data = {"made": datetime.now().isoformat(timespec="seconds"), "resumes": len(resumes), "postings": len(jobs),
                "pairs": pairs, "max_requests": args.max_requests, "requests": used,
                "reasoning_effort": args.reasoning_effort,
                "reference": ref_summary, "models": summaries, "not_run": not_run, "incomplete": notes}
        for suffix, text in ((".json", json.dumps(data, indent=2)), (".md", render(data, notes))):
            part = stem.with_suffix(suffix + ".part")
            part.write_text(text, encoding="utf-8")
            part.replace(stem.with_suffix(suffix))

    if reused:
        say(f"reference {args.against}: {pairs} pairs reused from {args.reference_from}")
        ref_summary = reused
    else:
        say(f"reference {args.against}: {pairs} pairs")
        ref_summary = measure("reference", make_reference(args.against), resumes, jobs, context, prices,
                              gateway=False, workers=args.against_workers, max_usd=max_usd).summary(None, pairs)
    reference = ref_summary["scores"]
    save(["still running"])
    say(f"saved {stem.with_suffix('.md')}")

    if ref_summary["halted"]:
        incomplete.append(f"the reference stopped: {ref_summary['halted']}")
    if not reference:  # nothing to compare with: don't send the resume to any model
        incomplete.append("the reference scored no pair")
        stopped = True
    for model in models:
        if stopped:
            break
        say(f"{model}: {pairs} pairs")
        backend = make_model(model, args.response_format)
        if hasattr(backend, "max_requests"):
            backend.max_requests = max(args.max_requests - used, 0)
        run_ = measure(model, backend, resumes, jobs, context, prices)
        used += run_.requests
        summaries[model] = {**run_.summary(reference, pairs), "providers": providers_of(model)}
        if run_.meter.halted:
            incomplete.append(f"{model} stopped: {run_.meter.halted}")
        elif not run_.scores:
            incomplete.append(f"{model} scored no pair")
        stopped = run_.meter.stop_all
        save([*incomplete, "still running"])
        say(f"saved {model}: scored {len(run_.scores)} of {pairs} pairs")
    not_run = [m for m in models if m not in summaries]
    if not_run:
        incomplete.append(f"not run: {', '.join(not_run)}")
    if "request limit" in " ".join(incomplete):
        incomplete.append(f"the request limit was reached ({used} requests of {args.max_requests} allowed)")

    save(incomplete)
    say(f"wrote {stem.with_suffix('.md')}")
    return 2 if incomplete else 0
