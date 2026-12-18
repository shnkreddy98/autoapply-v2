"""The tailor end to end on LLM_PROVIDER=claude / codex: the real ResumeTailorAgent
edits a real .docx through the text tool protocol of common.llm_cli. Fake CLIs on
PATH (common.testcli) answer; no subscription, no DB."""

import json

import pytest
from docx import Document

from agents import ResumeTailorAgent
from common import testcli
from tools import DocumentTools

SUMMARY = "Software Engineer with 4 years building backend services."
BULLET = "Built REST APIs in Python and Spark."
FINAL = {
    "role": "Data Engineer", "company_name": "Initech", "cloud": "aws",
    "resume_score": 60, "job_match_summary": "Moved Spark to the front.",
    "new_resume_score": 80,
}


def _call(search, replace):
    return json.dumps({"content": "", "tool_calls": [
        {"name": "replace", "arguments": {"search_text": search, "replace_text": replace}}]})


@pytest.mark.asyncio
@pytest.mark.parametrize("cli", ["claude", "codex"])
async def test_tailoring_runs_on_a_subscription_cli(tmp_path, monkeypatch, cli):
    path = tmp_path / "resume.docx"
    doc = Document()
    doc.add_paragraph(SUMMARY)
    doc.add_paragraph(BULLET)
    doc.save(path)
    monkeypatch.setenv("LLM_PROVIDER", cli)
    calls = testcli.install(tmp_path, monkeypatch, cli, [
        _call(SUMMARY, "Data Engineer with 4 years building Spark pipelines."),
        # ETL and Airflow are not on the resume: refused, and the model is told why
        _call(BULLET, "Built Spark ETL pipelines in Python, scheduled by Airflow."),
        _call(BULLET, "Built Spark pipelines and REST APIs in Python."),
        # the budget (summary + 1 bullet) is spent: the final turn is the JSON answer
        json.dumps(FINAL),
    ])

    out = await ResumeTailorAgent(DocumentTools(str(path)), bullets=1, skills=0).tailor_resume(
        "Initech wants a Spark data engineer who knows ETL and Airflow.")

    assert (out.company_name, out.resume_score, out.new_resume_score) == ("Initech", 60, 80)
    assert [p.text for p in Document(path).paragraphs] == [
        "Data Engineer with 4 years building Spark pipelines.",
        "Built Spark pipelines and REST APIs in Python.",
    ]
    runs = calls()
    assert len(runs) == 4
    # the model saw what its edits did, and was not offered the tool once they ran out
    assert "Successfully replaced" in runs[1]["stdin"]
    assert "Refused: ETL, Airflow not found anywhere in the candidate's resume" in runs[2]["stdin"]
    assert runs[3]["stdin"].count("Successfully replaced") == 2
    prompt_of = (lambda r: r["argv"][r["argv"].index("--system-prompt") + 1]) if cli == "claude" \
        else (lambda r: r["stdin"])
    assert "# How to use tools" in prompt_of(runs[0])
    assert "# How to use tools" not in prompt_of(runs[3])


@pytest.mark.asyncio
async def test_a_signed_out_cli_fails_the_tailoring_once_not_per_iteration(tmp_path, monkeypatch):
    path = tmp_path / "resume.docx"
    doc = Document()
    doc.add_paragraph(SUMMARY)
    doc.save(path)
    monkeypatch.setenv("LLM_PROVIDER", "claude")
    calls = testcli.install(tmp_path, monkeypatch, "claude", [{"error": "Not logged in"}])

    with pytest.raises(RuntimeError, match="Not logged in"):
        await ResumeTailorAgent(DocumentTools(str(path)), bullets=1, skills=0).tailor_resume("JD")
    assert len(calls()) == 1
