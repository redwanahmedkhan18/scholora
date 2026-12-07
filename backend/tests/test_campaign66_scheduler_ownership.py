"""Campaign 66 — who actually owns the schedule, and whether a queue has a consumer.

Both defects here are the same mistake in different clothes: the application answered from
*configuration* ("a broker URL is set") when the question was about *capability* ("is anything
going to run this?").

**D-1 — the production opt-in was inert.** ``scheduler_mode()`` checked ``celery_app`` first, and
``CELERY_BROKER_URL`` is *required* in production (readiness fails without it), so every
production deployment reported ``"celery"`` and ``start_scheduler()`` returned ``False`` — even
with ``ALLOW_IN_PROCESS_SCHEDULER_IN_PRODUCTION=true``. Reproduced exactly:

    celery_app built : True
    ALLOW_IN_PROCESS... : True
    scheduler_mode() : celery          <-- should be in-process
    start_scheduler(): False

Observed consequence in production: ``knowledge_chunks``, ``source_checks`` and ``monitor_jobs``
were all empty while readiness was green, because none of the 8 scheduled jobs had ever run. A
Free hosting plan cannot run a background worker at all (Render background workers start at a paid
instance type), so the opt-in is the only Free-compatible mechanism and it has to work.

**D-2 — "queued" did not mean "will be processed".** ``POST /admin/embeddings/reindex`` returned
``queued: true`` whenever ``send_task`` did not raise. A Redis broker accepts a message with no
consumer, so on a single-service deployment the admin was told the corpus was rebuilding and
nothing happened. The endpoint now asks :func:`separate_worker_expected` and, when there is no
worker, does the work itself instead of lying.
"""
from __future__ import annotations

import pytest
from app.core.config import settings
from app.services import tasks


# ------------------------------------------------------------------ helpers
class _RecordingScheduler:
    """Stand-in for the real thread so a test never starts a live timer."""

    instances: list["_RecordingScheduler"] = []

    def __init__(self) -> None:
        self.started = False
        _RecordingScheduler.instances.append(self)

    def start(self) -> None:
        self.started = True

    def stop(self) -> None:
        self.started = False


@pytest.fixture
def no_live_thread(monkeypatch):
    _RecordingScheduler.instances = []
    monkeypatch.setattr(tasks, "_Scheduler", _RecordingScheduler)
    monkeypatch.setattr(tasks, "_scheduler", None)
    yield _RecordingScheduler
    monkeypatch.setattr(tasks, "_scheduler", None)


@pytest.fixture
def broker_present(monkeypatch):
    """A built Celery app, i.e. ``CELERY_BROKER_URL`` is configured (as production requires)."""

    class _App:
        conf = {}

        def send_task(self, name, *a, **kw):        # pragma: no cover - only used by D-2 tests
            raise AssertionError(f"unexpected send_task({name})")

    monkeypatch.setattr(tasks, "celery_app", _App())


@pytest.fixture
def broker_absent(monkeypatch):
    monkeypatch.setattr(tasks, "celery_app", None)


# ---------------------------------------------------- D-1: schedule ownership
def test_the_production_opt_in_wins_over_a_configured_broker(monkeypatch, broker_present):
    """The regression: opt-in ``true`` + broker set used to yield ``"celery"`` and no scheduler."""
    monkeypatch.setattr(settings, "environment", "production", raising=False)
    monkeypatch.setattr(settings, "allow_in_process_scheduler_in_production", True, raising=False)
    monkeypatch.setattr(settings, "scheduler_enabled", True, raising=False)
    assert tasks.scheduler_mode() == "in-process"


def test_the_opt_in_actually_starts_the_scheduler(monkeypatch, broker_present, no_live_thread):
    monkeypatch.setattr(settings, "environment", "production", raising=False)
    monkeypatch.setattr(settings, "allow_in_process_scheduler_in_production", True, raising=False)
    monkeypatch.setattr(settings, "scheduler_enabled", True, raising=False)
    assert tasks.start_scheduler() is True
    assert no_live_thread.instances and no_live_thread.instances[0].started


def test_running_two_schedulers_is_announced(monkeypatch, broker_present, no_live_thread, caplog):
    """Opt-in *and* a broker can happen legitimately; two schedulers at once cannot.

    The failure it prevents - every reminder sent twice - shows up hours later in an inbox, so it
    has to be said at startup.
    """
    monkeypatch.setattr(settings, "environment", "production", raising=False)
    monkeypatch.setattr(settings, "allow_in_process_scheduler_in_production", True, raising=False)
    monkeypatch.setattr(settings, "scheduler_enabled", True, raising=False)
    with caplog.at_level("WARNING"):
        tasks.start_scheduler()
    assert any("runs twice" in r.message for r in caplog.records), caplog.text


