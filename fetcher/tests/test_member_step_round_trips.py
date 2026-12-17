"""A cohort's members share the checks and lookups Source answers the same for each (#932).

Measured on 5,860 members, nine Source round trips per member took nine tenths of a
daily round; four of them asked whether acquisition was still allowed and one asked
for a retained body that a fresh round never has.
"""

from __future__ import annotations

import json

import pytest

from findb_fetcher import acquisition
from findb_fetcher import provider_work as queue
from findb_fetcher.full_market_client import FullMarketProtocolError
from findb_fetcher.full_market_runtime import GATE_REUSE_SECONDS, _governed
from provider_work_support import owned_unit_work, work_authorization
from test_full_market import _plan, _runtime
from test_full_market_error_outcomes import _members


class _Source:
    """Source's provider-work routes: what was asked, and what it retains."""

    def __init__(
        self, retained=None, *, lists=True, stopped=False, refuses_prepare=False, members=True
    ):
        self.retained = retained or {"member_keys": [], "job_keys": []}
        self.lists, self.stopped, self.refuses_prepare = lists, stopped, refuses_prepare
        self.members = members
        self.asked: list[tuple[str, dict]] = []

    def request(self, method, route, body):
        action = route.rsplit("/", 1)[-1]
        asked = {key: value for key, value in body.items() if key not in {"generation", "token"}}
        self.asked.append((action, asked))
        if action == "authorize":
            if self.stopped:
                raise FullMarketProtocolError(
                    "stopped", status_code=409, code="PROVIDER_WORK_SUSPENDED"
                )
            return work_authorization("twelve_data", body, work_id="work")
        if action == "calendar-status":
            return {"work_id": "work", "trade_date": None, "repair_required": False}
        if action == "prepare":
            if self.refuses_prepare:
                raise FullMarketProtocolError("new preparation is stopped", status_code=409)
            delivered = [row["symbol"] for row in json.loads(asked["body"])["payload"]["data"]]
            return {"canonical_members": delivered} if self.members else {}
        if action == "prepared" and asked.get("identities_only"):
            if not self.lists:
                raise FullMarketProtocolError("Unprocessable", status_code=422)
            return {"retained": self.retained}
        if action == "prepared":
            key = asked.get("member_key") or asked.get("job_key")
            return {"bodies": [f"body:{key}"] if key and key.endswith("KEPT") else []}
        return {}

    def actions(self, action):
        return [asked for name, asked in self.asked if name == action]


def _session(tmp_path, source):
    return queue.ProviderWorkSession(
        source,
        "twelve_data",
        {"work_id": "work", "provider": "twelve_data", "generation": 1, "token": "fence"},
        queue.WorkJournal(tmp_path / "journal.sqlite3", "work"),
    )


def _body(*symbols):
    return {
        "idempotency_key": "-".join(symbols),
        "payload": {"data": [{"symbol": s} for s in symbols]},
    }


def test_source_lists_what_it_retains_once_and_is_asked_only_about_those(tmp_path):
    source = _Source({"member_keys": ["M-KEPT"], "job_keys": ["J-KEPT"]})
    owner = _session(tmp_path, source)
    try:
        assert [owner.restore(member_key=key) for key in ("AAPL", "MSFT", "M-KEPT")] == [
            [],
            [],
            ["body:M-KEPT"],
        ]
        assert owner.restore(job_key="J-NEW") == []
        assert owner.restore(job_key="J-KEPT") == ["body:J-KEPT"]
        assert source.actions("prepared") == [
            {"identities_only": True},
            {"job_key": None, "member_key": "M-KEPT"},
            {"job_key": "J-KEPT", "member_key": None},
        ]
        # Every body, or a lookup by both identities, is Source's to answer.
        owner.restore()
        owner.restore(job_key="J-NEW", member_key="NEW")
        assert len(source.actions("prepared")) == 5
    finally:
        owner.stop()


