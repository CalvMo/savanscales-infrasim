from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from infrasim.api.app import create_app
from infrasim.cli import main
from infrasim.persistence.db import Repository
from infrasim.schedules import ReportSchedule, ReportScheduler, ScheduleError

T0 = datetime(2030, 1, 1, tzinfo=timezone.utc)
PAIR = ["baseline", "db-primary-outage"]


def make(repo=None, **kw):
    repo = repo or Repository("sqlite://")
    sch = ReportScheduler(repo)
    sch.upsert(ReportSchedule(name="nightly", scenarios=PAIR, interval_s=3600, **kw), now=T0)
    return repo, sch


def test_validation():
    with pytest.raises(ValidationError):
        ReportSchedule(name="x", scenarios=["baseline"])
    with pytest.raises(ValidationError):
        ReportSchedule(name="x", scenarios=["baseline", "baseline"])
    with pytest.raises(ValidationError):
        ReportSchedule(name="x", scenarios=PAIR, formats=["docx"])
    with pytest.raises(ValidationError):
        ReportSchedule(name="bad name!", scenarios=PAIR)
    with pytest.raises(ScheduleError, match="unknown scenario"):
        ReportScheduler(Repository("sqlite://")).upsert(ReportSchedule(name="x", scenarios=["baseline", "nope"]))


def test_run_due_only_after_interval():
    repo, sch = make(formats=["html", "md"])
    assert sch.run_due(T0 + timedelta(minutes=59)) == {}
    done = sch.run_due(T0 + timedelta(hours=1))
    assert list(done) == ["nightly"] and len(done["nightly"]) == 2
    row = repo.get_schedule("nightly")
    assert row.run_count == 1 and row.last_error == "" and row.next_run_at.replace(tzinfo=timezone.utc) == T0 + timedelta(hours=2)
    assert sch.run_due(T0 + timedelta(hours=1, minutes=30)) == {}
    reports = repo.list_reports("nightly")
    assert {r.fmt for r in reports} == {"html", "md"} and all(len(repo.get_report(r.id).content) > 100 for r in reports)
    assert len(repo.list_runs()) == 2


def test_pdf_and_content_stored_as_bytes():
    repo, sch = make(formats=["pdf", "md"])
    sch.run_now("nightly", T0)
    by = {r.fmt: repo.get_report(r.id) for r in repo.list_reports()}
    assert by["pdf"].content.startswith(b"%PDF-") and b"# InfraSim comparison report" in by["md"].content


def test_retention_prunes_reports_and_orphan_runs():
    repo, sch = make(keep=2)
    for i in range(4):
        sch.run_now("nightly", T0 + timedelta(hours=i))
    assert len(repo.list_reports("nightly")) == 2
    kept_runs = {rid for r in repo.list_reports("nightly") for rid in r.run_ids}
    assert {r.id for r in repo.list_runs()} == kept_runs and len(kept_runs) == 4


def test_disabled_schedule_does_not_run_and_resume_reschedules():
    repo, sch = make()
    sch.set_enabled("nightly", False, now=T0)
    assert repo.get_schedule("nightly").next_run_at is None and sch.run_due(T0 + timedelta(days=1)) == {}
    sch.set_enabled("nightly", True, now=T0 + timedelta(days=1))
    assert list(sch.run_due(T0 + timedelta(days=1, hours=2))) == ["nightly"]


def test_failure_is_recorded_and_does_not_block_others():
    repo, sch = make()
    sch.upsert(ReportSchedule(name="ok-job", scenarios=PAIR, interval_s=3600), now=T0)
    row = repo.get_schedule("nightly")
    repo.update_schedule("nightly", definition={**row.definition, "scenarios": ["baseline", "ghost"]})
    done = sch.run_due(T0 + timedelta(hours=2))
    assert done["nightly"] == [] and "ghost" in repo.get_schedule("nightly").last_error
    assert len(done["ok-job"]) == 1 and repo.get_schedule("ok-job").last_error == ""


