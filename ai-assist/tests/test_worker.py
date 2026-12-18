"""M5: tailor worker orchestration. Integration vs live PG+MinIO with a fake tailor
(no LLM). Real-LLM path is exercised separately behind RUN_LLM_E2E."""

import os
from pathlib import Path

import pytest

from common import keys, repo
from worker import TailorOutcome, process_once


def _seed(db, s3):
    """One user with a base.docx in MinIO, a job with a captured JD, and a pending
    tailoring row. Returns (tid, user_id, job_id)."""
    with db.cursor() as cur:
        cur.execute(
            "INSERT INTO users (email, full_name, default_resume_label) "
            "VALUES (%s, %s, 'general') RETURNING user_id",
            ("t@example.com", "T"),
        )
        user_id = cur.fetchone()["user_id"]
    db.commit()
    base_key = keys.base_resume_key(user_id, "general", "docx", "docx")
    s3.put_bytes(base_key, b"PK\x03\x04 fake docx bytes")
    base_id = repo.insert_resume_asset(
        db, user_id, "base", base_key, variant="docx", label="general"
    )

    job_id = repo.get_or_create_job(db, "https://example.com/jobs/1", "Eng")
    s3.put_bytes(keys.jd_key(job_id), b"# Job\nNeed dbt + Airflow.", "text/markdown")
    tid = repo.enqueue_tailoring(db, user_id, job_id, base_id)
    return tid, user_id, job_id


@pytest.mark.asyncio
async def test_tailor_success(db, s3, tmp_path):
    tid, user_id, job_id = _seed(db, s3)
    seen = {}

    async def fake_tailor(docx_path, jd_text):
        seen["docx_exists"] = Path(docx_path).is_file()
        seen["jd"] = jd_text
        pdf = tmp_path / "out.pdf"
        pdf.write_bytes(b"%PDF-1.4 tailored")
        return TailorOutcome(str(pdf), resume_score=65, new_resume_score=82,
                             job_match_summary="surfaced dbt", cloud="aws",
                             company_name="Acme Corp")

    handled = await process_once(db, s3, fake_tailor, str(tmp_path / "scratch"))
    assert handled == tid
    assert seen["docx_exists"] is True            # base.docx was downloaded for the tailor
    assert "dbt" in seen["jd"]                     # JD passed through

    row = repo.lookup_tailored(db, user_id, job_id)
    assert row["status"] == "ready"
    assert row["resume_score"] == 65 and row["new_resume_score"] == 82
    assert row["cloud"] == "aws"
    assert row["tailored_asset_id"] is not None

    with db.cursor() as cur:  # employer name backfilled onto the shared job row
        cur.execute("SELECT company FROM jobs WHERE job_id = %s", (job_id,))
        assert cur.fetchone()["company"] == "Acme Corp"

    tkey = keys.tailored_resume_key(user_id, job_id, "pdf")
    assert s3.get_bytes(tkey) == b"%PDF-1.4 tailored"
    # scratch cleaned up
    assert not (tmp_path / "scratch" / str(tid)).exists()


@pytest.mark.asyncio
async def test_tailor_backfills_the_job_title(db, s3, tmp_path):
    """Manually added jobs have no title — only `search` supplies one, and JD capture
    cannot (the proxy returns visible text, not the page title). The tailor agent
    already reads the role out of the JD, so the first tailoring fills it in."""
    tid, user_id, job_id = _seed(db, s3)
    with db.cursor() as cur:  # as `jobs add` leaves it
        cur.execute("UPDATE jobs SET title = NULL WHERE job_id = %s", (job_id,))
    db.commit()

    async def fake_tailor(docx_path, jd_text):
        pdf = tmp_path / "out.pdf"
        pdf.write_bytes(b"%PDF-1.4")
        return TailorOutcome(str(pdf), 60, 80, "s", role="Senior Data Engineer")

    await process_once(db, s3, fake_tailor, str(tmp_path / "scratch"))
    with db.cursor() as cur:
        cur.execute("SELECT title FROM jobs WHERE job_id = %s", (job_id,))
        assert cur.fetchone()["title"] == "Senior Data Engineer"


@pytest.mark.asyncio
async def test_tailor_no_base_asset_marks_failed(db, s3, tmp_path):
    with db.cursor() as cur:
        cur.execute("INSERT INTO users (email) VALUES (%s) RETURNING user_id", ("n@e.co",))
        user_id = cur.fetchone()["user_id"]
    db.commit()
    job_id = repo.get_or_create_job(db, "https://example.com/jobs/2")
    tid = repo.enqueue_tailoring(db, user_id, job_id, None)  # no base asset

    async def fake_tailor(docx_path, jd_text):
        raise AssertionError("should not be called")

    await process_once(db, s3, fake_tailor, str(tmp_path / "scratch"))
    row = repo.lookup_tailored(db, user_id, job_id)
    assert row["status"] == "failed"
    assert "base resume" in row["error"]


@pytest.mark.asyncio
async def test_tailor_empty_queue(db, s3, tmp_path):
    async def fake_tailor(docx_path, jd_text):
        return TailorOutcome("x", 1, 2, "s")

    assert await process_once(db, s3, fake_tailor, str(tmp_path)) is None


@pytest.mark.skipif(not os.getenv("RUN_LLM_E2E"), reason="real LLM + LibreOffice; opt-in")
@pytest.mark.asyncio
async def test_real_tailor_e2e(tmp_path):
    """End-to-end real tailoring: needs OPENROUTER_API_KEY + LibreOffice + a base
    .docx at AI_ASSIST_BASE_DOCX. Run with RUN_LLM_E2E=1."""
    import shutil

    from worker import real_tailor

    src = os.environ["AI_ASSIST_BASE_DOCX"]
    docx = tmp_path / "base.docx"
    shutil.copyfile(src, docx)
    outcome = await real_tailor(str(docx), "We need a data engineer with dbt and Airflow.")
    assert Path(outcome.pdf_path).is_file()
    assert 0 <= outcome.resume_score <= 100
    assert 0 <= outcome.new_resume_score <= 100


@pytest.mark.asyncio
async def test_real_tailor_reports_what_grounding_left_out(tmp_path, monkeypatch):
    """Terms the guard refused are the JD's asks the resume does not show; they go
    into the match summary `autoapply status` prints, so the gap is seen before
    applying."""
    import agents
    import word
    from models import TailoredResume
    from worker import real_tailor

    class FakeAgent:
        def __init__(self, doc_tools):
            self.refused_terms = ["Temporal", "GCP"]

        async def tailor_resume(self, jd):
            return TailoredResume(role="AI Engineer", company_name="Acme", cloud="aws",
                                  resume_score=62, new_resume_score=70,
                                  job_match_summary="Led with the eval harness.")

    async def fake_pdf(path):
        return str(tmp_path / "out.pdf")

    monkeypatch.setattr(agents, "ResumeTailorAgent", FakeAgent)
    monkeypatch.setattr(word, "convert_docx_to_pdf", fake_pdf)
    monkeypatch.setattr("tools.DocumentTools", lambda path: None)

    outcome = await real_tailor(str(tmp_path / "base.docx"), "JD")
    assert outcome.job_match_summary == (
        "Led with the eval harness. Not on the resume, left out: Temporal, GCP.")
