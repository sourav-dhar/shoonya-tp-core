import pytest

from hubio import app as hubio_app
from hubio import contract, tasks

KEY = "0123456789ab4def8123456789abcdef"


def test_celery_configuration():
    conf = hubio_app.app.conf
    assert conf.task_default_queue == "hubio"
    assert conf.task_acks_late is True
    assert conf.worker_prefetch_multiplier == 1
    assert conf.worker_concurrency == 1
    assert conf.task_ignore_result is True
    assert conf.result_backend is None
    assert list(conf.accept_content) == ["json"]
    assert conf.task_serializer == "json"


def test_an_unfinished_job_is_not_redelivered_early_and_does_not_share_the_django_workers_bookkeeping():
    """With acks_late the Redis transport hands an unacknowledged message out again after the visibility timeout (1 h
    by default), and every worker on the same Redis restores what it finds in the shared `unacked` keys."""
    options = hubio_app.app.conf.broker_transport_options
    assert options["visibility_timeout"] >= 3 * 3600
    assert {options["unacked_key"], options["unacked_index_key"], options["unacked_mutex_key"]} == {
        "hubio_unacked",
        "hubio_unacked_index",
        "hubio_unacked_mutex",
    }


def test_a_job_is_stopped_before_redis_would_hand_it_out_again():
    conf = hubio_app.app.conf
    assert conf.task_soft_time_limit == 2 * 3600
    assert conf.task_soft_time_limit < conf.task_time_limit < conf.broker_transport_options["visibility_timeout"]


def test_the_broker_comes_from_the_environment():
    assert hubio_app.broker_url({"CELERY_BROKER_URL": "redis://elsewhere:6379/1"}) == "redis://elsewhere:6379/1"
    assert hubio_app.broker_url({}) == "redis://redis:6379"


def test_the_tasks_of_hub_io():
    hubio_app.app.loader.import_default_modules()
    own = sorted(name for name in hubio_app.app.tasks if name.startswith("hubio."))
    assert own == [
        "hubio.fetch", "hubio.inspect", "hubio.ping", "hubio.preview", "hubio.push", "hubio.set_visibility",
    ]


def test_ping_writes_the_heartbeat_with_a_60_second_expiry(monkeypatch, redis_fake):
    monkeypatch.setattr(tasks, "redis_client", lambda: redis_fake)
    tasks.ping()
    assert float(redis_fake.data["hubio:heartbeat"]) > 0
    assert redis_fake.expiry["hubio:heartbeat"] == 60


@pytest.fixture
def sent(monkeypatch):
    calls = []
    monkeypatch.setattr(hubio_app.app, "send_task", lambda name, args=None, **options: calls.append((name, args, options)))
    return calls


def test_send_back_uses_the_django_queue(sent):
    hubio_app.send_back("hub.tasks.heartbeat", [7])
    assert sent == [("hub.tasks.heartbeat", [7], {"queue": "default"})]


@pytest.mark.parametrize(
    "name, args",
    [("hub.tasks.unknown", [1]), ("hubio.ping", []), ("hub.tasks.heartbeat", []), ("hub.tasks.heartbeat", ["7"])],
)
def test_send_back_refuses_what_the_contract_does_not_allow(sent, name, args):
    with pytest.raises(contract.ContractError):
        hubio_app.send_back(name, args)
    assert sent == []
