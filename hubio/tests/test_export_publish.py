"""Publishing a pushed version (card P5-3b): the gate is set and read back before anyone else can see the repository,
and a change that cannot be read back is undone. The Hub is made up (`fake_hub_repos.py`); `huggingface_hub` itself runs
unchanged behind the egress guard. Every token here is made up."""

import json
import logging
import time

import httpx2
import pytest

from hubio import contract, egress, publish, tasks

from conftest import FakeRedis, Resolver
from fake_hub_repos import Repo
from test_export_push import REPO, TOKEN, Push

PUBLICATION = 41
SOURCE = "HuggingFaceFW/fineweb-2"
SOURCES = [{"repo_id": SOURCE, "license": "odc-by"}]


class Publish(Push):
    """A version that was pushed, its public source, and what hub-io answers to a publication."""

    def __init__(self, monkeypatch, root):
        super().__init__(monkeypatch, root)
        self.commit_sha = self.done()["commit_sha"]
        self.hub.repos[SOURCE.lower()] = Repo(SOURCE, private=False, license="odc-by")
        self.hub.allow_visibility = True
        self.redis = FakeRedis()
        monkeypatch.setattr(tasks, "redis_client", lambda: self.redis)
        monkeypatch.setattr(
            tasks, "new_anonymous_http",
            lambda: egress.HubHttp(transport=self.hub.transport, resolve=Resolver(), sleep=lambda seconds: None),
        )
        self.forget()

    def forget(self):
        self.hub.calls.clear()
        self.hub.requests.clear()
        self.hub.settings.clear()

    def source(self):
        return self.hub.repo(SOURCE)

    def message(self, **changes):
        message = {"publication_id": PUBLICATION, "repo_id": REPO, "version": 1, "commit_sha": self.commit_sha,
                   "visibility": "gated", "community": False, "sources": SOURCES,
                   "not_after": int(time.time()) + 600}
        message.update(changes)
        return message

    def publish(self, **changes):
        self.sent.clear()
        tasks.set_visibility(self.message(**changes))
        (answer,) = self.sent
        return answer

    def changed(self, **changes):
        assert self.publish(**changes) == ("hub.tasks.visibility_changed", [PUBLICATION])

    def refused(self, **changes):
        name, args = self.publish(**changes)
        assert name == "hub.tasks.visibility_failed", (name, args)
        assert args[0] == PUBLICATION
        return args[1], args[2]

    def state(self):
        return self.repo().private, self.repo().gated


@pytest.fixture
def hub(monkeypatch, tmp_path):
    yield Publish(monkeypatch, tmp_path)
    egress.install_guard()


def test_gated_the_gate_is_set_and_read_back_before_the_repository_opens(hub):
    seen = []

    def watch(request):
        seen.append((json.loads(request.content), hub.state()))

    hub.hub.hooks["settings"] = watch
    hub.changed()
    assert hub.state() == (False, "manual")
    assert seen == [({"gated": "manual"}, (True, False)), ({"visibility": "public"}, (True, "manual"))]
    calls = hub.hub.calls
    first, second = [at for at, call in enumerate(calls) if call == "settings"]
    assert "info" in calls[first:second] and "info" in calls[second:], calls


def test_public_takes_the_gate_away_first(hub):
    hub.repo().gated = "manual"
    hub.changed(visibility="public")
    assert hub.state() == (False, False)
    assert hub.hub.settings == [{"gated": False}, {"visibility": "public"}]


def test_a_gate_the_owner_switched_off_is_set_again(hub):
    hub.changed(community=True)
    hub.repo().gated = False  # switched off on the Hub, the repository still public
    hub.forget()
    hub.changed(community=True)
    assert hub.state() == (False, "manual") and hub.hub.settings == [{"gated": "manual"}]


def test_what_is_published_already_is_left_as_it_is(hub):
    hub.changed()
    hub.forget()
    hub.changed()
    hub.changed(not_after=0)  # the answer was lost and the message came again, old by now
    assert hub.hub.settings == [] and hub.state() == (False, "manual")


def test_community_texts_never_go_out_without_a_gate(hub):
    assert hub.refused(visibility="public", community=True) == ("internal", False)
    assert hub.hub.settings == [] and hub.state() == (True, False)


@pytest.mark.parametrize("answer", [
    lambda request: httpx2.Response(200, json={}),  # accepted and not done
    lambda request: httpx2.Response(400, json={"error": "private repositories cannot be gated"}),
])
def test_without_the_gate_the_repository_is_never_opened(hub, answer):
    hub.hub.hooks["settings"] = answer
    assert hub.refused(community=True) == ("gate_failed", False)
    assert hub.state() == (True, False)
    sent = [json.loads(r.content) for r in hub.hub.requests if r.url.path.endswith("/settings")]
    assert sent and all("visibility" not in body for body in sent)


