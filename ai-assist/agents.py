import logging

from agent import Agent
from env import MODEL, TAILOR_BULLETS, TAILOR_SKILL_LINES
from grounding import ungrounded_terms
from models import CoverLetter, QuestionAnswer, Resume, TailoredResume
from prompts import SYSTEM_PROMPT_ANSWER, SYSTEM_PROMPT_COVER, SYSTEM_PROMPT_PARSE, system_prompt_tailor
from textfmt import clean_answer, strip_dashes
from tools import DocumentTools, ReplaceArgs
from utils import docx_text

DEFAULT_MAX_WORDS = 100

logger = logging.getLogger(__name__)


def _replace_tool_schema() -> dict:
    from pydantic import BaseModel

    schema = ReplaceArgs.model_json_schema()
    schema.pop("title", None)
    for prop in schema.get("properties", {}).values():
        prop.pop("title", None)
    return {
        "type": "function",
        "function": {
            "name": "replace",
            "description": "Replace the exact string in the resume document",
            "parameters": schema,
            "strict": True,
        },
    }


class ResumeTailorAgent(Agent):
    """
    Tailors a resume .docx to a specific job description.

    Makes up to 1 + `bullets` + `skills` surgical replacements (the summary, the
    weakest bullets — TAILOR_BULLETS by default — and the Skills lines — up to
    TAILOR_SKILL_LINES) using the replace tool, then returns a TailoredResume with
    before/after scores.

    Every edit is checked against the resume as it was before tailoring
    (grounding.ungrounded_terms): one that names a tool, number or proper noun the
    resume does not contain is refused, and the model is told which terms to drop.
    A refusal does not use up an edit.

    Usage:
        doc_tools = DocumentTools("path/to/resume.docx")
        agent = ResumeTailorAgent(doc_tools)
        result = await agent.tailor_resume(job_description_text)
    """

    def __init__(
        self,
        document_tools: DocumentTools,
        model: str = MODEL,
        bullets: int = TAILOR_BULLETS,
        skills: int = TAILOR_SKILL_LINES,
    ):
        self._replace_count = 0
        self._max_replacements = 1 + bullets + skills
        self._job_description = ""
        self.refused_terms: list[str] = []
        original_replace = document_tools.replace
        # snapshot before any edit: grounding is against what the candidate wrote, so
        # a term the model slipped in once cannot vouch for itself in a later edit
        source_text = docx_text(document_tools.file)

        async def tracked_replace(args):
            # _tool_choice only gates the next request: a model that sends several
            # replace calls in one response would otherwise run past the limit
            if self._replace_count >= self._max_replacements:
                return f"Refused: all {self._max_replacements} replacements are made. Output the JSON now."
            unsupported = ungrounded_terms(args.replace_text, source_text, self._job_description)
            if unsupported:
                self.refused_terms += [t for t in unsupported if t not in self.refused_terms]
                logger.info("refused ungrounded edit: %s", ", ".join(unsupported))
                return (
                    f"Refused: {', '.join(unsupported)} not found anywhere in the candidate's "
                    "resume. Rewrite using only the tools, numbers and names the resume already "
                    "contains. Leave a JD requirement out rather than claim it."
                )
            result = await original_replace(args)
            # a search_text that missed (or matched twice) changed nothing in the file;
            # counting it would end the run with fewer real edits than asked for
            if result == "Successfully replaced":
                self._replace_count += 1
            return result

        super().__init__(
            system_prompt=system_prompt_tailor(bullets, skills),
            response_format=TailoredResume,
            model=model,
            tools=[_replace_tool_schema()],
            tool_functions={"replace": tracked_replace},
            tool_schemas={"replace": ReplaceArgs},
            temperature=0.7,
        )
        self.source_text = source_text

    def _tool_choice(self) -> str:
        # Stop offering the tool once every replacement has been made
        return "none" if self._replace_count >= self._max_replacements else "auto"

    async def tailor_resume(self, job_description: str) -> TailoredResume:
        self._job_description = job_description
        # docx_text, not document.paragraphs: the template keeps employers, titles and
        # dates in tables, and without them the model cannot tell which job a bullet
        # belongs to
        resume_text = self.source_text
        query = f"""Resume starts here
---
{resume_text}
---
Resume ends here

Job description starts here
---
{job_description}
---
Job description ends here

Analyze the resume against the job description and create a tailored version using the tools you have available.
"""
        # one turn per replacement plus slack for a search_text that missed and the
        # final JSON turn; 10 was the budget when there were 2 replacements
        result = await self.run(query, max_iterations=2 * self._max_replacements + 6)
        if result.output is None:
            raise RuntimeError(f"tailoring produced no output: {result.error}")
        return result.output


