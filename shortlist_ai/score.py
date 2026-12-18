"""Stage 3: judge each requirement with the LLM, then compute the score in code.

The model only makes per-requirement judgments (met / partial / not_met) and must
quote its evidence verbatim from the blind profile. Everything numeric happens
here, deterministically, so scores are auditable and weights are adjustable:

  score = 100 * sum(weight * credit) / sum(weight)
  weight: must_have 3, nice_to_have 1      credit: met 1, partial 0.5, not_met 0
                                           (a partial years line: the share of the years held)

A core requirement (the role's central skill, marked by the extractor) caps the score when it isn't
met, because the weights alone let a candidate miss the job's whole point and still score well:

  core not_met: score at most 40      core partial: 65, plus a quarter of what it scored above 65

The partial cap is soft so that capped jobs keep their order instead of all tying at 65; a job with a
core partial still can't pass 73.75. The cap is recorded in the result's flags.

Too few years count in proportion and never cap: an "N+ years of X" requirement that is partial has the skill (the
roles' main work is in X), only for less time (years_short). Its credit is the share held, months over months asked
(years_share: 5 of 10 years is 0.5, 9 of 10 is 0.9), in place of the flat 0.5; its verdict stays partial. Not met
(no role's main work is in X) counts 0 and caps as any core requirement does.

The core must-haves cap. A posting that lists every real requirement as preferred ("What you bring")
has only generic must-haves (a degree, years), and its central skill is a core nice-to-have: then the
core nice-to-haves cap, so missing that skill still costs what it should. Beside a core must-have, a core
nice-to-have doesn't cap: the posting said which central skill it requires (see cappers).

A quote that can't be found in the profile never counts as evidence: it is dropped
and flagged, with the quote. The verdict stands on the quotes that were found; only
when none are left (or a met or partial verdict came with no quote) is it treated as
hallucinated and downgraded one level. One paraphrased quote beside real ones
("Built a LangGraph system" for the profile's "... a LangGraph system") so no longer
costs a requirement the real ones show. Entries that only echo the requirement or
note an absence are set aside (and flagged) first, since they claim nothing about
the candidate. The core cap follows the model's own verdict, not the downgraded one:
a quote that is only slightly off (small models paraphrase) costs that requirement's
credit, but doesn't cap a candidate who has the job's central skill.

"N+ years of X" requirements are computed in code from role durations; see years.py.
"""

import random
import re
from collections.abc import Mapping

from .backends import Backend
from .blind import Role
from .evidence import _norm, quote_in_profile
from .prompts import SCORE_SYSTEM as SCORE_SYSTEM  # the prompts live in prompts.py; still importable from here
from .prompts import request_blocks, resolve
from .schema import CandidateAssessment, CandidateResult, JobSpec, RequirementAssessment, ScoredRequirement
from .years import assess_years, min_years, short_of_years, years_share

WEIGHTS = {"must_have": 3.0, "nice_to_have": 1.0}
CREDIT = {"met": 1.0, "partial": 0.5, "not_met": 0.0}
CORE_CAP = {"not_met": 40.0, "partial": 65.0}  # where a core requirement with this verdict caps the score
ABOVE_CAP = {"not_met": 0.0, "partial": 0.25}  # the share of the score above the cap that's kept
DOWNGRADE = {"met": "partial", "partial": "not_met", "not_met": "not_met"}


_ABSENCE = re.compile(r"\b(?:is|are)\s+not\s+(?:mentioned|listed|shown|stated|present|found)\b"
                      r"|\bno\s+(?:mention|evidence)\s+of\b", re.I)


def is_non_quote(entry: str, requirement: str) -> bool:
    """An evidence entry that doesn't claim anything about the candidate: the requirement's own
    wording echoed back ("Practical experience using LLM APIs"), or a note that something is
    missing ("Splunk is not mentioned"). Small models put these in `evidence` despite the rules.
    They are set aside, not treated as hallucinated quotes. Only called on entries that failed
    quote_in_profile, so a real quote that happens to share the requirement's words still counts."""
    norm = _norm(entry)
    return bool(norm) and (norm in _norm(requirement) or bool(_ABSENCE.search(entry)))


def shuffle_requirements(job: JobSpec, seed: int) -> JobSpec:
    """The same job with its requirements in a seeded random order. Scoring looks requirements
    up by id, so only the model's input changes: a cheap way to measure its sensitivity."""
    requirements = list(job.requirements)
    random.Random(seed).shuffle(requirements)
    return job.model_copy(update={"requirements": requirements})


def build_prompt(job: JobSpec, profile: str, prompts: Mapping[str, str] | None = None) -> list[dict]:
    reqs = "\n".join(f"- id={r.id} [{r.kind}]: {r.description}" for r in job.requirements)
    return request_blocks(resolve(prompts)["score_request"], "profile", title=job.title, requirements=reqs,
                          profile=profile)


def cappers(requirements: list[ScoredRequirement]) -> list[ScoredRequirement]:
    """The requirements whose verdict can cap the score: the core must-haves, or with none the core
    nice-to-haves (see the module docstring)."""
    core = [r for r in requirements if r.core]
    return [r for r in core if r.kind == "must_have"] or core


def credit_of(requirement: ScoredRequirement) -> float:
    """CREDIT for the verdict, or for a years line that is partial the share of the years held."""
    if requirement.verdict == "partial":
        share = getattr(requirement, "years_share", None)
        if share is None:
            share = years_share(getattr(requirement, "reasoning", ""))
        if share is not None and share < 1:  # 1: the years were met, so the verdict came from something else
            return share
    return CREDIT[requirement.verdict]