def test_without_the_opt_in_production_still_leaves_the_schedule_to_celery(monkeypatch,
                                                                          broker_present,
                                                                          no_live_thread):
    """The default must not change: a deployment with a beat service keeps using it."""
    monkeypatch.setattr(settings, "environment", "production", raising=False)
    monkeypatch.setattr(settings, "allow_in_process_scheduler_in_production", False, raising=False)
    monkeypatch.setattr(settings, "scheduler_enabled", True, raising=False)
    assert tasks.scheduler_mode() == "celery"
    assert tasks.start_scheduler() is False
    assert not no_live_thread.instances


def test_the_opt_in_is_respected_only_in_production(monkeypatch, broker_present):
    """Locally, a configured broker still means Celery owns the schedule (unchanged behaviour)."""
    monkeypatch.setattr(settings, "environment", "development", raising=False)
    monkeypatch.setattr(settings, "allow_in_process_scheduler_in_production", True, raising=False)
    monkeypatch.setattr(settings, "scheduler_enabled", True, raising=False)
    assert tasks.scheduler_mode() == "celery"


def test_disabling_the_scheduler_disables_it_even_with_the_opt_in(monkeypatch, broker_present):
    monkeypatch.setattr(settings, "environment", "production", raising=False)
    monkeypatch.setattr(settings, "allow_in_process_scheduler_in_production", True, raising=False)
    monkeypatch.setattr(settings, "scheduler_enabled", False, raising=False)
    assert tasks.scheduler_mode() == "disabled"


def test_a_brokerless_non_production_deployment_runs_in_process(monkeypatch, broker_absent):
    monkeypatch.setattr(settings, "environment", "development", raising=False)
    monkeypatch.setattr(settings, "scheduler_enabled", True, raising=False)
    assert tasks.scheduler_mode() == "in-process"


# ------------------------------------------- D-1: is there a consumer for the queue?
def test_no_worker_is_expected_when_this_process_owns_the_schedule(monkeypatch, broker_present):
    monkeypatch.setattr(settings, "environment", "production", raising=False)
    monkeypatch.setattr(settings, "allow_in_process_scheduler_in_production", True, raising=False)
    monkeypatch.setattr(settings, "scheduler_enabled", True, raising=False)
    assert tasks.separate_worker_expected() is False


def test_a_worker_is_expected_when_celery_owns_the_schedule(monkeypatch, broker_present):
    monkeypatch.setattr(settings, "environment", "production", raising=False)
    monkeypatch.setattr(settings, "allow_in_process_scheduler_in_production", False, raising=False)
    monkeypatch.setattr(settings, "scheduler_enabled", True, raising=False)
    assert tasks.separate_worker_expected() is True


def test_no_broker_means_no_worker(monkeypatch, broker_absent):
    assert tasks.separate_worker_expected() is False


# ------------------------------------------------- D-2: the reindex endpoint
def test_reindex_runs_here_when_there_is_no_worker_to_consume_a_queue(client, auth, monkeypatch):
    """The exact production shape: broker configured, no worker, admin asks for a background job."""
    from app.api.v1.routers import admin_platform

    monkeypatch.setattr(tasks, "separate_worker_expected", lambda: False)
    monkeypatch.setattr(admin_platform.retrieval, "rebuild_index",
                        lambda db, **kw: {"total": 7, "embedded": 7})
    monkeypatch.setattr(admin_platform.retrieval, "embedding_drift", lambda db: {"drift": False})

    res = client.post("/api/v1/admin/embeddings/reindex", headers=auth)
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["queued"] is False, "an unprocessed queue is not a queued job"
    assert body["result"] == {"total": 7, "embedded": 7}
    assert "ran in this request" in (body["detail"] or "")


def test_reindex_still_queues_when_a_worker_exists(client, auth, monkeypatch):
    from app.api.v1.routers import admin_platform

    class _Result:
        id = "task-123"

    class _App:
        def send_task(self, name):
            assert name == "scholara.reindex_knowledge"
            return _Result()

    monkeypatch.setattr(tasks, "separate_worker_expected", lambda: True)
    monkeypatch.setattr(tasks, "celery_app", _App())
    monkeypatch.setattr(admin_platform.retrieval, "rebuild_index",
                        lambda db, **kw: pytest.fail("must not run inline when a worker exists"))

    res = client.post("/api/v1/admin/embeddings/reindex", headers=auth)
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["queued"] is True and body["task_id"] == "task-123"


def test_reindex_reports_an_unreachable_broker_honestly(client, auth, monkeypatch):
    from app.api.v1.routers import admin_platform

    class _App:
        def send_task(self, name):
            raise ConnectionError("redis refused")

    monkeypatch.setattr(tasks, "separate_worker_expected", lambda: True)
    monkeypatch.setattr(tasks, "celery_app", _App())
    monkeypatch.setattr(admin_platform.retrieval, "rebuild_index",
                        lambda db, **kw: pytest.fail("must not silently run inline"))

    res = client.post("/api/v1/admin/embeddings/reindex", headers=auth)
    body = res.json()
    assert body["queued"] is False
    assert "nothing was queued" in body["detail"]
    # The driver's own message must not reach the client: it can carry the broker URL.
    assert "redis refused" not in res.text
