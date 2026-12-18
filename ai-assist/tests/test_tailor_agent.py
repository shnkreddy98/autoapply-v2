"""ResumeTailorAgent: the prompt, the edit budget (summary + TAILOR_BULLETS bullets +
TAILOR_SKILL_LINES Skills lines, counted only when a replacement actually lands), the
grounding guard on every edit, and the replace tool on a real .docx. No LLM, no DB."""

import docx
import pytest

from agents import ResumeTailorAgent
from prompts import system_prompt_tailor
from tools import DocumentTools, ReplaceArgs


class FakeDoc:
    """DocumentTools stand-in: replace() answers from a script, records calls. The
    agent still reads `file` for the resume text it grounds edits in."""

    def __init__(self, results, file):
        self.results = list(results)
        self.calls = []
        self.file = file

    async def replace(self, args):
        self.calls.append(args)
        return self.results.pop(0)


def test_prompt_budget_counts_summary_bullets_and_skills():
    p = system_prompt_tailor(5, 2)
    assert "make 8 targeted replacements" in p
    assert "5 bullet point rewrite(s)" in p and "up to 2 Skills line update(s)" in p
    assert "{EDITS}" not in p and "{BULLETS}" not in p and "{SKILLS}" not in p
    assert "make 2 targeted replacements" in system_prompt_tailor(1, 0)


def test_prompt_shapes_the_summary_and_keeps_every_claim_on_the_resume():
    p = system_prompt_tailor(5, 2)
    # the summary opens the same way for every JD, whatever its title
    assert '"Software Engineer with experience in <' in p
    # 2026-12-18: the prompt used to tell the model to treat every JD tool as one the
    # candidate had used, and it invented experience; a missing tool is now a real gap
    assert "NOT evidence the candidate lacks it" not in p
    assert "Treat the tools the JD requires as tools the candidate has used" not in p
    assert "must already appear somewhere in the resume" in p
    assert "A JD requirement the resume does not show is a real gap" in p
    # Skills lines are reordered from the resume's own tools, never padded from the JD
    assert "Add the JD's required tools" not in p
    assert "never invent a metric" in p
    # scores are not pushed up; the gaps are reported instead
    assert "should always be higher" not in p
    assert "name the JD requirements the resume does not show" in p
    assert "Never paste JD sentences or phrases" in p
    # page length was dropped as a constraint (2026-10-29): additions may grow the resume
    assert "1 page" not in p and "same length" not in p


@pytest.mark.asyncio
async def test_only_landed_replacements_count_and_extras_are_refused(tmp_path):
    ok = "Successfully replaced"
    miss = "ERROR: search_text not found in document. Make sure ..."
    doc = FakeDoc([ok, miss, ok, ok], _skills_doc(tmp_path / "r.docx"))
    agent = ResumeTailorAgent(doc, bullets=1, skills=1)  # 3 edits: summary + bullet + skills
    replace = agent.tool_functions["replace"]
    edit = ReplaceArgs(search_text="Bash", replace_text="Bash, SQL")

    for _ in range(3):
        await replace(edit)
    assert agent._tool_choice() == "auto"  # the miss did not use up an edit
    await replace(edit)
    assert agent._tool_choice() == "none"

    # a fourth call in the same response never reaches the document
    out = await replace(edit)
    assert out.startswith("Refused")
    assert len(doc.calls) == 4


@pytest.mark.asyncio
async def test_an_edit_claiming_what_the_resume_lacks_is_refused_and_costs_nothing(tmp_path):
    path = _skills_doc(tmp_path / "r.docx")
    agent = ResumeTailorAgent(DocumentTools(path), bullets=1, skills=1)
    agent._job_description = "Kafka and Go required."
    replace = agent.tool_functions["replace"]

    out = await replace(ReplaceArgs(search_text="Python, SQL, Bash", replace_text="Go, Python, SQL, Bash"))
    assert out.startswith("Refused: Go not found anywhere in the candidate's resume")
    out = await replace(ReplaceArgs(
        search_text="Built Airflow DAGs moving 2 TB/day.",
        replace_text="Built Kafka-fed Airflow DAGs moving 5 TB/day."))
    assert "Kafka, 5" in out
    # the file is untouched and no edit was used up
    assert [p.text for p in docx.Document(path).paragraphs] == [
        "Languages: Python, SQL, Bash", "Built Airflow DAGs moving 2 TB/day."]
    assert agent._replace_count == 0 and agent.refused_terms == ["Go", "Kafka", "5"]

    # reframing what is there lands
    out = await replace(ReplaceArgs(search_text="Python, SQL, Bash", replace_text="SQL, Python, Bash"))
    assert out == "Successfully replaced" and agent._replace_count == 1


def _skills_doc(path):
    d = docx.Document()
    p = d.add_paragraph()
    p.add_run("Languages:").bold = True
    p.add_run(" Python, SQL, Bash")
    d.add_paragraph("Built Airflow DAGs moving 2 TB/day.")
    d.save(str(path))
    return str(path)


@pytest.mark.asyncio
async def test_replace_inside_one_run_keeps_the_bold_label(tmp_path):
    """A Skills line is a bold "Languages:" run plus a plain tool list. Replacing in
    the list must not restyle the label run or make the list bold."""
    path = _skills_doc(tmp_path / "r.docx")
    out = await DocumentTools(path).replace(
        ReplaceArgs(search_text="Python, SQL, Bash", replace_text="Python, Go, SQL, Bash")
    )
    assert out == "Successfully replaced"
    runs = docx.Document(path).paragraphs[0].runs
    assert [(r.text, bool(r.bold)) for r in runs] == [
        ("Languages:", True), (" Python, Go, SQL, Bash", False),
    ]


@pytest.mark.asyncio
async def test_replace_spanning_runs_still_works(tmp_path):
    path = _skills_doc(tmp_path / "r.docx")
    out = await DocumentTools(path).replace(
        ReplaceArgs(search_text="Languages: Python", replace_text="Languages: Go")
    )
    assert out == "Successfully replaced"
    assert docx.Document(path).paragraphs[0].text == "Languages: Go, SQL, Bash"
