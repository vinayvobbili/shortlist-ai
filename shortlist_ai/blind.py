"""Stage 2: build a blind candidate profile for scoring.

The scorer never sees the original resume, only this profile, which is rendered
from the extracted fields with identity signals removed:

  removed    name, email, phone, links, home location, job locations,
             school names, graduation years, calendar dates
  rewritten  dates -> durations ("4 yrs 2 mos"), so experience length stays
             visible but age can't be inferred from when someone graduated or
             started working; gendered pronouns and honorifics -> neutral;
             the candidate's name and contact details scrubbed from free text
  kept       job titles, companies, highlights, skills, certifications,
             degree types and subjects, spoken languages

This reduces the signals a model could discriminate on; it does not eliminate
them (writing style, company names and activities can still carry signal).
`shortlist fairness` tests how well it holds up.
"""

import re
from dataclasses import dataclass
from datetime import date

from .schema import Resume

_EMAIL = re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.-]+\b")
# Bare domains only for profile hosts: a generic "word.net" rule would mangle skills
# like ASP.NET. The resume's own link URLs are also removed verbatim in blind_profile.
_URL = re.compile(r"\b(?:https?://|www\.)\S+|\b(?:linkedin|github|gitlab|twitter|x|medium|behance|dribbble)"
                  r"\.com(?:/\S*)?", re.I)
# It may open with a bracketed code, "(212) 555-0142" or "+(44) 20 ...", whose "(" is masked with the rest.
_PHONE = re.compile(r"(?:\+?\(\+?\d+\)|\+?\d)[\d\s().-]{7,}\d")
_SERIES = re.compile(r"\d{3,4}-\d{1,3}")  # a standard's number in its series: "800-53", "1800-35", "140-3"
# A span of years, "2019-2021" or "2015 - 2019", or with months and a spaced dash, "2019-06 - 2021-08". No more digits
# may be joined to it: "2019-2021-4455" is not one.
_YEAR, _MONTH = r"((?:19|20)\d\d)", r"(?:0[1-9]|1[0-2])"
_MONTH_YEAR = rf"(?:{_MONTH}[.-])?{_YEAR}(?:[.-]{_MONTH})?"
_YEAR_SPAN = re.compile(rf"(?:{_YEAR}\s*-\s*{_YEAR}|{_MONTH_YEAR}\s+-\s+{_MONTH_YEAR})(?![.-]?\d|\s*-\s*\d)")
_PHONE_CUE = re.compile(r"\b(?:tel|telephone|phone|mobile|cell|fax|call|whatsapp)\b[\s:.#]*$", re.I)
# A word that can be a title, with the word after it. Whether it is one is decided in _honorific: "MS" is also a
# degree, "miss" a verb, "MX" a mail record.
_HONORIFIC = re.compile(r"\b(mr|mrs|ms|miss|mx|sir|madam)\b(\.?)(?=[^\S\n]+(\[candidate\]|[^\W\d_]+))", re.I)
# Words that follow a period-less "Ms" in a degree or a product name, not in a person's.
_NOT_A_NAME = frozenset("""Access Azure Business Computer Cyber Cybersecurity Data Degree Dynamics Engineering Excel
    Exchange In Information Of Office Outlook PowerPoint Program Project Science SharePoint SQL Teams Visio Windows
    Word""".split())
# Letters after a name ("Dana Acme, MS"): not part of it, so they must not be replaced throughout the text.
_CREDENTIALS = frozenset("BA BS CISA CISM CISSP CPA Eng II III IV Jr MA MBA MD MEng MS MSc PE Ph PhD PMP RN Sc Sr"
                         .split())
_PRONOUNS = {
    "he": "they", "she": "they", "him": "them", "his": "their", "her": "their",
    "hers": "theirs", "himself": "themselves", "herself": "themselves",
}
_PRONOUN = re.compile(r"\b(" + "|".join(_PRONOUNS) + r")\b", re.I)


