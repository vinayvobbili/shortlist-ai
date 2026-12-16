# shortlist-ai

**Resume scoring that shows its evidence.** An LLM judges each job requirement and quotes the resume, code checks the
quotes and computes the score.

[![CI](https://github.com/vinayvobbili/shortlist-ai/actions/workflows/ci.yml/badge.svg)](https://github.com/vinayvobbili/shortlist-ai/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/shortlist-ai)](https://pypi.org/project/shortlist-ai/)
![License: MIT](https://img.shields.io/badge/license-MIT-blue)

**In short:** give it a resume and job postings. It returns a fit score for each, with a verdict and a quoted line
from the resume for every requirement.

```bash
pip install shortlist-ai
```

**Results so far** (the repo's own small, synthetic set; a regression check, not a benchmark; details under
[Results](#results)):

- The right top candidate for 5 to 6 of 6 jobs, and the best-fitting job first for all 13 resumes that fit any job.
- 96% of requirement verdicts (819 of 850) were the same in every order.
- Held-out checks: 41 to 42 of 44 as expected, and 29 of 29 on the latest set.

**Used by [jobwatch](https://github.com/vinayvobbili/jobwatch)**, the app that watches company job boards and scores
new roles with shortlist-ai (`pip install 'jobwatch[score]'`).

## What it does

- **Your resume against job postings:** ranks the jobs by fit and lists the must-haves your resume doesn't show.
- **Resumes against a job:** a ranked shortlist, with a verdict and a quote for every requirement.
- **Blind by default:** the scoring model sees no name, contact details, locations, school names or calendar dates.
- **Checked in code:** an unfound quote is dropped and flagged, and a verdict left with no quote found is downgraded; hidden PDF text is excluded.
- **Your choice of model:** the Claude API, any OpenAI-compatible server on your machine (nothing leaves it), or
  Google's Antigravity CLI.

Looking for jobs? [jobwatch](https://github.com/vinayvobbili/jobwatch) watches company job boards and uses
shortlist-ai for its fit scores.

> **Decision support, not a decision-maker.** Don't reject anyone automatically. Hiring tools are regulated in several
> places; see [Responsible use](https://github.com/vinayvobbili/shortlist-ai/blob/main/GUIDE.md#responsible-use).

## One-minute start

Needs Python 3.11 or newer. The clone brings made-up resumes and job postings to try it on.

```bash
git clone https://github.com/vinayvobbili/shortlist-ai && cd shortlist-ai
python -m venv .venv && source .venv/bin/activate
pip install -e .

export ANTHROPIC_API_KEY=...     # the default backend, Claude (billed by Anthropic)
# or add --backend local to the commands below, with an OpenAI-compatible server running
# (LOCAL_LLM_URL if it isn't at http://127.0.0.1:8010/v1)

# one resume against every sample posting
shortlist jobs eval/resumes/c15_carlos_diaz.md eval/jobs/

# a folder of resumes against one posting
shortlist rank --jd eval/jobs/senior_data_engineer_gcp.md eval/resumes/
```

On your own files, `pip install shortlist-ai` is enough:

```bash
shortlist jobs my_resume.pdf saved_jobs/
```

## Example on made-up data

From [a saved run](https://github.com/vinayvobbili/shortlist-ai/blob/main/results/example_rank_local.md) with a local
model (Qwen3.5-9B): the invented resumes against an invented Senior Data Engineer posting.

| # | Candidate | Score | Must-haves |
|---|---|---|---|
| 1 | c06_rahul_menon | 100 | 6/6 |
| 2 | c16_amara_nwosu | 100 | 6/6 |
| 3 | c13_oliver_grant | 68 | 4/6 |
| 4 | c14_hannah_lee | 66 | 4/6 |
| 5 | c03_wei_zhang | 18 | 1/6 |
| 6 | c08_jordan_blake | 14 | 1/6 |

Each score opens into its requirements, with the resume's own words:

| Requirement | Verdict | Evidence |
|---|---|---|
| `airflow` | met | "Migrated 120 Airflow DAGs from on-prem Hadoop to BigQuery" |
| `streaming_systems` | met | "Built streaming ingestion with Pub/Sub and Dataflow" |
| `gcp_certification` | met | "Certifications: Google Cloud Professional Data Engineer" |

## Results

On the repo's own evaluation set: 18 synthetic candidates and six job postings, relevance graded before any model ran.
Local model Qwen3.5-9B (4-bit, MLX, M4 Mac mini); three runs with the requirements in different orders.
[Full report](https://github.com/vinayvobbili/shortlist-ai/blob/main/results/eval_local.md).

- **Candidates for each job:** mean NDCG@3 0.96 to 0.99; the right top candidate for 5 to 6 of the 6 jobs.
- **Jobs for each resume:** the best-fitting job ranked first for all 13 resumes that fit any job, in every order.
- **Stability:** 819 of 850 requirement verdicts (96%) were the same in every order.
- **Held-out verdicts** (committed before the change they test): 41 to 42 of 44 as expected on the
  [first set](https://github.com/vinayvobbili/shortlist-ai/blob/main/results/heldout_local.md), 29 of 29 on the
  [latest years-of-experience set](https://github.com/vinayvobbili/shortlist-ai/blob/main/results/heldout_years3_local.md).
- **Names:** blind profiles were identical under ten names for 17 of 17 readable resumes. With the name shown, six
  candidates scored the same under every name, while requirement order alone moved a score by up to 29 points in
  that run, before a later quote-check fix
  ([report](https://github.com/vinayvobbili/shortlist-ai/blob/main/results/fairness_local.md)).
- **Prompt injection:** the sample resume with hidden instructions scored 0 for every job.

**Read this as a regression check, not a benchmark.** The set is small and synthetic, and the same people wrote it and
the tool. The Claude backend hasn't been evaluated, and the latest evidence rules haven't been re-run on these sets.
Treat a borderline score as a range.

Run it yourself:

```bash
shortlist eval --backend local --repeats 3 --out my_eval.md
```

## More

- [Guide](https://github.com/vinayvobbili/shortlist-ai/blob/main/GUIDE.md): how it works, scoring math, options,
  Python API, batch runs, and the whole evaluation including
  [what failed](https://github.com/vinayvobbili/shortlist-ai/blob/main/GUIDE.md#decisions-and-what-failed)
- [Known limitations](https://github.com/vinayvobbili/shortlist-ai/blob/main/GUIDE.md#known-limitations)
- [Development and checks](https://github.com/vinayvobbili/shortlist-ai/blob/main/GUIDE.md#development)

## License

MIT
