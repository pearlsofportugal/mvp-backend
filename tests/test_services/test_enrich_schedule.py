"""Daily Cloud Scheduler job for the enrich worker, and the lock that keeps overlapping runs apart."""
import importlib.util
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from app import enrich_worker
from app.core import run_lock

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "setup_enrich_worker.py"
SPEC = importlib.util.spec_from_file_location("setup_enrich_worker_sched", SCRIPT)
setup = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(setup)

ARGS = SimpleNamespace(project="proj", region="europe-west1", service="mvp-backend", job="mvp-enrich-worker",
                       time="08:30")


def _dry_run(fn, capsys, *, exists=False, args=ARGS):
    g = setup.Gcloud(apply=False)
    with patch.object(setup.Gcloud, "exists", return_value=exists), \
            patch("subprocess.run", side_effect=AssertionError("dry-run must not execute commands")):
        fn(g, args)
    return capsys.readouterr().out


class TestCron:
    @pytest.mark.parametrize(("hhmm", "cron"), [("08:30", "30 8 * * *"), ("00:05", "5 0 * * *"), ("23:59", "59 23 * * *")])
    def test_daily_cron(self, hhmm, cron):
        assert setup.cron_for(hhmm) == cron

    @pytest.mark.parametrize("bad", ["", "8", "24:00", "08:60", "ab:cd", "08-30"])
    def test_invalid_times_are_refused(self, bad):
        with pytest.raises(SystemExit):
            setup.cron_for(bad)


class TestSchedule:
    def test_creates_the_scheduler_job_that_starts_the_cloud_run_job(self, capsys):
        out = _dry_run(setup.schedule_job, capsys)
        assert "scheduler jobs create http daily-ai-enrichment" in out
        assert '--schedule 30 8 * * *' in out and "--time-zone Europe/Lisbon" in out
        assert ("--uri https://europe-west1-run.googleapis.com/apis/run.googleapis.com/v1/namespaces/proj"
                "/jobs/mvp-enrich-worker:run") in out
        assert "--http-method POST" in out
        assert "--oauth-service-account-email mvp-tasks-invoker@proj.iam.gserviceaccount.com" in out
        assert "gcloud scheduler jobs run daily-ai-enrichment" in out  # how to test it right away

    def test_an_existing_scheduler_job_is_updated_not_recreated(self, capsys):
        out = _dry_run(setup.schedule_job, capsys, exists=True)
        assert "scheduler jobs update http daily-ai-enrichment" in out
        assert "scheduler jobs create" not in out

    def test_a_custom_time_is_used(self, capsys):
        out = _dry_run(setup.schedule_job, capsys, args=SimpleNamespace(**{**vars(ARGS), "time": "09:15"}))
        assert "--schedule 15 9 * * *" in out

    def test_invoker_may_only_run_this_one_job(self, capsys):
        out = _dry_run(setup.schedule_job, capsys)
        binding = next(line for line in out.splitlines() if "add-iam-policy-binding" in line)
        assert "run jobs add-iam-policy-binding mvp-enrich-worker" in binding
        assert "--role roles/run.invoker" in binding
        assert "projects add-iam-policy-binding" not in out  # never project-wide
        assert "roles/editor" not in out and "roles/owner" not in out

    def test_unschedule_deletes_only_the_scheduler_job(self, capsys):
        out = _dry_run(setup.unschedule_job, capsys, exists=True)
        assert "scheduler jobs delete daily-ai-enrichment" in out
        assert "run jobs delete" not in out

    def test_unschedule_without_a_scheduler_job_is_a_no_op(self, capsys):
        out = _dry_run(setup.unschedule_job, capsys, exists=False)
        assert "nothing to remove" in out and "delete" not in out.replace("Remove the daily", "")


class _Conn:
    """Records the SQL a run lock sends; scalar() answers pg_try_advisory_lock."""

    def __init__(self, answer=True, fail=False):
        self.answer, self.fail, self.statements, self.closed = answer, fail, [], False

    async def execution_options(self, **kw):
        return self

    async def execute(self, stmt, params=None):
        if self.fail:
            raise RuntimeError("lock query failed")
        self.statements.append(str(stmt))
        return SimpleNamespace(scalar=lambda: self.answer)

    async def close(self):
        self.closed = True


def _pg_engine(conn):
    return SimpleNamespace(dialect=SimpleNamespace(name="postgresql"), connect=AsyncMock(return_value=conn))