def _name_tokens(full_name: str) -> set[str]:
    name, *suffixes = full_name.split(",")
    words = re.split(r"[\s.]+", name)
    words += [w for part in suffixes for w in re.split(r"[\s.]+", part) if w not in _CREDENTIALS]
    return {w for w in words if len(w) > 1}


def _line_around(m: re.Match) -> tuple[str, str]:
    """The match's line: what comes before the match, and the whole line."""
    start = m.string.rfind("\n", 0, m.start()) + 1
    end = m.string.find("\n", m.end())
    return m.string[start:m.start()], m.string[start:None if end < 0 else end]


def _honorific(m: re.Match, names: set[str]) -> str:
    """"" when the match is a title before a name, else the match as it was."""
    title, dot, after = m.group(1), m.group(2), m.group(3)
    if not (after == "[candidate]" or after[0].isupper()) or (title.islower() and not dot):
        remove = False
    elif after == "[candidate]" or after.lower() in names:
        remove = True
    elif title.lower() in ("miss", "sir", "madam"):  # ordinary words too: only before the candidate's own name
        remove = False
    elif title in ("Mr", "Mrs", "Ms", "Mx"):
        remove = bool(dot) or after not in _NOT_A_NAME
    elif title in ("MR", "MRS", "MX"):
        remove = bool(dot)
    else:  # "MS." heading a line in capitals ("MS. RIVERA"); anywhere else it is the degree
        remove = title == "MS" and bool(dot) and after.isupper() and not _line_around(m)[0].strip(" -*•\t")
    return "" if remove else m.group(0)


def _phone(m: re.Match) -> str:
    """"[phone]", unless the digits are standards numbers written side by side ("800-53 800-171", "140-2 140-3"):
    every word of them a series number, which no phone number is written as. Or they open with years in order
    ("2019-2021") that no word introduces as a phone number: those stay, and what follows them is looked at again."""
    found = m.group(0)
    if all(_SERIES.fullmatch(w.strip("()")) for w in found.strip("()").split()):
        return found
    span = _YEAR_SPAN.match(found)
    if span and not _PHONE_CUE.search(m.string[:m.start()]):
        first, last = (int(year) for year in span.groups() if year)
        if first <= last:
            return span.group(0) + _PHONE.sub(_phone, found[span.end():])
    return "[phone]"


def _pronoun(m: re.Match) -> str:
    word = m.group(1)
    if word.isupper():
        line = _line_around(m)[1]
        # In capitals among ordinary text it is an acronym (HIS, SHE, HIM), unless the whole line is capitals.
        if any(c.islower() for c in line) or len(line.split()) < 3:
            return word
    repl = _PRONOUNS[word.lower()]
    return repl.capitalize() if word[0].isupper() else repl


def scrub(text: str, name_tokens: set[str]) -> str:
    text = _EMAIL.sub("[email]", text)
    text = _URL.sub("[link]", text)
    text = _PHONE.sub(_phone, text)
    names = {t.lower() for t in name_tokens}
    text = _HONORIFIC.sub(lambda m: _honorific(m, names), text)
    text = _PRONOUN.sub(_pronoun, text)
    for token in name_tokens:
        text = re.sub(rf"\b{re.escape(token)}\b", "[candidate]", text, flags=re.I)
    return re.sub(r"[ \t]{2,}", " ", text).strip()


def _parse_ym(value: str | None) -> tuple[int, int] | None:
    if not value:
        return None
    m = re.fullmatch(r"(\d{4})(?:-(\d{1,2}))?", value.strip())
    if not m:
        return None
    return int(m.group(1)), int(m.group(2) or 1)


def months_between(start: str | None, end: str | None, today: date | None = None) -> int | None:
    begin = _parse_ym(start)
    if begin is None:
        return None
    today = today or date.today()
    finish = _parse_ym(end) or (today.year, today.month)
    return max(0, (finish[0] - begin[0]) * 12 + finish[1] - begin[1])


