"""Render a ranking as a reviewer-facing markdown report or JSON."""

import json

from .pipeline import JobMatches, OrderStability, Ranking

VERDICT_MARK = {"met": "✅ met", "partial": "🟡 partial", "not_met": "❌ not met"}

DISCLAIMER = (
    "> **Decision support, not a decision.** Scores are computed from per-requirement "
    "judgments made by an LLM on anonymized profiles. Check the evidence before acting "
    "on any result, and never reject a candidate on the score alone."
)


def _evidence_table(result) -> list[str]:
    out = ["| Requirement | Verdict | Evidence |", "|---|---|---|"]
    for req in result.requirements:
        missing = set(req.unverified_quotes)
        evidence = "<br>".join(f"“{q}”" + (" ⚠️ not found in profile" if q in missing else "")
                               for q in req.evidence) or "—"
        core = " ★ core" if req.core else ""
        out.append(f"| `{req.requirement_id}`{core} | {VERDICT_MARK[req.verdict]} | {evidence} |")
    return out


def to_markdown(ranking: Ranking, top: int, backend_desc: str) -> str:
    job = ranking.job
    out = [f"# Shortlist: {job.title}", "", DISCLAIMER, "",
           f"Scored by `{backend_desc}` · {len(ranking.results)} assessed"
           + (f" · {len(ranking.not_assessed)} below prefilter cut" if ranking.not_assessed else "")
           + (f" · {len(ranking.errors)} failed" if ranking.errors else ""), ""]

    out += ["## Requirements", "", "| id | type | requirement |", "|---|---|---|"]
    out += [f"| `{r.id}` | {r.kind.replace('_', '-')}{' ★ core' if r.core else ''} | {r.description} |"
            for r in job.requirements]

    out += ["", "## Ranking", "", "| # | Candidate | Score | Must-haves | Flags |", "|---|---|---|---|---|"]
    for i, r in enumerate(ranking.results, 1):
        flags = "⚠️ " + str(len(r.flags)) if r.flags else ""
        out.append(f"| {i} | {r.candidate_id} | {r.score:.0f} | {r.must_haves_met}/{r.must_haves_total} | {flags} |")

    for i, r in enumerate(ranking.results[:top], 1):
        out += ["", f"## {i}. {r.candidate_id} — {r.score:.0f}/100", "", f"_{r.summary}_", ""]
        out += _evidence_table(r)
        if r.flags:
            out += ["", "**Review flags:**"] + [f"- {f}" for f in r.flags]

    if ranking.not_assessed:
        out += ["", "## Not assessed (below keyword prefilter cut)", "",
                "These were not scored, not rejected. Raise `--prefilter-k` to include them.", "",
                ", ".join(ranking.not_assessed)]
    if ranking.errors:
        out += ["", "## Failed to process", ""] + [f"- **{cid}**: {err}" for cid, err in ranking.errors.items()]
    return "\n".join(out) + "\n"


def to_json(ranking: Ranking) -> str:
    return json.dumps({
        "job": ranking.job.model_dump(),
        "results": [r.model_dump() for r in ranking.results],
        "not_assessed": ranking.not_assessed,
        "errors": ranking.errors,
    }, indent=2, ensure_ascii=False)


def jobs_to_markdown(matches: JobMatches, top: int, backend_desc: str) -> str:
    out = [f"# Job matches: {matches.resume_file}", "",
           "> Fit is judged per requirement from what the resume says. A gap can mean the experience "
           "is missing from the resume rather than from you: if you have it, say so in the resume.", "",
           f"Scored by `{backend_desc}` · {len(matches.matches)} jobs"
           + (f" · {len(matches.errors)} failed" if matches.errors else ""), ""]
    if matches.flags:
        out += ["**Notes about the resume:**"] + [f"- {f}" for f in matches.flags] + [""]

    out += ["## Ranking", "", "| # | Job | Fit | Must-haves | Gaps (must-haves not fully met) |",
            "|---|---|---|---|---|"]
    for i, m in enumerate(matches.matches, 1):
        r = m.result
        out.append(f"| {i} | {m.job.title} (`{m.job_id}`) | {r.score:.0f} | {r.must_haves_met}/{r.must_haves_total} | "
                   f"{'; '.join(m.gaps) or '—'} |")

    for i, m in enumerate(matches.matches[:top], 1):
        out += ["", f"## {i}. {m.job.title} — {m.result.score:.0f}/100", "", f"_{m.result.summary}_", ""]
        out += _evidence_table(m.result)
    if matches.errors:
        out += ["", "## Failed to process", ""] + [f"- **{j}**: {err}" for j, err in matches.errors.items()]
    return "\n".join(out) + "\n"


