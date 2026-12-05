from datetime import date

from shortlist_ai.blind import (
    blind_profile,
    format_duration,
    months_between,
    scrub_context,
    total_experience_months,
)
from shortlist_ai.schema import Experience

TODAY = date(2026, 9, 1)


def test_identity_signals_removed(resume):
    profile = blind_profile(resume, TODAY)
    for leaked in ["Priya", "Raman", "priya.raman@example.com", "555-0142", "linkedin.com",
                   "Seattle", "Austin", "Georgia Tech", "2018", "2022", "Ms."]:
        assert leaked not in profile, leaked


def test_standards_numbers_are_not_a_phone():
    for kept in ["NIST 800-53 800-171", "Mapped (800-53 800-171) controls", "FIPS 140-2 140-3",
                 "800-53 800-37 800-61"]:
        assert scrub_context(kept) == kept
    for phone in ["(212) 555-0142", "212-555-0142", "212.555.0142", "212 555 0142", "800-555 0142",
                  "1-800-555-0142", "+1 (212) 555-0142", "+44 20 7946 0958", "55501 42000", "5550142000"]:
        out = scrub_context(f"Call {phone} today")
        assert "[phone]" in out and not any(c.isdigit() for c in out.split("[phone]")[1]), (phone, out)
        assert "555" not in out and "7946" not in out and "42000" not in out, (phone, out)


def test_year_ranges_are_not_a_phone():
    for kept in ["2019-2021", "Led the migration 2019-2021", "Analyst (2015-2017) then lead", "2015 - 2019",
                 "2015-2017 2019-2021", "(2019-2021) 3 teams", "2019-2021 250 users", "2019-06 - 2021-08",
                 "06.2019 - 08.2021"]:
        assert scrub_context(kept) == kept


def test_phone_brackets_go_with_the_number():
    for text, out in [("Call (212) 555-0142 today", "Call [phone] today"), ("+(44) 20 7946 0958", "[phone]"),
                      ("(+44) 20 7946 0958", "[phone]"), ("+44 (0)20 7946 0958", "[phone]"),
                      ("(212) 555-0142 ext. 22", "[phone] ext. 22"), ("212-555-0142 x1234", "[phone] x1234"),
                      ("(212-555-0142)", "([phone])"), ("((212) 555-0142)", "([phone])")]:
        assert scrub_context(text) == out


def test_numbers_that_look_like_years_are_still_a_phone():
    # Eight-digit numbers whose halves could be years, told apart by what is written around them or their order.
    for text, out in [("(11) 2019-2021", "[phone]"), ("+55 11 2019-2021", "[phone]"), ("+2019 2021", "[phone]"),
                      ("Phone: 2019-2021", "Phone: [phone]"), ("Tel. 2019-2021", "Tel. [phone]"),
                      ("2021-2019", "[phone]"), ("2019 2021", "[phone]"), ("2019-2021-4455", "[phone]"),
                      ("2015-2019 212 555 0142", "2015-2019 [phone]")]:
        assert scrub_context(text) == out


def test_pronouns_neutralized(resume):
    profile = blind_profile(resume, TODAY)
    assert " she " not in profile and " her " not in profile
    assert "they led IR" in profile and "led their team" in profile


def test_only_real_titles_and_pronouns_removed():
    for kept in ["MS in Computer Science", "MS, Computer Science", "BS/MS in Physics", "(MS) Data Science",
                 "Completed an MS. Then led the team", "Ms Office and Ms SQL", "Never miss an alert",
                 "Near Miss Reporting", "Reduced Miss Rate", "Managed MX Records", "SIR Model forecasting",
                 "Ran the HIS migration with the SHE team"]:
        assert scrub_context(kept, "Dana Rivera") == kept
    for titled, plain in [("Ms. Rivera", "[candidate]"), ("Ms Okafor", "Okafor"), ("MR. SMITH", "SMITH"),
                          ("- MS. RIVERA", "- [candidate]"), ("Miss Rivera", "[candidate]"),
                          ("Mrs. Okafor said she led", "Okafor said they led")]:
        assert scrub_context(titled, "Dana Rivera") == plain
    # Letters after the name are not the name.
    assert scrub_context("Dana Rivera holds an MS in Physics", "Dana Rivera, MS") == \
        "[candidate] [candidate] holds an MS in Physics"


def test_job_content_kept(resume):
    profile = blind_profile(resume, TODAY)
    for kept in ["Senior Security Engineer", "Northwind Health", "SOAR playbooks", "Splunk",
                 "B.S. Computer Science", "GCIH", "Tamil", "ASP.NET"]:
        assert kept in profile, kept


def test_durations_replace_dates(resume):
    profile = blind_profile(resume, TODAY)
    assert "(4 yrs 6 mos, current role)" in profile   # 2022-03 .. 2026-09
    assert "(3 yrs 8 mos, past role)" in profile      # 2018-06 .. 2022-02


def test_overlapping_roles_not_double_counted(resume):
    resume.experience.append(Experience(company="Community College", title="Adjunct", location=None,
                                        start_date="2020-01", end_date="2021-01", is_current=False, highlights=[]))
    # 2018-06..2022-02 and 2022-03..2026-09 -> 44 + 54 months; the adjunct role overlaps entirely
    assert total_experience_months(resume, TODAY) == 98


def test_duration_helpers():
    assert months_between("2021", "2023", TODAY) == 24
    assert months_between(None, "2023", TODAY) is None
    assert format_duration(13) == "1 yr 1 mo"
    assert format_duration(0) == "under 1 mo"
    assert format_duration(None) == "duration unknown"