def test_a_body_this_session_registers_is_one_source_retains(tmp_path):
    source = _Source()
    owner = _session(tmp_path, source)
    try:
        assert owner.restore(member_key="AAPL") == [] and owner.restore(member_key="MSFT") == []
        # One body may deliver more members than the one being worked on.
        owner.reserve(_body("AAPL", "MSFT"), job_key="J-NEW")
        asked = len(source.actions("prepared"))
        for lookup in ({"member_key": "AAPL"}, {"member_key": "MSFT"}, {"job_key": "J-NEW"}):
            owner.restore(**lookup)
        assert len(source.actions("prepared")) == asked + 3
        owner.restore(member_key="NVDA")
        owner.restore(job_key="J-OTHER")
        assert len(source.actions("prepared")) == asked + 3
    finally:
        owner.stop()


def test_a_registration_whose_answer_is_lost_reads_the_list_again(tmp_path):
    source = _Source()
    owner = _session(tmp_path, source)
    try:
        assert owner.restore(member_key="AAPL") == []
        source.refuses_prepare = True
        with pytest.raises(FullMarketProtocolError):
            owner.reserve(_body("AAPL"))
        # Source may hold the body all the same: what it retains is read again.
        source.retained = {"member_keys": ["AAPL"], "job_keys": []}
        owner.restore(member_key="AAPL")
        assert source.actions("prepared")[-2:] == [
            {"identities_only": True},
            {"job_key": None, "member_key": "AAPL"},
        ]
    finally:
        owner.stop()


@pytest.mark.parametrize("old", ["no_list", "no_members"])
def test_a_source_without_the_list_is_asked_about_each_identity_as_before(tmp_path, old):
    source = _Source(lists=old != "no_list", members=old != "no_members")
    owner = _session(tmp_path, source)
    try:
        if old == "no_members":
            owner.restore(member_key="AAPL")
            # The list alone cannot follow what this session registers.
            owner.reserve(_body("AAPL"))
        before = len(source.actions("prepared"))
        assert owner.restore(member_key="MSFT") == []
        assert owner.restore(member_key="M-KEPT") == ["body:M-KEPT"]
        assert [asked.get("member_key") for asked in source.actions("prepared")[before:]][-2:] == [
            "MSFT",
            "M-KEPT",
        ]
    finally:
        owner.stop()


def test_a_list_source_fails_to_give_is_not_taken_for_an_empty_one(tmp_path):
    class Unavailable(_Source):
        def request(self, method, route, body):
            if body.get("identities_only"):
                raise FullMarketProtocolError("Bad Gateway", status_code=502)
            return super().request(method, route, body)

    owner = _session(tmp_path, Unavailable())
    try:
        with pytest.raises(queue.ProviderWorkRecoveryBlockedError):
            owner.restore(member_key="AAPL")
    finally:
        owner.stop()


def test_a_members_step_reuses_a_work_authorization_that_is_still_fresh(tmp_path, monkeypatch):
    source = _Source()
    owner = _session(tmp_path, source)
    try:
        for _ in range(3):
            owner.authorize_member_step()
        assert len(source.actions("authorize")) == 1
        # A provider call, and anything else that authorizes, still asks every time.
        owner.authorize()
        assert len(source.actions("authorize")) == 2

        clock = acquisition.time.monotonic()
        monkeypatch.setattr(
            acquisition.time, "monotonic", lambda: clock + acquisition.REMOTE_AGE_SECONDS
        )
        owner.authorize_member_step()
        assert len(source.actions("authorize")) == 3

        # The local checks are made every time, reused answer or not.
        owner.authorize_member_step()
        owner.journal.observe_cooldown(acquisition.time.time() + 60)
        from findb_fetcher.full_market_state import QuotaBlockedError

        with pytest.raises(QuotaBlockedError):
            owner.authorize_member_step()
        assert len(source.actions("authorize")) == 3
    finally:
        owner.stop()