def score_of(requirements: list[ScoredRequirement], judged: Mapping[str, str] | None = None
             ) -> tuple[float, list[str]]:
    """The score of judged requirements, and a flag per core cap applied: the weighted share of credit, then
    the caps. Each requirement's verdict is the one after the quote check; `judged` holds the model's own
    verdict by requirement id for the caps (an id it lacks uses the requirement's verdict). Also how a stored
    result's score is recomputed from its verdicts, with no model call, after a change to this math."""
    judged = judged or {}
    total = sum(WEIGHTS[r.kind] for r in requirements)
    earned = sum(WEIGHTS[r.kind] * credit_of(r) for r in requirements)
    score = round(100 * earned / total, 1) if total else 0.0
    flags = []
    for r in cappers(requirements):
        verdict = judged.get(r.requirement_id, r.verdict)
        cap = CORE_CAP.get(verdict)
        if verdict == "partial" and (getattr(r, "years_short", False)
                                     or short_of_years(verdict, getattr(r, "reasoning", ""))):
            cap = None
        if cap is not None and score > cap:
            capped = round(cap + (score - cap) * ABOVE_CAP[verdict], 1)
            flags.append(f"core requirement '{r.requirement_id}' {verdict.replace('_', ' ')}: "
                         f"score capped at {capped:g} (was {score})")
            score = capped
    return score, flags


def finalize(candidate_id: str, source_file: str, job: JobSpec, profile: str,
             assessment: CandidateAssessment) -> CandidateResult:
    """Turn the model's judgments into a verified, scored result."""
    by_id: dict[str, RequirementAssessment] = {}
    for a in assessment.assessments:
        by_id.setdefault(a.requirement_id, a)  # keep the first if the model repeats an id

    flags, scored, judged = [], [], {}  # judged: the model's own verdicts, for the core cap
    for req in job.requirements:
        a = by_id.get(req.id)
        if a is None:
            flags.append(f"no assessment returned for '{req.id}' (scored as not_met)")
            a = RequirementAssessment(requirement_id=req.id, verdict="not_met", evidence=[],
                                      reasoning="No assessment returned by the model.")
        ignored = [q for q in a.evidence
                   if not quote_in_profile(q, profile) and is_non_quote(q, req.description)]
        if ignored:
            a = a.model_copy(update={"evidence": [q for q in a.evidence if q not in ignored]})
            flags.append(f"'{req.id}': ignored {len(ignored)} evidence entr{'y' if len(ignored) == 1 else 'ies'} "
                         f"that quote the requirement or note an absence, not the profile")
        unverified = [q for q in a.evidence if not quote_in_profile(q, profile)]
        found = [q for q in a.evidence if q not in unverified]
        verdict = judged[req.id] = a.verdict
        missing = "no quote given" if not unverified else "; ".join(
            f"“{q[:80]}{'…' if len(q) > 80 else ''}”" for q in unverified)
        downgraded = verdict != "not_met" and not found
        if downgraded:
            verdict = DOWNGRADE[verdict]
            flags.append(f"'{req.id}': evidence not found in profile ({missing}); downgraded {a.verdict} -> {verdict}")
        elif unverified and verdict != "not_met":
            flags.append(f"'{req.id}': evidence not found in profile ({missing}); dropped, {verdict} kept on "
                         f"{len(found)} quote{'' if len(found) == 1 else 's'} found")
        verified = (bool(found) or not unverified) and not downgraded
        tier = a.tier if verdict != "met" else None  # a met requirement is no gap; only a soft one says what covers it
        scored.append(ScoredRequirement(**{**a.model_dump(), "verdict": verdict, "tier": tier,
                                           "covered_by": a.covered_by.strip() if tier == "soft" else ""},
                                        kind=req.kind, core=req.core, evidence_verified=verified,
                                        years_short=min_years(req.description) is not None
                                        and short_of_years(a.verdict, a.reasoning),
                                        years_share=years_share(a.reasoning) if a.verdict == "partial"
                                        and min_years(req.description) is not None else None,
                                        unverified_quotes=unverified, ignored_evidence=ignored))

    musts = [r for r in scored if r.kind == "must_have"]
    unmet = [r.requirement_id for r in musts if r.verdict == "not_met"]
    if unmet:
        flags.append(f"missing must-have: {', '.join(unmet)}")
    score, capped = score_of(scored, judged)
    flags += capped
    return CandidateResult(
        candidate_id=candidate_id,
        source_file=source_file,
        score=score,
        must_haves_met=sum(1 for r in musts if r.verdict == "met"),
        must_haves_total=len(musts),
        requirements=scored,
        summary=assessment.summary,
        flags=flags,
    )


def score_candidate(candidate_id: str, source_file: str, job: JobSpec, profile: str,
                    backend: Backend, roles: list[Role] | None = None,
                    prompts: Mapping[str, str] | None = None) -> CandidateResult:
    """With `roles` (the profile's roles), "N+ years of X" verdicts are computed in code.
    prompts: {name: text} in place of the defaults (see prompts.py)."""
    prompts = resolve(prompts)
    assessment = backend.structured(prompts["score_system"], build_prompt(job, profile, prompts), CandidateAssessment)
    if roles is not None:
        years = {r.id: (r, n) for r in job.requirements if (n := min_years(r.description)) is not None}
        computed = [assess_years(r, n, roles, backend, prompts) for r, n in years.values()]
        assessment.assessments = [a for a in assessment.assessments if a.requirement_id not in years] + computed
    return finalize(candidate_id, source_file, job, profile, assessment)
