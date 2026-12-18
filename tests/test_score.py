from types import SimpleNamespace

from shortlist_ai.schema import CandidateAssessment, JobSpec, Requirement, RequirementAssessment
from shortlist_ai.score import SCORE_SYSTEM, finalize, quote_in_profile, score_of

PROFILE = """CANDIDATE PROFILE
- Senior Security Engineer at Northwind Health (4 yrs, current role)
  * Built SOAR playbooks in Python that cut triage time by 60%
Skills: Python, Splunk, JavaScript, Microsoft Sentinel
Certifications: GCIH, OSCP"""

JOB = JobSpec(title="IR Engineer", requirements=[
    Requirement(id="python", description="Python scripting", kind="must_have"),
    Requirement(id="siem", description="SIEM experience", kind="must_have"),
    Requirement(id="soar", description="SOAR playbooks", kind="nice_to_have"),
])


def a(rid, verdict, evidence=(), reasoning="r"):
    return RequirementAssessment(requirement_id=rid, verdict=verdict, evidence=list(evidence), reasoning=reasoning)


def test_quote_matching():
    assert quote_in_profile("built SOAR playbooks in Python", PROFILE)
    assert quote_in_profile("Built SOAR playbooks ... cut triage time by 60%", PROFILE)
    assert quote_in_profile("Skills:  python,   splunk", PROFILE)
    assert not quote_in_profile("Led a team of 12 engineers", PROFILE)
    assert not quote_in_profile("...", PROFILE)


def test_quote_matching_ignores_typography():
    # The resume prints "12×" and "2–3 days"; the model quotes "12x" and "2-3 days".
    profile = "Cut report builds 12× faster at Initech Labs, from 2–3 days to 4—6 hours"
    assert quote_in_profile("Cut report builds 12x faster at Initech Labs", profile)
    assert quote_in_profile("from 2-3 days to 4-6 hours", profile)
    assert quote_in_profile("Cut report builds 12× faster", "Cut report builds 12x faster")
    assert not quote_in_profile("Cut report builds 13x faster", profile)
    # A local model quoted "12×" as "12\x11x": the stray control character is dropped.
    assert quote_in_profile("Cut report builds 12\x11x faster", profile)


def test_rules_say_how_and_and_or_lists_are_met():
    # "reverse engineering and security analysis" got full credit from malware forensics alone.
    assert 'joins items with "and": met needs evidence for each item' in SCORE_SYSTEM
    assert 'joins items with "or": evidence for one item is enough' in SCORE_SYSTEM


def test_rules_check_location_and_work_authorization_as_facts_not_skills():
    # "Based in the United States" came back as a gap for a US resident: the scorer looked for it in the work history.
    rules = SCORE_SYSTEM.lower()
    for word in ("location", "work authorization", "based in", "sponsorship"):
        assert word in rules
    assert "facts to check" in rules and "not skills" in rules
    assert "never look for it in the work experience" in rules


def test_labeled_list_with_items_left_out():
    # The model often shortens a list line to the items it needs.
    assert quote_in_profile("Skills: Splunk", PROFILE)
    assert quote_in_profile("Skills: JavaScript, Splunk", PROFILE)
    assert quote_in_profile("skills: microsoft sentinel", PROFILE)
    assert quote_in_profile("Certifications: OSCP", PROFILE)
    assert not quote_in_profile("Skills: Kubernetes", PROFILE)  # not in the line
    assert not quote_in_profile("Skills: Java", PROFILE)  # whole items only, not "JavaScript"
    assert not quote_in_profile("Skills: Sentinel, Kubernetes", PROFILE)  # every item must be there
    assert not quote_in_profile("Certifications: Splunk", PROFILE)  # in a different line
    assert not quote_in_profile("Tools: Splunk", PROFILE)  # no such label