class TestRunLock:
    def test_the_key_is_stable_per_name_and_differs_between_names(self):
        assert run_lock.lock_key("enrich_worker") == run_lock.lock_key("enrich_worker")
        assert run_lock.lock_key("enrich_worker") != run_lock.lock_key("other")

    async def test_non_postgres_databases_always_acquire(self):
        async with run_lock.single_run("x") as acquired:  # the sqlite test database
            assert acquired is True

    async def test_takes_the_lock_and_releases_it_afterwards(self):
        conn = _Conn(answer=True)
        with patch("app.database.engine", _pg_engine(conn)):
            async with run_lock.single_run("enrich_worker") as acquired:
                assert acquired is True
                assert conn.closed is False  # the connection holds the lock for the whole run
        assert "pg_try_advisory_lock" in conn.statements[0]
        assert "pg_advisory_unlock" in conn.statements[-1]
        assert conn.closed is True

    async def test_a_taken_lock_is_reported_and_not_unlocked(self):
        conn = _Conn(answer=False)
        with patch("app.database.engine", _pg_engine(conn)):
            async with run_lock.single_run("enrich_worker") as acquired:
                assert acquired is False
        assert not any("unlock" in s for s in conn.statements)  # it was never ours
        assert conn.closed is True

    async def test_the_lock_is_released_when_the_run_raises(self):
        conn = _Conn(answer=True)
        with patch("app.database.engine", _pg_engine(conn)), pytest.raises(ValueError):
            async with run_lock.single_run("enrich_worker"):
                raise ValueError("run failed")
        assert "pg_advisory_unlock" in conn.statements[-1] and conn.closed is True

    async def test_a_broken_lock_query_does_not_stop_the_work(self):
        conn = _Conn(fail=True)
        with patch("app.database.engine", _pg_engine(conn)):
            async with run_lock.single_run("enrich_worker") as acquired:
                assert acquired is True
        assert conn.closed is True


class TestWorkerIsGuarded:
    async def test_a_second_run_exits_without_touching_a_listing(self, capsys):
        run = AsyncMock(return_value={"enriched": 0, "skipped": 0, "failed": 0})
        conn = _Conn(answer=False)
        with patch("app.database.engine", _pg_engine(conn)), patch.object(enrich_worker, "run", run):
            assert await enrich_worker.run_locked([], ["pt"], False, 1, 0) is None
        run.assert_not_awaited()
        assert "another enrich_worker run is in progress" in capsys.readouterr().out

    async def test_the_first_run_does_the_work_with_its_arguments(self):
        counts = {"enriched": 2, "skipped": 0, "failed": 0}
        run = AsyncMock(return_value=counts)
        conn = _Conn(answer=True)
        with patch("app.database.engine", _pg_engine(conn)), patch.object(enrich_worker, "run", run):
            assert await enrich_worker.run_locked(["a"], ["pt"], False, 3, 10, include_stale=True) == counts
        run.assert_awaited_once_with(["a"], ["pt"], False, 3, 10, include_stale=True)
        assert "pg_advisory_unlock" in conn.statements[-1]

    def test_a_skipped_run_is_a_clean_exit(self, monkeypatch):
        monkeypatch.setattr("sys.argv", ["enrich_worker"])
        with patch.object(enrich_worker, "run_locked", AsyncMock(return_value=None)):
            enrich_worker.main()  # must neither raise nor SystemExit(1)

    def test_a_run_where_nothing_worked_still_fails_the_execution(self, monkeypatch):
        monkeypatch.setattr("sys.argv", ["enrich_worker"])
        with patch.object(enrich_worker, "run_locked", AsyncMock(return_value={"enriched": 0, "skipped": 0, "failed": 3})):
            with pytest.raises(SystemExit) as exc:
                enrich_worker.main()
        assert exc.value.code == 1

    def test_the_default_scheduled_run_includes_stale_listings(self, monkeypatch):
        monkeypatch.setattr("sys.argv", ["enrich_worker"])
        run_locked = AsyncMock(return_value={"enriched": 1, "skipped": 0, "failed": 0})
        with patch.object(enrich_worker, "run_locked", run_locked):
            enrich_worker.main()
        assert run_locked.await_args.kwargs["include_stale"] is True
        monkeypatch.setattr("sys.argv", ["enrich_worker", "--skip-stale"])
        with patch.object(enrich_worker, "run_locked", run_locked):
            enrich_worker.main()
        assert run_locked.await_args.kwargs["include_stale"] is False