def test_a_gate_that_is_gone_once_the_repository_is_open_closes_it_again(hub):
    def drop(request):
        if json.loads(request.content) == {"visibility": "public"}:
            hub.repo().gated = False

    hub.hub.hooks["settings"] = drop
    assert hub.refused(community=True) == ("gate_failed", False)
    assert hub.repo().private is True
    assert hub.hub.settings[-1] == {"visibility": "private"}


def lose(hub, body):
    """The settings call with this body is done; nothing comes back."""
    settings = hub.hub._settings

    def lost(repo, request):
        settings(repo, request)
        if json.loads(request.content) == body:
            raise httpx2.ReadError("connection reset")
        return httpx2.Response(200, json={})

    hub.hub._settings = lost


def test_a_change_whose_answer_never_came_is_undone(hub):
    lose(hub, {"visibility": "public"})
    assert hub.refused() == ("network", False)
    assert hub.repo().private is True


@pytest.mark.parametrize("answer", [
    lambda request: httpx2.Response(500, content=b"{}"),
    lambda request: httpx2.Response(200, json={}),
])
def test_a_repository_that_cannot_be_closed_again_may_be_open(hub, answer):
    def stuck(request):
        body = json.loads(request.content)
        if body == {"visibility": "public"}:
            hub.repo().private = False
            return httpx2.Response(500, content=b"{}")
        if body == {"visibility": "private"}:
            return answer(request)

    hub.hub.hooks["settings"] = stuck
    code, may_be_public = hub.refused()
    assert code == "network" or code == "visibility_failed"
    assert may_be_public is True and hub.repo().private is False


def test_a_visibility_the_hub_does_not_change_is_a_failure(hub):
    def ignore(request):
        if "visibility" in json.loads(request.content):
            return httpx2.Response(200, json={})

    hub.hub.hooks["settings"] = ignore
    assert hub.refused() == ("visibility_failed", False)
    assert hub.repo().private is True


@pytest.mark.parametrize("what", ["a commit on top", "another commit asked", "the tag moved", "no tag"])
def test_only_the_commit_that_was_pushed_is_published(hub, what):
    changes = {}
    if what == "a commit on top":
        hub.repo().files["notes.txt"] = b"added by hand"
        hub.repo().commit("edit")
    elif what == "another commit asked":
        changes["commit_sha"] = "e" * 40
    elif what == "the tag moved":
        hub.repo().tags["shoonya-export-1"] = "e" * 40
    else:
        hub.repo().tags.clear()
    assert hub.refused(**changes) == ("repo_changed", False)
    assert hub.hub.settings == [] and hub.repo().private is True


def test_a_commit_that_arrives_while_it_opens_closes_it_again(hub):
    def meanwhile(request):
        if json.loads(request.content) == {"visibility": "public"}:
            hub.repo().commit("meanwhile")

    hub.hub.hooks["settings"] = meanwhile
    assert hub.refused() == ("repo_changed", False)
    assert hub.repo().private is True


@pytest.mark.parametrize("what", ["gone", "moved"])
def test_a_repository_that_is_gone_or_moved(hub, what):
    if what == "gone":
        del hub.hub.repos[REPO]
        assert hub.refused() == ("not_accessible", False)
    else:
        hub.repo().id = "other-space/renamed"
        assert hub.refused() == ("repo_not_ours", False)
    assert hub.hub.settings == [] and hub.hub.made("create") == 0


# ---- the sources, asked again ----


@pytest.mark.parametrize("change", [
    dict(license="cc-by-nc-4.0"), dict(license=None), dict(license=["odc-by", "other"]), dict(private=True),
    dict(gated="auto"), dict(gated="manual"),
])
def test_a_source_that_changed_since_the_build_stops_it(hub, change):
    for name, value in change.items():
        setattr(hub.source(), name, value)
    assert hub.refused() == ("source_changed", False)
    assert hub.hub.settings == [] and hub.state() == (True, False)


def test_a_source_that_is_gone(hub):
    del hub.hub.repos[SOURCE.lower()]
    assert hub.refused() == ("source_changed", False)


def test_a_source_that_cannot_be_asked(hub):
    hub.hub.hooks["public_info"] = lambda request: httpx2.Response(503, content=b"{}")
    assert hub.refused() == ("source_unreachable", False)
    assert hub.hub.settings == []


def test_several_licences_compare_as_a_set(hub):
    hub.source().license = ["ODC-BY", "cc0-1.0"]
    hub.changed(sources=[{"repo_id": SOURCE, "license": "cc0-1.0, odc-by"}])


