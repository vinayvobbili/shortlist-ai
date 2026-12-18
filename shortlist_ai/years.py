""""N+ years of X" requirements, computed in code.

On shuffled runs the scorer often dropped the field from these requirements and counted every year
of a career: a mechanical engineer's 16 years met "3+ years of data engineering". So the model gets
a narrower question instead. It sees each role's title and work, without durations, and says
whether the role's main work is in the named field, only touches it, or is unrelated. A yes/no
version of that question counted roles that only touch the field (a platform engineer as security
engineering), so only "main" roles count. Code adds up their durations (overlaps counted once) and
compares the total with N: at least N is met, some is partial, none is not_met.

A "main" label has to be backed by a line of that role's own listed work, quoted verbatim and checked
in code. Without one the role counts as only touching the field: labels alone counted incident
response roles as years of "security assessments or threat modeling", with the role headings as the
only evidence.
"""

import re
from collections.abc import Mapping

from .backends import Backend
from .blind import Role, format_duration
from .evidence import quote_in_profile
from .prompts import YEARS_SYSTEM, request_blocks, resolve
from .schema import Requirement, RequirementAssessment, RoleRelevance

_YEARS = re.compile(r"\b(\d+(?:\.\d+)?)\s*(?:\+|or more)?\s*(?:(?:-|–|to)\s*\d+\s*)?(?:years?|yrs?)\b", re.I)

ROLES_SYSTEM = YEARS_SYSTEM  # the prompts live in prompts.py; still importable from here by its old name

# How assess_years words a verdict it added up, so a stored result from before `years_share` still says so.
_ADDED_UP = re.compile(r"^(?:under 1 mo|(?:(?P<yrs>\d+) yrs?)? ?(?:(?P<mos>\d+) mos?)?) in .+? across "
                       r"\d+ roles?; (?P<asked>\d+(?:\.\d+)?)\+ years required\.", re.S)


def short_of_years(verdict: str, reasoning: str) -> bool:
    """Whether a verdict is partial only because the years added up in code fall short: the roles' main work is
    in the field asked for, for less time than asked."""
    return verdict == "partial" and bool(_ADDED_UP.match(reasoning or ""))


def years_share(reasoning: str) -> float | None:
    """The share of the years asked for that were added up (0 to 1), from assess_years' reasoning; None when it
    isn't one, or says no time at all only because a role's dates are unknown."""
    if not (m := _ADDED_UP.match(reasoning or "")):
        return None
    months, asked = 12 * int(m["yrs"] or 0) + int(m["mos"] or 0), round(float(m["asked"]) * 12)
    if not asked or (not months and "Duration unknown for:" in reasoning):
        return None
    return min(months / asked, 1.0)


def min_years(description: str) -> float | None:
    """The N in "N+ years of X" (the lower bound of a range), or None if there's no year count."""
    m = _YEARS.search(description)
    return float(m.group(1)) if m else None


def roles_prompt(requirement: Requirement, roles: list[Role],
                 prompts: Mapping[str, str] | None = None) -> list[dict]:
    listing = "\n".join(f"{i}. {r.heading}" + "".join(f"\n   * {h}" for h in r.highlights)
                        for i, r in enumerate(roles, 1))
    return request_blocks(resolve(prompts)["years_request"], "roles", requirement=requirement.description,
                          roles=listing)


def role_text(role: Role) -> str:
    """What a "main" quote must come from: the role's listed work, or its heading when it lists none."""
    return "\n".join(role.highlights) or role.heading


def _union_months(spans: list[tuple[int, int]]) -> int:
    total, end = 0, None
    for s, e in sorted(spans):
        if end is None or s > end:
            total, end = total + e - s, e
        elif e > end:
            total, end = total + e - end, e
    return total


def assess_years(requirement: Requirement, years: float, roles: list[Role],
                 backend: Backend, prompts: Mapping[str, str] | None = None) -> RequirementAssessment:
    """prompts: {name: text} in place of the defaults (see prompts.py); uses years_system and years_request."""
    def result(verdict, evidence, reasoning):
        return RequirementAssessment(requirement_id=requirement.id, verdict=verdict, evidence=evidence,
                                     reasoning=reasoning)

    prompts = resolve(prompts)
    if not roles:
        return result("not_met", [], "No roles listed.")
    judged = backend.structured(prompts["years_system"], roles_prompt(requirement, roles, prompts), RoleRelevance)

    def numbered(fit):
        picked = {j.role for j in judged.roles if j.fit == fit and 1 <= j.role <= len(roles)}
        return [roles[i - 1] for i in sorted(picked)]

    quotes: dict[int, list[str]] = {}  # main roles backed by a quote from their own work
    for j in judged.roles:
        if j.fit == "main" and 1 <= j.role <= len(roles):
            own = role_text(roles[j.role - 1])
            for q in j.evidence:
                if quote_in_profile(q, own) and q not in quotes.setdefault(j.role, []):
                    quotes[j.role].append(q)
    relevant = [roles[i - 1] for i in sorted(i for i, qs in quotes.items() if qs)]
    unbacked = [r.heading for r in numbered("main") if r not in relevant]
    touching = [r.heading for r in numbered("touches") if r not in relevant and r.heading not in unbacked]
    aside = f" Touch the field but don't count: {', '.join(touching)}." if touching else ""
    if unbacked:
        aside += f" Called main work without a line of its work showing it, so not counted: {', '.join(unbacked)}."
    if not relevant:
        return result("not_met", [], f"No role's main work is in {judged.field}.{aside}")

    months = _union_months([r.span for r in relevant if r.span])
    unknown = [r.heading for r in relevant if not r.span]
    verdict = "met" if months >= round(years * 12) else "partial"
    reasoning = (f"{format_duration(months)} in {judged.field} across {len(relevant)} "
                 f"role{'s' if len(relevant) != 1 else ''}; {years:g}+ years required.{aside}")
    if unknown:
        reasoning += f" Duration unknown for: {', '.join(unknown)}."
    return result(verdict, [q for r in relevant for q in quotes[roles.index(r) + 1]], reasoning)