def test_score_is_weighted_in_code():
    result = finalize("c1", "c1.txt", JOB, PROFILE, CandidateAssessment(summary="s", assessments=[
        a("python", "met", ["Skills: Python"]),
        a("siem", "partial", ["Splunk"]),
        a("soar", "met", ["Built SOAR playbooks"]),
    ]))
    # (3*1 + 3*0.5 + 1*1) / 7
    assert result.score == round(100 * 5.5 / 7, 1)
    assert (result.must_haves_met, result.must_haves_total) == (1, 2)
    assert result.flags == []


def test_unverifiable_evidence_is_downgraded_and_flagged():
    result = finalize("c1", "c1.txt", JOB, PROFILE, CandidateAssessment(summary="s", assessments=[
        a("python", "met", ["10 years of Python at Google"]),   # hallucinated quote
        a("siem", "met", []),                                    # met with no evidence
        a("soar", "not_met"),
    ]))
    verdicts = {r.requirement_id: r.verdict for r in result.requirements}
    assert verdicts == {"python": "partial", "siem": "partial", "soar": "not_met"}
    assert not any(r.evidence_verified for r in result.requirements[:2])
    assert sum("evidence not found" in f for f in result.flags) == 2


def test_missing_assessment_scored_not_met():
    result = finalize("c1", "c1.txt", JOB, PROFILE, CandidateAssessment(summary="s", assessments=[
        a("python", "met", ["Python"]),
    ]))
    assert result.score == round(100 * 3 / 7, 1)
    assert any("no assessment returned for 'siem'" in f for f in result.flags)
    assert any("missing must-have: siem" in f for f in result.flags)


ZOOX_JOB = JobSpec(title="Detection Engineer", requirements=[
    Requirement(id="llm", description="Practical experience using LLM APIs (or highly advanced personal projects)",
                kind="must_have"),
    Requirement(id="splunk", kind="must_have",
                description="Deep hands-on expertise with Splunk (SPL, Enterprise Security) or ElasticSIEM"),
    Requirement(id="python", description="Python scripting", kind="nice_to_have"),
])


def test_echoed_requirement_and_absence_notes_are_set_aside_not_downgraded():
    # Real cases from a local-model run: correct verdicts with real quotes, plus entries that
    # restate the requirement or say what's missing. Those used to downgrade a correct "met".
    result = finalize("c1", "c1.txt", ZOOX_JOB, PROFILE, CandidateAssessment(summary="s", assessments=[
        a("llm", "met", ["Built SOAR playbooks in Python", "Practical experience using LLM APIs"]),
        a("splunk", "partial", ["Microsoft Sentinel", "ElasticSIEM is not mentioned"]),
        a("python", "met", ["Python"]),
    ]))
    by_id = {r.requirement_id: r for r in result.requirements}
    assert {k: r.verdict for k, r in by_id.items()} == {"llm": "met", "splunk": "partial", "python": "met"}
    assert all(r.evidence_verified for r in result.requirements)
    assert by_id["llm"].evidence == ["Built SOAR playbooks in Python"]
    assert by_id["llm"].ignored_evidence == ["Practical experience using LLM APIs"]
    assert by_id["splunk"].ignored_evidence == ["ElasticSIEM is not mentioned"]
    assert all(r.unverified_quotes == [] for r in result.requirements)
    assert sum("ignored 1 evidence entry" in f for f in result.flags) == 2
    assert not any("evidence not found" in f for f in result.flags)


def test_only_echoes_left_means_no_evidence():
    result = finalize("c1", "c1.txt", ZOOX_JOB, PROFILE, CandidateAssessment(summary="s", assessments=[
        a("llm", "met", ["Practical experience using LLM APIs"]),
        a("splunk", "not_met", ["Splunk is not mentioned", "ElasticSIEM is not mentioned"]),
        a("python", "met", ["Python"]),
    ]))
    by_id = {r.requirement_id: r for r in result.requirements}
    assert by_id["llm"].verdict == "partial" and not by_id["llm"].evidence_verified
    assert by_id["splunk"].verdict == "not_met" and by_id["splunk"].evidence == []
    assert any("ignored 2 evidence entries" in f for f in result.flags)