def test_the_sources_are_asked_without_a_token(hub, monkeypatch):
    monkeypatch.setenv("HUB_READ_TOKEN", "made-up-read-token")
    hub.changed()
    asked = [r for r in hub.hub.requests if r.url.path == f"/api/datasets/{SOURCE}"]
    assert asked and not any("authorization" in r.headers or "cookie" in r.headers for r in asked)
    others = [r for r in hub.hub.requests if r.url.path != f"/api/datasets/{SOURCE}"]
    assert all(r.headers["authorization"] == f"Bearer {TOKEN}" for r in others)


def test_a_published_repository_whose_source_changed_says_that_it_is_open(hub):
    hub.changed()
    hub.source().license = "cc-by-nc-4.0"
    hub.forget()
    assert hub.refused(visibility="public") == ("source_changed", True)
    assert hub.hub.settings == []


# ---- a gate that was taken away for "public" comes back when anything fails ----


def open_and_gated(hub):
    """A repository published as gated, approved by hand: what a later "public" starts from."""
    hub.changed()
    hub.forget()


def after_the_gate_is_off(hub, what):
    def hook(request):
        if json.loads(request.content) == {"gated": False}:
            return what()

    hub.hub.hooks["settings"] = hook


def test_a_commit_that_arrives_while_the_gate_comes_off_brings_it_back(hub):
    open_and_gated(hub)
    after_the_gate_is_off(hub, lambda: hub.repo().commit("by hand") and None)
    assert hub.refused(visibility="public") == ("repo_changed", True)
    assert hub.state() == (False, "manual")
    assert hub.hub.settings == [{"gated": False}, {"gated": "manual"}]


def test_a_read_back_that_fails_once_brings_the_gate_back(hub):
    open_and_gated(hub)
    failed = []

    def once(request):
        if hub.hub.settings and not failed:
            failed.append(True)
            raise httpx2.ConnectError("down")

    hub.hub.hooks["info"] = once
    assert hub.refused(visibility="public") == ("network", True)
    assert hub.state() == (False, "manual")


def test_a_hub_that_stops_answering_reads_is_closed_as_far_as_it_goes(hub):
    open_and_gated(hub)

    def down(request):
        if hub.hub.settings:
            raise httpx2.ConnectError("down")

    hub.hub.hooks["info"] = down
    assert hub.refused(visibility="public") == ("network", True)
    assert {"gated": "manual"} in hub.hub.settings and {"visibility": "private"} in hub.hub.settings
    assert hub.repo().private is True and hub.repo().gated == "manual"


def test_a_removal_of_the_gate_whose_answer_never_came_is_undone(hub):
    open_and_gated(hub)
    lose(hub, {"gated": False})
    assert hub.refused(visibility="public") == ("network", True)
    assert hub.state() == (False, "manual")


def test_a_gate_that_does_not_come_back_makes_the_repository_private(hub):
    open_and_gated(hub)

    def stuck(request):
        body = json.loads(request.content)
        if body == {"gated": False}:
            hub.repo().commit("by hand")
        elif body == {"gated": "manual"}:
            return httpx2.Response(200, json={})  # accepted and not done

    hub.hub.hooks["settings"] = stuck
    assert hub.refused(visibility="public") == ("repo_changed", False)
    assert hub.repo().private is True


def test_the_gate_is_not_taken_away_for_a_message_that_grew_old(hub, monkeypatch):
    open_and_gated(hub)
    real, late = time.time, []
    hub.hub.hooks["public_info"] = lambda request: late.append(3600)  # asking the sources took an hour
    monkeypatch.setattr(publish.time, "time", lambda: real() + sum(late))
    assert hub.refused(visibility="public") == ("expired", True)
    assert hub.hub.settings == [] and hub.state() == (False, "manual")


def test_a_private_repository_keeps_its_gate_when_public_fails(hub):
    hub.repo().gated = "manual"

    def stuck(request):
        if json.loads(request.content) == {"visibility": "public"}:
            return httpx2.Response(200, json={})

    hub.hub.hooks["settings"] = stuck
    assert hub.refused(visibility="public") == ("visibility_failed", False)
    assert hub.state() == (True, "manual")


# ---- delivered again after the process died ----


class Died(BaseException):
    """The process is gone: nothing of this delivery runs any more."""


def die(hub, monkeypatch, body, **changes):
    """A delivery that dies right after the settings call with `body` was done."""
    settings = hub.hub._settings

    def killed(repo, request):
        settings(repo, request)
        if json.loads(request.content) == body:
            raise Died()
        return httpx2.Response(200, json={})

    with monkeypatch.context() as patch:
        patch.setattr(publish._Publication, "undo", lambda self: None)
        hub.hub._settings = killed
        with pytest.raises(Died):
            hub.publish(**changes)
    hub.hub._settings = settings
    hub.forget()
    assert hub.redis.data, "nothing says that a change had begun"


