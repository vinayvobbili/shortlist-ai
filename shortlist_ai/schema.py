"""Data models. The LLM-facing models double as structured-output schemas, so their
field descriptions are part of the prompt."""

from typing import Literal

from pydantic import BaseModel, Field

# ---------------------------------------------------------------------------
# Resumes
# ---------------------------------------------------------------------------


class Link(BaseModel):
    label: str = Field(description="e.g. LinkedIn, GitHub, Portfolio")
    url: str


class Experience(BaseModel):
    company: str
    title: str
    location: str | None
    start_date: str | None = Field(
        description="YYYY-MM, or YYYY alone if the resume gives only the year (never invent a month)")
    end_date: str | None = Field(description="Same format as start_date; null if this is the current role")
    is_current: bool
    highlights: list[str] = Field(description="Achievements/responsibilities, one per bullet, original wording")


class Education(BaseModel):
    institution: str
    degree: str | None = Field(
        description="Degree or credential type only, as written (e.g. 'B.A.', 'MBA', 'Diploma'); "
                    "the subject goes in field_of_study")
    field_of_study: str | None = Field(description="Subject/major, abbreviations written out in full")
    graduation_year: int | None


class Resume(BaseModel):
    full_name: str
    email: str | None
    phone: str | None
    location: str | None
    links: list[Link]
    summary: str | None = Field(description="The candidate's own summary/objective, if present")
    experience: list[Experience] = Field(description="Most recent first")
    education: list[Education]
    skills: list[str] = Field(
        description="Deduplicated, canonical names (e.g. 'JavaScript' not 'JS'). Include tools and "
                    "technologies named in job descriptions, not only the skills section. "
                    "Do not repeat certifications here.")
    certifications: list[str] = Field(description="Certification names as written in the resume")
    languages: list[str] = Field(description="Spoken language names only, without proficiency levels")


# ---------------------------------------------------------------------------
# Job descriptions
# ---------------------------------------------------------------------------


class Requirement(BaseModel):
    id: str = Field(description="Short snake_case identifier, e.g. 'python' or 'gcp_data_pipelines'")
    description: str = Field(description="One specific, checkable requirement in plain language")
    kind: Literal["must_have", "nice_to_have"] = Field(
        description="must_have only if the posting says required/must/minimum; otherwise nice_to_have")
    core: bool = Field(default=False, description=(
        "The role's central technical domain or skill: someone without it cannot do this job. "
        "At most three per posting; never a degree, years of experience or a soft skill"))


class JobSpec(BaseModel):
    title: str
    requirements: list[Requirement] = Field(
        description="Job-related qualifications only (skills, experience, certifications, domain "
                    "knowledge). Exclude perks, company boilerplate, and anything about age, gender, "
                    "nationality, health, family status, or other protected characteristics.")


# ---------------------------------------------------------------------------
# Scoring
# ---------------------------------------------------------------------------


class RequirementAssessment(BaseModel):
    requirement_id: str
    verdict: Literal["met", "partial", "not_met"]
    evidence: list[str] = Field(
        description="Verbatim quotes copied exactly from the candidate profile that support the "
                    "verdict. Empty if not_met. Never paraphrase.")
    reasoning: str = Field(description="One sentence explaining the verdict")
    tier: Literal["hard", "soft", "close"] | None = Field(default=None, description=(
        "For a partial or not_met requirement: how honestly the candidate could answer for it. "
        "hard: a specific hands-on tool, skill or credential the profile lacks, which years of experience "
        "cannot stand in for. "
        "soft: not stated outright, but the profile's years of experience, seniority, scale or adjacent work "
        "would cover it. "
        "close: nearly met; the profile shows it but not in the requirement's words or with strong enough evidence. "
        "Null for met"))
    covered_by: str = Field(default="", description=(
        "For soft: in a few words, what in the profile covers it (e.g. 'ten years running production platforms'). "
        "Empty for the other tiers"))


class CandidateAssessment(BaseModel):
    """What the LLM returns for one candidate. The numeric score is computed in code."""
    assessments: list[RequirementAssessment]
    summary: str = Field(description="Two sentences: main strengths and main gaps for this role")


class RoleJudgment(BaseModel):
    role: int = Field(description="The role's number as listed")
    fit: Literal["main", "touches", "no"] = Field(
        description="main: the role's main work is in the field. touches: it involves some of the field's "
                    "tasks, but its main work is something else. no: unrelated")
    reason: str = Field(description="A few words")
    evidence: list[str] = Field(default_factory=list, description=(
        "For main: one or two lines of this role's listed work, copied verbatim, that show work in the "
        "field. Empty for touches and no"))


class RoleRelevance(BaseModel):
    field: str = Field(description="The field the requirement asks for, in a few words")
    roles: list[RoleJudgment] = Field(description="One judgment per listed role")


class ScoredRequirement(RequirementAssessment):
    kind: Literal["must_have", "nice_to_have"]
    core: bool = False
    years_short: bool = Field(default=False, description="Partial only because the years added up in code fall short")
    years_share: float | None = Field(default=None, description="For a years_short requirement: months held over "
                                                                "months asked, its credit in the score")
    evidence_verified: bool = Field(description="The verdict stands on quotes found in the candidate profile (a quote "
                                                "that wasn't is in unverified_quotes and doesn't count); false when "
                                                "the verdict was downgraded for want of one")
    unverified_quotes: list[str] = Field(default_factory=list,
                                         description="Evidence quotes not found in the candidate profile")
    ignored_evidence: list[str] = Field(default_factory=list,
                                        description="Entries set aside as not quotes: the requirement's own "
                                                    "wording or a note that something is missing")


class CandidateResult(BaseModel):
    candidate_id: str
    source_file: str
    score: float = Field(description="0-100, weighted from requirement verdicts")
    must_haves_met: int
    must_haves_total: int
    requirements: list[ScoredRequirement]
    summary: str
    flags: list[str] = Field(default_factory=list)