def test_a_quote_not_found_is_dropped_and_the_verdict_stands_on_the_rest():
    # Not in the profile, not the requirement's wording, not an absence note: it never counts, but a real quote
    # beside it still does, so the verdict isn't downgraded for it.
    result = finalize("c1", "c1.txt", ZOOX_JOB, PROFILE, CandidateAssessment(summary="s", assessments=[
        a("llm", "met", ["Built SOAR playbooks in Python", "Fine-tuned GPT-4 for alert triage"]),
        a("splunk", "not_met"),
        a("python", "met", ["Python"]),
    ]))
    llm = result.requirements[0]
    assert llm.verdict == "met" and llm.evidence_verified
    assert llm.unverified_quotes == ["Fine-tuned GPT-4 for alert triage"]  # the one that failed, not both
    assert ("'llm': evidence not found in profile (“Fine-tuned GPT-4 for alert triage”); dropped, met kept on "
            "1 quote found") in result.flags
    assert not any("downgraded" in f for f in result.flags)


def test_made_up_quotes_alone_are_still_downgraded():
    result = finalize("c1", "c1.txt", ZOOX_JOB, PROFILE, CandidateAssessment(summary="s", assessments=[
        a("llm", "met", ["Fine-tuned GPT-4 for alert triage", "Led a team of 12 engineers"]),
        a("splunk", "partial", ["Wrote 40 Splunk ES correlation searches"]),
        a("python", "not_met", ["Taught a Python bootcamp"]),
    ]))
    by_id = {r.requirement_id: r for r in result.requirements}
    assert {k: r.verdict for k, r in by_id.items()} == {"llm": "partial", "splunk": "not_met", "python": "not_met"}
    assert not any(r.evidence_verified for r in result.requirements)
    assert sum("downgraded" in f for f in result.flags) == 2
    assert not any("dropped" in f for f in result.flags)  # a not_met verdict loses nothing to a bad quote


def test_a_paraphrased_quote_beside_real_ones_keeps_a_must_have_met():
    # The model's own words for a real line ("Built a ..." where the profile has "... a LangGraph ..."), beside
    # quotes that are in the profile: the requirement stays met and isn't a gap.
    job = JobSpec(title="AI Engineer", requirements=[
        Requirement(id="llm_apis", kind="must_have",
                    description="Experience integrating LLM APIs and frameworks and vector or search stores"),
    ])
    profile = ("- Staff Engineer at Globex (3 yrs)\n"
               "  * Shipped a LangGraph multi-agent system that triages 500 tickets a day\n"
               "Skills: OpenAI API, Claude API, pgvector, OpenSearch")
    result = finalize("c1", "c1.txt", job, profile, CandidateAssessment(summary="s", assessments=[
        a("llm_apis", "met", ["Built a LangGraph multi-agent system", "Skills: Claude API, pgvector, OpenSearch"]),
    ]))
    req = result.requirements[0]
    assert req.verdict == "met" and req.evidence_verified
    assert req.unverified_quotes == ["Built a LangGraph multi-agent system"]
    assert (result.must_haves_met, result.score) == (1, 100.0)
    assert not any("missing must-have" in f for f in result.flags)


def test_report_marks_only_the_quote_that_failed():
    from shortlist_ai.report import _evidence_table
    result = finalize("c1", "c1.txt", ZOOX_JOB, PROFILE, CandidateAssessment(summary="s", assessments=[
        a("llm", "met", ["Built SOAR playbooks in Python", "Fine-tuned GPT-4 for alert triage"]),
        a("splunk", "not_met"),
        a("python", "met", ["Python"]),
    ]))
    row = next(line for line in _evidence_table(result) if line.startswith("| `llm`"))
    assert "“Built SOAR playbooks in Python”<br>" in row
    assert "“Fine-tuned GPT-4 for alert triage” ⚠️ not found in profile" in row