def jobs_to_json(matches: JobMatches, backend=None) -> str:
    """With a backend that counts tokens, "usage" says what this run's calls used (all zero when the cache answered),
    so a caller can keep its own spend ledger."""
    usage = getattr(backend, "usage", None)
    used = {} if usage is None else {"usage": {
        "model": backend.model, "calls": usage.calls, "input_tokens": usage.input_tokens,
        "output_tokens": usage.output_tokens, "cache_write_tokens": usage.cache_write_tokens,
        "cache_read_tokens": usage.cache_read_tokens}}
    return json.dumps({
        "resume": matches.resume_file,
        "flags": matches.flags,
        "matches": [{"job_id": m.job_id, "job": m.job.model_dump(), "gaps": m.gaps, **m.result.model_dump()}
                    for m in matches.matches],
        "errors": matches.errors,
        **used,
    }, indent=2, ensure_ascii=False)


SHORT_MARK = {"met": "✅", "partial": "🟡", "not_met": "❌"}


def stability_to_markdown(st: OrderStability, backend_desc: str) -> str:
    """Which verdicts behind a score hold across requirement orders, and why the others move."""
    scores = [r.score for r in st.results]
    out = [f"# Order stability: {st.resume_name} for {st.job.title}", "",
           f"Scored by `{backend_desc}` with the requirements in {len(scores)} orders (order 1 as written). "
           "Scoring ignores the order, so anything that changes is the model reacting to a detail that "
           "shouldn't matter. Treat the score as a range.", "",
           f"**Score: {min(scores):.0f}–{max(scores):.0f}** (median {sorted(scores)[len(scores) // 2]:.0f}). "
           "By order: " + ", ".join(f"{s:.0f}" for s in scores) + ".", "",
           "## Verdicts by order", "",
           "⚠️ marks a verdict downgraded because a quote wasn't found in the profile.", "",
           "| Requirement | Type | " + " | ".join(str(i + 1) for i in range(len(scores))) + " |",
           "|---|---|" + "---|" * len(scores)]
    by_id = [{r.requirement_id: r for r in res.requirements} for res in st.results]
    varying = []
    for req in st.job.requirements:
        cells = [by_id[i][req.id] for i in range(len(scores))]
        marks = [SHORT_MARK[c.verdict] + ("" if c.evidence_verified else "⚠️") for c in cells]
        out.append(f"| `{req.id}` | {req.kind.replace('_', '-')} | " + " | ".join(marks) + " |")
        if len({(c.verdict, c.evidence_verified) for c in cells}) > 1:
            varying.append((req, cells))
    if not varying:
        out += ["", "Every verdict was the same in every order."]
        return "\n".join(out) + "\n"
    out += ["", "## What changed", ""]
    for req, cells in varying:
        out += [f"### `{req.id}`: {req.description}", ""]
        seen = {}
        for i, c in enumerate(cells):
            seen.setdefault((c.verdict, c.evidence_verified), []).append(i)
        for (verdict, verified), idx in seen.items():
            c = cells[idx[0]]
            label = VERDICT_MARK[verdict] + ("" if verified else " ⚠️ (downgraded: quote not found)")
            quotes = "; ".join(f"“{q}”" for q in c.evidence) or "no quotes"
            orders = ", ".join(str(i + 1) for i in idx)
            out.append(f"- **{label}** in order{'s' if len(idx) > 1 else ''} {orders}. "
                       f"Evidence: {quotes}. Reasoning: {c.reasoning}")
        out.append("")
    return "\n".join(out).rstrip("\n") + "\n"