def _gated(tmp_path, answers):
    runtime, _, _ = _runtime(tmp_path)
    asked = []

    def can_acquire():
        asked.append(1)
        return answers[min(len(asked), len(answers)) - 1]

    runtime.can_acquire = can_acquire
    runtime.runtime_window = lambda: {"open": True, "closes_at": None}
    return runtime, asked


def test_an_open_gate_is_reused_for_its_age_and_a_closed_one_never(tmp_path):
    runtime, asked = _gated(tmp_path, [True, True, False, False, True])
    try:
        assert all(runtime._acquisition_allowed() for _ in range(5)) and len(asked) == 1
        runtime._gate_open_since -= GATE_REUSE_SECONDS
        assert runtime._acquisition_allowed() and len(asked) == 2
        runtime._gate_open_since -= GATE_REUSE_SECONDS
        # Closed is asked again each time, and the next open answer is reused again.
        assert not runtime._acquisition_allowed() and not runtime._acquisition_allowed()
        assert len(asked) == 4
        assert runtime._acquisition_allowed() and runtime._acquisition_allowed()
        assert len(asked) == 5
        # The daily window is the runtime's own clock: never an answer to reuse.
        runtime.runtime_window = lambda: {"open": False, "closes_at": None}
        assert not runtime._acquisition_allowed() and len(asked) == 5
    finally:
        runtime.close()


def test_a_provider_call_never_goes_out_on_a_reused_gate(tmp_path):
    runtime, asked = _gated(tmp_path, [True, True, False])

    @_governed
    def provider_call(self):
        # What ``Acquisition`` asks when a provider request is dispatched.
        return acquisition._policy.get()()

    try:
        with owned_unit_work(runtime.provider, tmp_path):
            assert runtime._acquisition_allowed() and len(asked) == 1
            provider_call(runtime)
            # Entering the step reused the answer; the dispatch asked again.
            assert len(asked) == 2
            with pytest.raises(queue.ProviderWorkAcquisitionStopped):
                provider_call(runtime)
            assert len(asked) == 3
            assert not runtime._acquisition_allowed()
    finally:
        runtime.close()


def _refused_member(tmp_path, *, stopped):
    """A member whose new body Source refuses, with the checks before it reused."""
    runtime, source, _ = _runtime(tmp_path)
    runtime._acquisition_allowed = lambda: True
    runtime._acquire = lambda *args: [{"idempotency_key": "full:one", "payload": {}}]
    plan = _plan()
    plan["parts"][0]["member_keys"] = ["AAPL"]
    runtime.state.record_plan(plan, runtime.provider)
    control = _Source(refuses_prepare=True)
    owner = _session(tmp_path, control)
    owner.work.update(kind="daily", state="open")
    token = queue._current.set(owner)
    try:
        with queue.host_lock(runtime.provider, root=tmp_path):
            owner.authorize()
            control.stopped = stopped
            delivered = runtime._deliver_plan(plan, _members("AAPL"), runtime.feeds[0])
        with runtime.state.connection() as db:
            row = db.execute("SELECT status,reason FROM full_work").fetchone()
        return delivered, tuple(row), control, source
    finally:
        queue._current.reset(token)
        owner.stop()
        runtime.close()


def test_a_body_refused_because_acquisition_stopped_leaves_the_member_waiting(tmp_path):
    delivered, row, control, source = _refused_member(tmp_path, stopped=True)

    assert not delivered and row == ("pending", "suspended")
    # The reused authorization let the member reach Source; asking again read the stop.
    assert [name for name, _ in control.asked][-2:] == ["prepare", "authorize"]
    assert source.outcomes == []


def test_any_other_refused_body_is_the_failure_it_was(tmp_path):
    delivered, row, control, source = _refused_member(tmp_path, stopped=False)

    assert delivered and row == ("pending", "source_error")
    assert [outcome["reason"] for outcome in source.outcomes] == ["source_error"]
    assert [name for name, _ in control.asked][-2:] == ["prepare", "authorize"]