WIDGET_JOB = JobSpec(title="Senior Widget Engineer", requirements=[
    Requirement(id="widgets", description="Widget kernel development", kind="must_have", core=True),
    Requirement(id="python", description="Python scripting", kind="must_have"),
    Requirement(id="degree", description="Bachelor's degree", kind="must_have"),
])
WIDGET_PROFILE = "Skills: Python, Widget kernels\nEducation: B.S. Computer Science, Initech"


def widget_result(widgets_verdict, job=WIDGET_JOB):
    ev = ["Skills: Widget kernels"] if widgets_verdict != "not_met" else []
    return finalize("c1", "c1.txt", job, WIDGET_PROFILE, CandidateAssessment(summary="s", assessments=[
        a("widgets", widgets_verdict, ev),
        a("python", "met", ["Skills: Python"]),
        a("degree", "met", ["B.S. Computer Science"]),
    ]))


def test_core_not_met_caps_the_score_at_40_and_says_so():
    result = widget_result("not_met")
    assert result.score == 40.0  # uncapped: 100 * 6 / 9 = 66.7
    assert "core requirement 'widgets' not met: score capped at 40 (was 66.7)" in result.flags
    assert [r.core for r in result.requirements] == [True, False, False]


def test_core_partial_caps_the_score_softly_at_65():
    result = widget_result("partial")
    assert result.score == 69.6  # uncapped: 100 * 7.5 / 9 = 83.3; 65 + (83.3 - 65) / 4
    assert "core requirement 'widgets' partial: score capped at 69.6 (was 83.3)" in result.flags


def test_capped_partials_keep_their_order():
    """Two jobs whose core requirement is partly met don't tie at the cap: the better one stays ahead."""
    job = JobSpec(title="Acme Widget Role", requirements=[*WIDGET_JOB.requirements,
                  Requirement(id="sql", description="SQL", kind="nice_to_have")])
    profile = WIDGET_PROFILE + "\nSkills: SQL"
    def score(sql):
        return finalize("c1", "c1.txt", job, profile, CandidateAssessment(summary="s", assessments=[
            a("widgets", "partial", ["Skills: Widget kernels"]), a("python", "met", ["Skills: Python"]),
            a("degree", "met", ["B.S. Computer Science"]), a("sql", sql, ["Skills: SQL"] if sql == "met" else [])
        ])).score
    assert 65 < score("not_met") < score("met") <= 73.75


def test_a_quote_not_found_costs_credit_but_does_not_cap():
    """The model says the core skill is met but its quote is slightly off: that requirement drops to partial
    credit and the miss is flagged with the quote, but the score isn't capped as if the skill were missing."""
    result = finalize("c1", "c1.txt", WIDGET_JOB, WIDGET_PROFILE, CandidateAssessment(summary="s", assessments=[
        a("widgets", "met", ["Skills: Widget kernel development"]),
        a("python", "met", ["Skills: Python"]),
        a("degree", "met", ["B.S. Computer Science"]),
    ]))
    assert result.score == round(100 * 7.5 / 9, 1)
    assert ("'widgets': evidence not found in profile (“Skills: Widget kernel development”); "
            "downgraded met -> partial") in result.flags
    assert not any("capped" in f for f in result.flags)


def test_core_met_is_not_capped():
    result = widget_result("met")
    assert result.score == 100.0 and result.flags == []


def test_a_gap_that_is_not_core_is_not_capped():
    job = JobSpec(title="Senior Widget Engineer", requirements=[
        r.model_copy(update={"core": False}) for r in WIDGET_JOB.requirements])
    result = widget_result("not_met", job)
    assert result.score == round(100 * 6 / 9, 1)
    assert not any("capped" in f for f in result.flags)


def test_a_score_already_under_the_cap_is_left_alone():
    job = JobSpec(title="Globex Widget Role", requirements=[
        Requirement(id="widgets", description="Widgets", kind="must_have", core=True),
        Requirement(id="a", description="A", kind="must_have"),
        Requirement(id="b", description="B", kind="must_have"),
    ])
    result = finalize("c1", "c1.txt", job, "Skills: Python", CandidateAssessment(summary="s", assessments=[
        a("widgets", "not_met"), a("a", "not_met"), a("b", "met", ["Skills: Python"])]))
    assert result.score == round(100 / 3, 1)
    assert not any("capped" in f for f in result.flags)