def test_delivered_again_after_the_gate_came_off_and_the_head_moved(hub, monkeypatch):
    open_and_gated(hub)
    die(hub, monkeypatch, {"gated": False}, visibility="public")
    hub.repo().commit("by hand")
    assert hub.refused(visibility="public") == ("repo_changed", True)
    assert hub.state() == (False, "manual") and not hub.redis.data


def test_delivered_again_after_the_repository_opened_and_a_source_changed(hub, monkeypatch):
    die(hub, monkeypatch, {"visibility": "public"})
    hub.source().license = "cc-by-nc-4.0"
    assert hub.refused() == ("source_changed", False)
    assert hub.repo().private is True and not hub.redis.data


def test_delivered_again_and_old_with_the_gate_half_changed(hub, monkeypatch):
    hub.repo().gated = "manual"
    die(hub, monkeypatch, {"gated": False}, visibility="public")
    assert hub.state() == (True, False)
    assert hub.refused(visibility="public", not_after=0) == ("expired", False)
    assert hub.state() == (True, "manual")


def test_delivered_again_and_everything_was_done(hub, monkeypatch):
    die(hub, monkeypatch, {"visibility": "public"})
    hub.changed()
    assert hub.hub.settings == [] and hub.state() == (False, "manual") and not hub.redis.data


@pytest.mark.parametrize("how", ["the broker says so", "a change had begun"])
def test_delivered_again_and_the_first_read_fails(hub, monkeypatch, how):
    if how == "the broker says so":
        monkeypatch.setattr(tasks, "redelivered", lambda task: True)
    else:
        die(hub, monkeypatch, {"visibility": "public"})

    def down(request):
        raise httpx2.ConnectError("down")

    hub.hub.hooks["info"] = down
    assert hub.refused() == ("network", True)


def test_a_first_delivery_whose_first_read_fails_says_nothing_of_being_open(hub):
    def down(request):
        raise httpx2.ConnectError("down")

    hub.hub.hooks["info"] = down
    assert hub.refused() == ("network", False)


def test_nothing_is_left_behind_once_there_is_an_answer(hub):
    hub.changed()
    assert not hub.redis.data
    hub.hub.hooks["settings"] = lambda request: httpx2.Response(400, json={})
    hub.refused(visibility="public")
    assert not hub.redis.data


def test_the_broker_marks_a_message_delivered_again():
    task = tasks.set_visibility
    for info, expected in ((None, False), ({}, False), ({"redelivered": True}, True)):
        task.push_request(delivery_info=info)
        try:
            assert tasks.redelivered(task) is expected
        finally:
            task.pop_request()


# ---- what else is refused ----


def test_an_old_message_changes_nothing(hub):
    assert hub.refused(not_after=int(time.time()) - 1) == ("expired", False)
    assert hub.hub.settings == []


def test_a_namespace_outside_the_allow_list(hub):
    assert hub.refused(repo_id="someone-else/keep-or-drop") == ("namespace_refused", False)
    assert hub.hub.requests == []


def test_without_the_write_token(hub, monkeypatch):
    monkeypatch.delenv("HUB_WRITE_TOKEN")
    monkeypatch.setenv("HUB_READ_TOKEN", TOKEN)
    assert hub.refused() == ("no_token", False)
    assert hub.hub.requests == []


def test_a_wrong_token(hub, monkeypatch):
    monkeypatch.setenv("HUB_WRITE_TOKEN", "made-up-old-token")
    assert hub.refused() == ("not_accessible", False)


def echo(status):
    body = json.dumps({"error": f"bad token Bearer {TOKEN} {TOKEN}"}).encode()
    return lambda request: httpx2.Response(status, headers={"x-error-message": f"token {TOKEN}"}, content=body)


def boom(kind):
    def raise_it(request):
        raise kind(f"cannot with Bearer {TOKEN}")

    return raise_it


@pytest.mark.parametrize("call", ["info", "refs", "settings", "public_info"])
@pytest.mark.parametrize("answer", [echo(401), echo(403), echo(400), boom(httpx2.ConnectError), boom(RuntimeError)],
                         ids=["401", "403", "400", "connect", "runtime"])
def test_the_token_never_leaves_in_answers_or_logs(hub, caplog, call, answer, monkeypatch):
    caplog.set_level(logging.DEBUG)
    monkeypatch.setattr("time.sleep", lambda seconds: None)
    hub.hub.hooks[call] = answer
    name, args = hub.publish()
    assert name == "hub.tasks.visibility_failed", (name, args)
    assert TOKEN not in json.dumps(hub.sent) + caplog.text


def test_the_task_and_its_answers_are_in_the_contract():
    assert "hubio.set_visibility" in contract.TO_HUBIO
    assert {"hub.tasks.visibility_changed", "hub.tasks.visibility_failed"} <= set(contract.TO_DJANGO)
    assert set(publish.CODES) == set(contract.load()["$defs"]["publish_failure"]["enum"])
