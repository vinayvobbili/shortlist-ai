"""End-to-end: resumes + job -> ranked, evidence-backed shortlist."""

from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

from .backends import Backend
from .blind import blind_profile, blind_roles, scrub_context
from .extract import Cache, extract_resume
from .prefilter import bm25_rank
from .prompts import resolve
from .schema import CandidateResult, JobSpec, Resume
from .score import score_candidate, shuffle_requirements


@dataclass
class Ranking:
    job: JobSpec
    results: list[CandidateResult]                               # scored, best first
    not_assessed: list[str] = field(default_factory=list)       # below the prefilter cut
    errors: dict[str, str] = field(default_factory=dict)        # candidate -> error message


def profile_for(resume: Resume, blind: bool = True) -> str:
    """Blind by default. Unblinded mode exists only to measure what blinding prevents."""
    profile = blind_profile(resume)
    return profile if blind else f"Name: {resume.full_name}\n{profile}"


# What the scorer is told about extra facts given beside the resume (match_jobs' context).
CONTEXT_HEADING = "Further facts the candidate confirmed, beyond the resume:"


def with_context(profile: str, context: str | None, full_name: str = "") -> str:
    """The blind profile with extra facts the candidate gave beside the resume (a fact library's lines, a digest of
    their projects) as its own last section, cleaned like the rest (blind.scrub_context). The scorer quotes them
    like any other line, and a quote is checked against the whole profile, so nothing is taken on trust that
    isn't written there. No context, or a blank one: the profile as it is."""
    if not context or not context.strip():
        return profile
    return f"{profile}\n\n{CONTEXT_HEADING}\n{scrub_context(context, full_name)}"


def rank(job: JobSpec, resume_paths: list[Path], backend: Backend, *, cache: Cache | None = None,
         prefilter_k: int = 25, blind: bool = True, workers: int = 1, progress=None,
         prompts: Mapping[str, str] | None = None) -> Ranking:
    """prompts: {name: text} in place of the defaults (see prompts.py), checked before any model call."""
    progress = progress or (lambda msg: None)
    prompts = resolve(prompts)
    errors: dict[str, str] = {}

    # Stage 1: extraction (cached per file).
    profiles: dict[str, tuple[Path, str]] = {}
    roles = {}
    extraction_flags: dict[str, list[str]] = {}
    for path in resume_paths:
        candidate_id = path.stem
        try:
            progress(f"extract  {candidate_id}")
            extracted = extract_resume(path, backend, cache, prompts)
            profiles[candidate_id] = (path, profile_for(extracted.resume, blind))
            roles[candidate_id] = blind_roles(extracted.resume)
            extraction_flags[candidate_id] = extracted.flags
        except Exception as e:  # one bad file shouldn't sink the whole run
            errors[candidate_id] = f"{type(e).__name__}: {e}"

    # Stage 2: cheap prefilter for big pools.
    not_assessed: list[str] = []
    if len(profiles) > prefilter_k:
        query = " ".join(r.description for r in job.requirements)
        ordered = [cid for cid, _ in bm25_rank(query, {cid: p for cid, (_, p) in profiles.items()})]
        not_assessed = ordered[prefilter_k:]
        profiles = {cid: profiles[cid] for cid in ordered[:prefilter_k]}

    # Stage 3: LLM judgments + deterministic scoring.
    def work(item):
        candidate_id, (path, profile) = item
        progress(f"score    {candidate_id}")
        try:
            result = score_candidate(candidate_id, path.name, job, profile, backend, roles[candidate_id], prompts)
            result.flags = extraction_flags[candidate_id] + result.flags
            return result
        except Exception as e:
            errors[candidate_id] = f"{type(e).__name__}: {e}"
            return None

    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        results = [r for r in pool.map(work, profiles.items()) if r is not None]

    results.sort(key=lambda r: (-r.score, -r.must_haves_met, r.candidate_id))
    return Ranking(job, results, not_assessed, errors)