PREFERRED_JOB = JobSpec(title="Globex Widget Manager", requirements=[
    Requirement(id="widgets", description="Widget kernel development", kind="nice_to_have", core=True),
    Requirement(id="python", description="Python scripting", kind="nice_to_have"),
    Requirement(id="degree", description="Bachelor's degree", kind="must_have"),
])


def test_a_core_nice_to_have_caps_when_no_must_have_is_core():
    """A posting that lists every real requirement as preferred: its central skill is a core nice-to-have,
    and missing it caps the score like a core must-have would."""
    result = widget_result("not_met", PREFERRED_JOB)
    assert result.score == 40.0  # uncapped: 100 * 4 / 5 = 80
    assert "core requirement 'widgets' not met: score capped at 40 (was 80.0)" in result.flags


def test_a_core_nice_to_have_beside_a_core_must_have_does_not_cap():
    """The posting named the central skill it requires: an extra core mark on a preferred line doesn't cap."""
    job = JobSpec(title="Initech Widget Role", requirements=[
        *WIDGET_JOB.requirements, Requirement(id="gadgets", description="Gadget tuning", kind="nice_to_have",
                                              core=True)])
    result = finalize("c1", "c1.txt", job, WIDGET_PROFILE, CandidateAssessment(summary="s", assessments=[
        a("widgets", "met", ["Skills: Widget kernels"]), a("python", "met", ["Skills: Python"]),
        a("degree", "met", ["B.S. Computer Science"]), a("gadgets", "not_met")]))
    assert result.score == 90.0  # 100 * 9 / 10, uncapped
    assert not any("capped" in f for f in result.flags)


def test_score_of_recomputes_a_result_from_its_verdicts():
    """A stored result's score comes back from its verdicts alone, caps and all, with no model call."""
    for verdict in ("met", "partial", "not_met"):
        for job in (WIDGET_JOB, PREFERRED_JOB):
            result = widget_result(verdict, job)
            score, flags = score_of(result.requirements)
            assert score == result.score
            assert flags == [f for f in result.flags if "capped" in f]


def test_score_of_caps_by_the_models_own_verdict():
    """A met core skill whose quote was off is stored partial; with the model's verdict given, no cap."""
    result = finalize("c1", "c1.txt", WIDGET_JOB, WIDGET_PROFILE, CandidateAssessment(summary="s", assessments=[
        a("widgets", "met", ["Skills: Widget kernel development"]), a("python", "met", ["Skills: Python"]),
        a("degree", "met", ["B.S. Computer Science"])]))
    assert score_of(result.requirements, {"widgets": "met"}) == (result.score, [])
    assert score_of(result.requirements)[0] < result.score  # without it, the stored partial caps


def test_a_job_spec_saved_without_core_still_loads():
    old = {"title": "Widget Engineer", "requirements": [
        {"id": "python", "description": "Python", "kind": "must_have"}]}
    job = JobSpec.model_validate(old)
    assert job.requirements[0].core is False


def test_the_job_prompt_asks_for_core_requirements():
    from shortlist_ai.prompts import JOB_SYSTEM
    assert "core" in JOB_SYSTEM and "overview and responsibilities" in JOB_SYSTEM


def test_report_marks_core_requirements():
    from shortlist_ai.report import _evidence_table
    assert "`widgets` ★ core" in "\n".join(_evidence_table(widget_result("met")))


