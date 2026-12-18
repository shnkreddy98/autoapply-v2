"""grounding.ungrounded_terms: what a tailoring edit may claim. Pure; no LLM, no DB."""

import pytest

from grounding import ungrounded_terms

RESUME = """Software Engineer | AirFold
Designed a Python LLM-as-judge harness gating every release in CI/CD and cutting manual QA effort by 60%.
Deployed model serving with Ray Serve on AWS EKS, autoscaled by Karpenter, with 4+ years on Node.js services.
Cut app build time 10x. Mined 1,465 form fragments.
Languages: Python, SQL, Java, Bash
Databases: PostgreSQL, ClickHouse"""

JD = "We build on Python and TypeScript with React, LangGraph and Temporal, on GCP. Experience in Healthcare a plus."


@pytest.mark.parametrize("edit, flagged", [
    # the JD's tools the resume lacks, mid-sentence or acronyms
    ("Built LangGraph agents on Temporal workflows on GCP.", ["LangGraph", "Temporal", "GCP"]),
    # a Skills line: every item is a claim, the first one included when the JD names it
    ("Python, TypeScript, SQL, Java, Bash", ["TypeScript"]),
    ("React, Python, SQL", ["React"]),
    # a capitalized proper noun the JD never mentions is still a claim mid-sentence
    ("Served models with Ray Serve on AWS EKS and Kubernetes.", ["Kubernetes"]),
    # invented metrics; the numeric part has to be on the resume
    ("Cut QA effort by 75% across 2M requests", ["75", "2M"]),
    # a domain the JD names, written as a sentence's first word
    ("Healthcare workflows built on PostgreSQL databases.", ["Healthcare"]),
    # a near-miss is still a different claim: API is not on this resume, Postgres is not PostgreSQL
    ("Built APIs for the platform's Postgres-backed services.", ["APIs", "Postgres"]),
])
def test_claims_the_resume_does_not_support_are_flagged(edit, flagged):
    assert ungrounded_terms(edit, RESUME, JD) == flagged


@pytest.mark.parametrize("edit", [
    # rewording and new verbs are the point of tailoring
    "Spearheaded the Python LLM-as-judge harness that gates releases in CI/CD, cutting manual QA by 60%.",
    # the resume's own metrics in a new form (4+ years, 10x), and "e.g." is not a tool
    "Software Engineer with 4+ years in evaluation and retrieval, e.g. agent harnesses, 10x faster.",
    # a grouped number is one number, with or without a "+"
    "Mined 1,465 real form fragments, 1,465+ in all.",
    # moving a tool the resume shows elsewhere into a Skills line; case is ignored
    "Python, SQL, Java, Bash, Ray Serve, Node.JS",
    # the JD's vocabulary in lowercase prose for work the resume describes
    "Built the evaluation gate for every model and prompt update, catching regressions in CI/CD.",
])
def test_reframing_the_resumes_own_evidence_passes(edit):
    assert ungrounded_terms(edit, RESUME, JD) == []


def test_a_term_is_reported_once_in_first_seen_order():
    assert ungrounded_terms("Temporal and GCP, then Temporal again on GCP", RESUME, JD) == ["Temporal", "GCP"]


def test_a_word_the_jd_only_capitalizes_for_grammar_is_not_a_name():
    # known limit: "Healthcare" opening a JD sentence reads like any capitalized word
    assert ungrounded_terms("Healthcare workflows.", RESUME, "Healthcare experience a plus.") == []


def test_without_a_jd_sentence_starts_are_not_claims_but_names_mid_sentence_are():
    assert ungrounded_terms("Kafka pipelines feeding Snowflake.", RESUME) == ["Snowflake"]