def job_order(job_id: str, result: CandidateResult) -> tuple:
    """Sort key for jobs, best fit first. Must-haves compared as a share: jobs list different numbers."""
    return (-result.score, -result.must_haves_met / max(1, result.must_haves_total), job_id)


@dataclass
class JobMatch:
    job_id: str
    job: JobSpec
    result: CandidateResult

    @property
    def gaps(self) -> list[str]:
        """Must-haves not met, as the job describes them: what a candidate would need to close."""
        return [next(r.description for r in self.job.requirements if r.id == s.requirement_id)
                for s in self.result.requirements if s.kind == "must_have" and s.verdict != "met"]


@dataclass
class JobMatches:
    resume_file: str
    matches: list[JobMatch]                                      # best fit first
    errors: dict[str, str] = field(default_factory=dict)        # job -> error message
    flags: list[str] = field(default_factory=list)              # about the resume itself


def match_jobs(resume_path: Path, jobs: dict[str, JobSpec], backend: Backend, *, cache: Cache | None = None,
               workers: int = 1, progress=None, prompts: Mapping[str, str] | None = None,
               context: str | None = None) -> JobMatches:
    """The reverse of rank(): one resume, many jobs, best fit first.

    Uses the same blind profile and scorer as rank(), so a (resume, job) score means the same
    thing in both directions. Scores are comparable across jobs because each is the weighted
    share of that job's requirements met; ties go to the job with more must-haves met.
    prompts: {name: text} in place of the defaults (see prompts.py), checked before any model call.
    context: facts the candidate confirmed beyond the resume, as text, added to the profile the scorer reads (see
    with_context). Scores made with it mean "resume plus these facts": compare them only with scores made with
    the same context. The resume is still extracted on its own, so its extraction cache is shared.
    """
    progress = progress or (lambda msg: None)
    prompts = resolve(prompts)
    progress(f"extract  {resume_path.stem}")
    extracted = extract_resume(resume_path, backend, cache, prompts)
    profile = with_context(profile_for(extracted.resume), context, extracted.resume.full_name)
    roles = blind_roles(extracted.resume)
    errors: dict[str, str] = {}

    def work(item):
        job_id, job = item
        progress(f"score    {job_id}")
        try:
            return JobMatch(job_id, job, score_candidate(resume_path.stem, resume_path.name, job, profile, backend,
                                                     roles, prompts))
        except Exception as e:
            errors[job_id] = f"{type(e).__name__}: {e}"
            return None

    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        matches = [m for m in pool.map(work, jobs.items()) if m is not None]

    matches.sort(key=lambda m: job_order(m.job_id, m.result))
    return JobMatches(resume_path.name, matches, errors, extracted.flags)


@dataclass
class OrderStability:
    resume_name: str
    job: JobSpec
    results: list[CandidateResult]  # results[0]: requirements as written; others: shuffled with seed i


def order_stability(resume_path: Path, job: JobSpec, backend: Backend, *, cache: Cache | None = None,
                    orders: int = 10, progress=None, prompts: Mapping[str, str] | None = None) -> OrderStability:
    """Score one resume against one job with the requirements in `orders` different orders.

    Scoring ignores the order, so any difference is the model reacting to a detail that shouldn't
    matter. Use it to see which verdicts behind a borderline score are stable and which aren't.
    """
    progress = progress or (lambda msg: None)
    prompts = resolve(prompts)
    extracted = extract_resume(resume_path, backend, cache, prompts)
    profile, roles = profile_for(extracted.resume), blind_roles(extracted.resume)
    results = []
    for seed in range(orders):
        progress(f"order    {seed + 1}/{orders}")
        ordered = job if seed == 0 else shuffle_requirements(job, seed)
        results.append(score_candidate(resume_path.stem, resume_path.name, ordered, profile, backend, roles, prompts))
    return OrderStability(resume_path.name, job, results)