def test_too_few_years_alone_do_not_cap_a_core_requirement():
    job = JobSpec(title="t", requirements=[
        Requirement(id="widgets", description="7+ years of widget design", kind="must_have", core=True),
        Requirement(id="sql", description="SQL", kind="must_have")])

    def scored(verdict, reasoning):
        assessment = CandidateAssessment(summary="", assessments=[
            RequirementAssessment(requirement_id="widgets", verdict=verdict,
                                  evidence=["widgets"] if verdict != "not_met" else [], reasoning=reasoning),
            RequirementAssessment(requirement_id="sql", verdict="met", evidence=["SQL"], reasoning="")])
        return finalize("c", "c.md", job, "widgets SQL", assessment)

    short = scored("partial", "3 yrs 6 mos in widget design across 1 role; 7+ years required.")
    assert short.score == 75 and short.requirements[0].years_short and not short.flags
    assert short.requirements[0].years_share == 0.5 and short.requirements[0].verdict == "partial"
    nearly = scored("partial", "6 yrs 4 mos in widget design across 2 roles; 7+ years required.")
    assert nearly.score == 95.2 and not nearly.flags  # 76 of 84 months
    assert scored("partial", "1 mo in widget design across 1 role; 7+ years required.").score == 50.6
    unknown = scored("partial", "under 1 mo in widget design across 1 role; 7+ years required. Duration unknown "
                     "for: Engineer.")
    assert unknown.score == 75 and unknown.requirements[0].years_share is None  # dates unknown: the flat half
    assert scored("partial", "Widget work is shown only in part.").score < 70  # short on the skill: still capped
    assert scored("not_met", "No role's main work is in widget design.").score == 40
    stored = [SimpleNamespace(requirement_id=r.requirement_id, kind=r.kind, verdict=r.verdict, core=r.core,
                              reasoning=r.reasoning) for r in short.requirements]
    assert score_of(stored)[0] == 75  # a result stored before years_short says it in its reasoning


def test_the_score_prompt_asks_for_a_tier_per_gap():
    assert "hard:" in SCORE_SYSTEM and "soft:" in SCORE_SYSTEM and "close:" in SCORE_SYSTEM
    assert "covered_by" in SCORE_SYSTEM and "Never use soft to excuse a missing tool" in SCORE_SYSTEM


def test_a_gap_keeps_its_tier_and_what_covers_a_soft_one():
    result = finalize("c1", "c1.txt", JOB, PROFILE, CandidateAssessment(summary="s", assessments=[
        RequirementAssessment(requirement_id="python", verdict="met", evidence=["Skills: Python"], reasoning="r",
                              tier="hard", covered_by="left over"),          # a met requirement is no gap
        RequirementAssessment(requirement_id="siem", verdict="partial", evidence=["Splunk"], reasoning="r",
                              tier="soft", covered_by=" four years running a SOC "),
        RequirementAssessment(requirement_id="soar", verdict="not_met", evidence=[], reasoning="r",
                              tier="hard", covered_by="not a soft gap")]))
    got = {r.requirement_id: (r.tier, r.covered_by) for r in result.requirements}
    assert got == {"python": (None, ""), "siem": ("soft", "four years running a SOC"), "soar": ("hard", "")}


def test_an_answer_without_tiers_still_scores_and_has_none():
    """An older model answer, an edited prompt that never asks for tiers, or a years requirement computed in code."""
    result = finalize("c1", "c1.txt", JOB, PROFILE, CandidateAssessment(summary="s", assessments=[
        a("python", "met", ["Skills: Python"]), a("siem", "not_met"), a("soar", "not_met")]))
    assert [r.tier for r in result.requirements] == [None, None, None]
    assert result.score == round(100 * 3 / 7, 1)
    assert RequirementAssessment.model_validate({"requirement_id": "x", "verdict": "partial", "evidence": [],
                                                 "reasoning": "r"}).tier is None


def test_a_downgraded_met_keeps_no_tier_the_model_never_gave():
    result = finalize("c1", "c1.txt", JOB, PROFILE, CandidateAssessment(summary="s", assessments=[
        a("python", "met", ["10 years of Python at Initech"]), a("siem", "met", ["Splunk"]), a("soar", "met", [])]))
    assert result.requirements[0].verdict == "partial" and result.requirements[0].tier is None