class ResumeParserAgent(Agent):
    """
    Parses raw resume text into a structured Resume object.

    Usage:
        agent = ResumeParserAgent()
        resume = await agent.parse_resume(resume_text)
    """

    def __init__(self, model: str = MODEL):
        super().__init__(
            system_prompt=SYSTEM_PROMPT_PARSE,
            response_format=Resume,
            model=model,
            temperature=0.1,
            max_tokens=4000,
        )

    async def parse_resume(self, resume_text: str) -> Resume:
        query = f"""Resume starts here
---
{resume_text}
---
Resume ends here

Parse this resume and extract all fields.
"""
        result = await self.run(query, max_iterations=5)
        if result.output is None:
            raise RuntimeError(f"resume parsing produced no output: {result.error}")
        return result.output


class ApplicationQuestionAgent(Agent):
    """
    Answers a free-text question from a job application form, grounded in the
    candidate's resume and the job description.

    No tools: one prompt, one structured response. The word cap and the
    no-em-dash rule are prompted for and then enforced in `clean_answer`,
    because models routinely overrun both.

    Usage:
        agent = ApplicationQuestionAgent()
        answer = await agent.answer(resume_text, jd_text, "Why this role?")
    """

    def __init__(self, model: str = MODEL):
        super().__init__(
            system_prompt=SYSTEM_PROMPT_ANSWER,
            response_format=QuestionAnswer,
            model=model,
            temperature=0.4,
            max_tokens=1000,
        )

    async def answer(
        self,
        resume_text: str,
        job_description: str,
        question: str,
        max_words: int = DEFAULT_MAX_WORDS,
    ) -> str:
        query = f"""Resume starts here
---
{resume_text}
---
Resume ends here

Job description starts here
---
{job_description}
---
Job description ends here

Application question starts here
---
{question}
---
Application question ends here

Answer the application question in at most {max_words} words. Use no em dashes.
"""
        result = await self.run(query, max_iterations=3)
        if result.output is None:
            raise RuntimeError(f"answering produced no output: {result.error}")
        return clean_answer(result.output.answer, max_words)


class CoverLetterAgent(Agent):
    """
    Writes the body paragraphs of a cover letter for one job, grounded in the
    candidate's resume and the job description. The salutation, sign-off and
    contact header are added by `cover.build_docx`, not the model.

    Like ApplicationQuestionAgent, the word cap and the no-em-dash rule are prompted
    for and then enforced here, because models overrun both.

    Usage:
        paragraphs = await CoverLetterAgent().write(resume_text, jd_text)
    """

    def __init__(self, model: str = MODEL):
        super().__init__(
            system_prompt=SYSTEM_PROMPT_COVER,
            response_format=CoverLetter,
            model=model,
            temperature=0.5,
            max_tokens=2000,
        )

    async def write(
        self, resume_text: str, job_description: str, max_words: int = 350
    ) -> list[str]:
        query = f"""Resume starts here
---
{resume_text}
---
Resume ends here

Job description starts here
---
{job_description}
---
Job description ends here

Write the cover letter body in at most {max_words} words. Use no em dashes.
"""
        result = await self.run(query, max_iterations=3)
        if result.output is None:
            raise RuntimeError(f"cover letter produced no output: {result.error}")
        return cap_paragraphs(
            [strip_dashes(" ".join(p.split())) for p in result.output.paragraphs if p.strip()],
            max_words,
        )


def cap_paragraphs(paragraphs: list[str], max_words: int) -> list[str]:
    """Keep whole paragraphs while they fit the cap; the one that overruns is cut at
    a sentence boundary (clean_answer) and the rest dropped."""
    kept: list[str] = []
    used = 0
    for p in paragraphs:
        n = len(p.split())
        if used + n <= max_words:
            kept.append(p)
            used += n
            continue
        room = max_words - used
        if room >= 15:  # a stub of a few words reads as a mistake; drop it instead
            kept.append(clean_answer(p, room))
        break
    return kept