def format_duration(months: int | None) -> str:
    if months is None:
        return "duration unknown"
    years, rem = divmod(months, 12)
    parts = ([f"{years} yr{'s' if years != 1 else ''}"] if years else []) + \
            ([f"{rem} mo{'s' if rem != 1 else ''}"] if rem else [])
    return " ".join(parts) or "under 1 mo"


def total_experience_months(resume: Resume, today: date | None = None) -> int:
    """Union of job date ranges, so overlapping roles aren't double-counted."""
    spans = []
    for job in resume.experience:
        begin = _parse_ym(job.start_date)
        if begin is None:
            continue
        t = today or date.today()
        finish = _parse_ym(job.end_date) or (t.year, t.month)
        spans.append((begin[0] * 12 + begin[1], finish[0] * 12 + finish[1]))
    total, current_end = 0, None
    for s, e in sorted(spans):
        if current_end is None or s > current_end:
            total += e - s
            current_end = e
        elif e > current_end:
            total += e - current_end
            current_end = e
    return total


def _cleaner(resume: Resume):
    name_tokens = _name_tokens(resume.full_name)
    # Also scrub exact contact values in case the regexes miss an unusual format.
    literals = [v for v in (resume.email, resume.phone, *[link.url for link in resume.links]) if v]

    def clean(text: str) -> str:
        for lit in literals:
            text = text.replace(lit, "[redacted]")
        return scrub(text, name_tokens)
    return clean


def scrub_context(text: str, full_name: str = "") -> str:
    """Extra facts given beside the resume (see pipeline.with_context), cleaned as the profile's free text is:
    contact details, links and gendered words removed, and the candidate's name (when given) replaced. Running
    it twice changes nothing more, so a caller can show exactly what the scorer will read."""
    tokens = _name_tokens(full_name)
    return "\n".join(scrub(line, tokens) for line in text.strip().splitlines())


@dataclass
class Role:
    """One job as the blind profile shows it."""
    heading: str                    # "Data Engineer at Litware"
    line: str                       # heading plus duration, exactly as in the profile
    highlights: list[str]
    span: tuple[int, int] | None    # [start, end) in months; None when the start date is unknown


def blind_roles(resume: Resume, today: date | None = None) -> list[Role]:
    clean, roles = _cleaner(resume), []
    t = today or date.today()
    for job in resume.experience:
        status = "current role" if job.is_current else "past role"
        months = months_between(job.start_date, job.end_date, t)
        heading = f"{clean(job.title)} at {clean(job.company)}"
        begin = _parse_ym(job.start_date)
        span = None if begin is None or months is None else (begin[0] * 12 + begin[1],
                                                              begin[0] * 12 + begin[1] + months)
        roles.append(Role(heading, f"{heading} ({format_duration(months)}, {status})",
                          [clean(h) for h in job.highlights], span))
    return roles


def blind_profile(resume: Resume, today: date | None = None) -> str:
    clean = _cleaner(resume)
    lines = ["CANDIDATE PROFILE"]
    if resume.summary:
        lines += ["", "Summary:", clean(resume.summary)]

    lines += ["", f"Experience (total {format_duration(total_experience_months(resume, today))}):"]
    if not resume.experience:
        lines.append("- none listed")
    for role in blind_roles(resume, today):
        lines.append(f"- {role.line}")
        lines += [f"  * {h}" for h in role.highlights]

    lines += ["", "Education:"]
    if not resume.education:
        lines.append("- none listed")
    for edu in resume.education:
        credential = " ".join(x for x in (edu.degree, edu.field_of_study) if x) or "credential"
        lines.append(f"- {clean(credential)}")

    for label, items in (("Skills", resume.skills), ("Certifications", resume.certifications),
                         ("Spoken languages", resume.languages)):
        if items:
            lines += ["", f"{label}: " + ", ".join(clean(i) for i in items)]
    return "\n".join(lines)