def test_vary_seed_changes_runs():
    repo, sch = make(vary_seed=True)
    sch.run_now("nightly", T0)
    sch.run_now("nightly", T0 + timedelta(hours=1))
    seeds = [r.seed for r in repo.list_runs()]
    assert sorted(seeds) == [42, 42, 43, 43]  # one seed per execution, shared by all scenarios so they stay comparable


def test_deterministic_runs_give_identical_checksums():
    repo, sch = make()
    sch.run_now("nightly", T0)
    sch.run_now("nightly", T0 + timedelta(hours=1))
    runs = repo.list_runs()
    assert runs[0].checksum == runs[2].checksum and runs[1].checksum == runs[3].checksum


def test_background_thread_runs_due_jobs():
    repo = Repository("sqlite://")
    sch = ReportScheduler(repo, poll_s=0.05)
    sch.upsert(ReportSchedule(name="fast", scenarios=PAIR, interval_s=1))
    sch.start()
    try:
        import time
        deadline = time.time() + 15
        while time.time() < deadline and not repo.list_reports("fast"):
            time.sleep(0.1)
    finally:
        sch.stop()
    assert repo.list_reports("fast")


def test_api_lifecycle():
    with TestClient(create_app("sqlite://", "baseline", scheduler=False)) as c:
        body = {"name": "daily", "scenarios": PAIR, "interval_s": 600, "formats": ["md", "pdf"]}
        r = c.post("/api/schedules", json=body)
        assert r.status_code == 201 and r.json()["next_run_at"] and r.json()["run_count"] == 0
        assert c.post("/api/schedules", json={**body, "scenarios": ["baseline", "ghost"]}).status_code == 422
        assert c.post("/api/schedules", json={**body, "scenarios": ["baseline"]}).status_code == 422
        gen = c.post("/api/schedules/daily/run").json()
        assert [g["format"] for g in gen] == ["md", "pdf"] and gen[1]["size_bytes"] > 1000
        dl = c.get(f"/api/reports/{gen[1]['id']}/download")
        assert dl.content.startswith(b"%PDF-") and "daily-" in dl.headers["content-disposition"]
        assert c.get(f"/api/reports/{gen[0]['id']}/download").text.startswith("# InfraSim")
        assert len(c.get("/api/reports?schedule=daily").json()) == 2 and c.get("/api/schedules").json()[0]["run_count"] == 1
        assert c.post("/api/schedules/daily/enabled?value=false").json()["enabled"] is False
        assert c.post("/api/schedules/nope/run").status_code == 404 and c.get("/api/reports/999/download").status_code == 404
        assert c.delete("/api/schedules/daily").status_code == 204 and c.get("/api/reports").json() == []
        assert c.delete("/api/schedules/daily").status_code == 404


def test_ui_partials():
    with TestClient(create_app("sqlite://", "baseline", scheduler=False)) as c:
        assert "No schedules yet" in c.get("/ui/schedules").text
        r = c.post("/ui/schedules", data={"name": "ui-job", "scenarios": PAIR, "interval_min": "30", "formats": ["html"], "keep": "3"})
        assert "ui-job" in r.text and "saved" in r.text
        assert "Scheduled reports" in c.get("/").text
        r = c.post("/ui/schedules/ui-job/run")
        assert "/api/reports/" in r.text and "ran" in r.text
        assert "Resume" in c.post("/ui/schedules/ui-job/toggle").text
        assert "sev-3" in c.post("/ui/schedules", data={"name": "bad", "scenarios": ["baseline"]}).text
        assert "No schedules yet" in c.post("/ui/schedules/ui-job/delete").text


def test_cli_run_schedules(tmp_path, capsys):
    db = f"sqlite:///{tmp_path / 't.db'}"
    ReportScheduler(Repository(db)).upsert(ReportSchedule(name="cli-job", scenarios=PAIR, formats=["md"]))
    main(["run-schedules", "--db", db])
    assert "no schedules due" in capsys.readouterr().out
    main(["run-schedules", "--name", "cli-job", "--out-dir", str(tmp_path / "out"), "--db", db])
    files = list((tmp_path / "out").glob("cli-job-*.md"))
    assert len(files) == 1 and "InfraSim comparison report" in files[0].read_text(encoding="utf-8")
