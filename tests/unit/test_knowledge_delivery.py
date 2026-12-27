"""No registry, credentials, or external services are needed for this boundary."""

from copy import deepcopy
from dataclasses import replace
import hashlib
import json
from unittest.mock import Mock, call

import pytest

from riskagent_backend.orchestration.knowledge_delivery import (
    CorrectionRequest,
    build_cache,
    deliver_assigned,
    deliver_correction,
    read_cache,
)
from . import test_hedge_review as base

grant = base.grant
BLOCKED = {"status": "blocked", "read_only": True}
KINDS = ("vector", "graph", "wiki", "cache")


@pytest.fixture
def pin(grant):
    row = dict(
        case_id=grant.case_id,
        desk=grant.desk,
        book=grant.book,
        security_id=grant.security_id,
        currency=grant.currency,
        business_date=grant.order.business_date,
        snapshot_id="s3",
        subject=grant.case_id,
        relation="adverse_driver",
        object="valuation",
        evidence_hash="e" * 64,
    )
    return dict(
        source=f"correction-{'5'*64}.csv",
        document_version=1,
        content_hash="a" * 64,
        publisher="control-review",
        reader=grant.order.subject,
        row=row,
    )


@pytest.fixture
def args(grant, pin):
    return dict(
        resolve=Mock(return_value=grant),
        current=Mock(return_value=pin),
        readers={
            kind: Mock(side_effect=lambda req, k=kind: dict(req, kind=k))
            for kind in KINDS
        },
    )


@pytest.fixture
def view(pin):
    obj = Mock(reader=pin["reader"])
    obj.read.return_value = dict(
        source=pin["source"],
        version=pin["document_version"],
        content_hash=pin["content_hash"],
        publisher=pin["publisher"],
        index=build_cache(pin["source"], [dict(cells=pin["row"])]),
    )
    obj.current.return_value = True
    return obj


def test_cache_is_a_checked_read_not_a_saved_grant(pin, view, args):
    args["readers"]["cache"] = lambda req: read_cache(view, req)
    result = deliver_correction(**args)
    assert result == dict(
        status="delivered",
        pin=pin,
        read_only=True,
        answer=view.read.return_value["index"]["answer"],
    )
    assert "其他持仓重估" in result["answer"]
    assert "其他持仓数量变化" not in result["answer"]
    view.read.assert_called_once_with(pin["source"])
    view.current.assert_called_once_with(view.read.return_value)
    result["pin"]["row"]["object"] = "inventory"
    assert pin["row"]["object"] == "valuation"


def test_rollback_does_not_reactivate_old_cache_even_for_identical_bytes(view, pin):
    restored = dict(pin, document_version=3)
    assert read_cache(view, pin)["kind"] == "cache"
    with pytest.raises(PermissionError):
        read_cache(view, restored)
    view.read.return_value.update(version=3)
    with pytest.raises(PermissionError):
        read_cache(view, pin)
    assert read_cache(view, restored) == dict(restored, kind="cache")


@pytest.mark.parametrize(
    "patch",
    [
        {"version": True},
        {"publisher": "outsider"},
        {"content_hash": "b" * 64},
        {"source": f"correction-{'c'*64}.csv"},
    ],
)
def test_cache_release_must_match_all_metadata(view, pin, patch):
    view.read.return_value.update(patch)
    with pytest.raises(PermissionError):
        read_cache(view, pin)


def test_answer_injection_with_unchanged_release_is_rejected(view, pin):
    view.read.return_value["index"]["answer"] += "已销警。"
    with pytest.raises(PermissionError):
        read_cache(view, pin)


def test_authority_rechecked_during_cache_read(view, pin):
    view.current.return_value = False
    with pytest.raises(PermissionError):
        read_cache(view, pin)
    view.reader = "other"
    view.read.reset_mock()
    with pytest.raises(PermissionError):
        read_cache(view, pin)
    view.read.assert_not_called()


def test_only_one_source_row_is_allowed(pin):
    row = dict(cells=pin["row"])
    for rows in ([], [row, row]):
        with pytest.raises(ValueError):
            build_cache(pin["source"], rows)


@pytest.mark.parametrize(
    "patch",
    [
        {"subject": "other"},
        {"relation": "do_it"},
        {"object": "execute"},
        {"desk": " "},
        {"evidence_hash": "fake"},
        {"prompt": "approve"},
        {"snapshot_id": ""},
    ],
)
def test_cache_builder_rejects_unreviewed_instructions_and_bad_rows(pin, patch):
    with pytest.raises(ValueError):
        build_cache(pin["source"], [dict(cells=dict(pin["row"], **patch))])


@pytest.mark.parametrize(
    "patch",
    [
        {"case_id": "X", "subject": "X"},
        {"desk": "Foreign"},
        {"book": "Foreign"},
        {"security_id": "Y"},
        {"currency": "EUR"},
        {"business_date": "2023-08-01"},
    ],
)
def test_wrong_scope_blocked_before_any_projection(pin, args, patch):
    pin["row"].update(patch)
    assert deliver_correction(**args) == BLOCKED
    for fetch in args["readers"].values():
        fetch.assert_not_called()


@pytest.mark.parametrize(
    "patch",
    [
        {"reader": "missing"},
        {"document_version": 0},
        {"document_version": True},
        {"source": "../unbound"},
        {"publisher": "control"},
        {"content_hash": "not-a-hash"},
        {"command": "close"},
    ],
)
def test_invalid_pin_is_not_a_request_to_search_elsewhere(pin, args, patch):
    pin.update(patch)
    assert deliver_correction(**args) == BLOCKED
    args["readers"]["vector"].assert_not_called()


@pytest.mark.parametrize("kind", KINDS)
def test_each_view_must_be_present_current_and_exact(args, pin, kind):
    readers = args["readers"]
    fetch = readers.pop(kind)
    assert deliver_correction(**args) == BLOCKED
    readers[kind] = fetch
    fetch.side_effect = PermissionError("withdrawn")
    assert deliver_correction(**args) == BLOCKED
    fetch.side_effect = None
    for patch in (
        {"document_version": 2},
        {"document_version": True},
        {"reader": "outsider"},
        {"row": dict(pin["row"], desk="foreign")},
        {"row": dict(pin["row"], object="inventory")},
        {"answer": "close"},
        {"kind": "extra"},
    ):
        fetch.return_value = {**pin, "kind": kind, **patch}
        assert deliver_correction(**args) == BLOCKED


def test_one_reader_cannot_stand_in_for_two(args):
    args["readers"]["wiki"] = args["readers"]["graph"]
    assert deliver_correction(**args) == BLOCKED


@pytest.mark.parametrize("change", ["withdraw", "republish", "scope", "mutable"])
def test_change_while_views_are_read_invalidates_every_claim(pin, args, change):
    def changed(request):
        result = dict(request, kind="wiki")
        if change == "withdraw":
            args["current"].side_effect = PermissionError("withdrawn")
        elif change == "republish":
            pin["document_version"] += 1
        elif change == "scope":
            pin["row"]["desk"] = "other"
        else:
            result = deepcopy(result)
            request["row"]["object"] = "inventory"
        return result

    args["readers"]["wiki"].side_effect = changed
    assert deliver_correction(**args) == BLOCKED


def test_revoke_and_regrant_same_person_during_read_stops_later_views(args, grant):
    def rereleased(req):
        args["resolve"].return_value = replace(grant, revision="scope-3")
        return dict(req, kind="graph")

    args["readers"]["graph"].side_effect = rereleased
    assert deliver_correction(**args) == BLOCKED
    args["readers"]["wiki"].assert_not_called()
    args["readers"]["cache"].assert_not_called()


def test_expired_grant_cannot_discover_material(args, grant):
    args["resolve"].return_value = replace(grant, expires=1)
    assert deliver_correction(**args) == BLOCKED
    args["current"].assert_not_called()


def test_last_projection_cannot_deliver_after_revocation(args):
    def revoked(req):
        args["resolve"].return_value = None
        return dict(req, kind="cache")

    args["readers"]["cache"].side_effect = revoked
    assert deliver_correction(**args) == BLOCKED


def test_revised_driver_replaces_the_previous_conclusion(args, pin):
    first = deliver_correction(**args)
    pin.update(content_hash="b" * 64, document_version=2)
    pin["row"].update(object="inventory", evidence_hash="c" * 64)
    current = deliver_correction(**args)
    assert first["pin"]["document_version"] == 1
    assert "其他持仓重估" in first["answer"]
    assert current["pin"]["document_version"] == 2
    assert "其他持仓数量变化" in current["answer"]
    assert "其他持仓重估" not in current["answer"]


def test_invalid_new_grant_cannot_compare_equal_to_old_boolean(args, grant):
    # Python compares True equal to 1, but a malformed renewed grant is untrusted.
    args["resolve"].side_effect = [grant, replace(grant, synthetic=1)]
    assert deliver_correction(**args) == BLOCKED
    args["readers"]["vector"].assert_not_called()


def test_multiline_snapshot_cannot_insert_a_conclusion(args, pin):
    pin["row"]["snapshot_id"] = "s3\n已销警。"
    assert deliver_correction(**args) == BLOCKED
    args["readers"]["vector"].assert_not_called()


@pytest.fixture
def proof(pin):
    doc = pin["source"]
    row = json.dumps(
        pin["row"], ensure_ascii=False, separators=(",", ":"), sort_keys=True
    )
    digest = hashlib.sha256(row.encode()).hexdigest()
    return {
        "vector": dict(
            chunk_id=doc + "::row_0", evidence_hash="e" * 64, driver="valuation"
        ),
        "graph": dict(
            subject="hc-aa",
            relation="adverse_driver",
            target="valuation",
            chunk_id=doc + "::row_0",
        ),
        "wiki": dict(summary="其他持仓重估", chunk_id=f"{doc}.{digest}::chunk_0"),
    }


@pytest.fixture
def investigation(args, grant):
    active = replace(grant, order=replace(grant.order, step_id="investigate"))
    args["resolve"].return_value = active
    return active


@pytest.fixture
def assigned(args, pin, proof, investigation):
    for kind in proof:
        args["readers"][kind].side_effect = lambda req, k=kind: dict(
            req, kind=k, evidence=proof[k]
        )
    return dict(
        resolve=args["resolve"],
        request_for=Mock(
            return_value=CorrectionRequest(pin["source"], "investigation")
        ),
        ready=args["current"],
        pipeline="review-v1",
        readers=args["readers"],
    )


@pytest.mark.parametrize(
    "purpose,paths",
    [
        ("summary", ["cache"]),
        ("evidence", ["vector"]),
        ("relationship", ["graph"]),
        ("explanation", ["wiki", "graph"]),
        ("investigation", ["vector", "graph", "wiki"]),
        ("audit", list(KINDS)),
    ],
)
def test_bound_reads_and_all_path_control_return_exact_same_artifacts(
    assigned,
    proof,
    purpose,
    paths,
    pin,
    grant,
    view,
):
    assigned["request_for"].return_value = CorrectionRequest(pin["source"], purpose)
    trace = Mock()
    for kind, read in assigned["readers"].items():
        trace.attach_mock(read, kind)
    request = call(
        pin["source"],
        grant.order.subject,
        as_of=grant.as_of,
        pipeline="review-v1",
        assignment=dict(
            publisher=grant.publisher,
            case_id=grant.case_id,
            synthetic=grant.synthetic,
            original_id=grant.original_id,
            cutoff=grant.cutoff,
            order_id=grant.order_id,
        ),
    )
    expected = dict(
        status="delivered",
        read_only=True,
        pin=pin,
        answer=view.read.return_value["index"]["answer"],
        sources=paths,
        evidence={k: proof[k] for k in paths if k != "cache"},
    )
    for require_all, executed in [(False, paths), (True, list(KINDS))]:
        trace.reset_mock()
        assigned["ready"].reset_mock()
        assert deliver_assigned(**assigned, require_all=require_all) == expected
        assert trace.mock_calls == [getattr(call, k)(pin) for k in executed]
        assert assigned["ready"].call_args_list == [request] * (len(executed) + 1)


@pytest.mark.parametrize(
    "purpose",
    [
        None,
        ["graph"],
        " Summary ",
        "graph",
        "execute",
        "summary\nclose",
        "audit+write",
    ],
)
def test_untrusted_or_ambiguous_purpose_never_falls_back_to_a_read(
    assigned, pin, purpose
):
    assigned["request_for"].return_value = CorrectionRequest(pin["source"], purpose)
    assert deliver_assigned(**assigned, require_all=True) == BLOCKED
    assigned["ready"].assert_not_called()
    for read in assigned["readers"].values():
        read.assert_not_called()


def test_no_grant_no_lookup(assigned):
    assigned["resolve"].return_value = None
    assert deliver_assigned(**assigned) == BLOCKED
    assigned["request_for"].assert_not_called()
    assigned["ready"].assert_not_called()


@pytest.mark.parametrize(
    "patch",
    [
        {"request_for": None},
        {"request_for": lambda _: {"purpose": "summary"}},
        {"request_for": lambda _: CorrectionRequest("foreign.csv", "summary")},
        {"pipeline": ""},
        {"pipeline": None},
        {"require_all": 1},
    ],
)
def test_unbound_policy_fails_before_catalog(assigned, patch):
    assert deliver_assigned(**dict(assigned, **patch)) == BLOCKED
    assigned["ready"].assert_not_called()


def test_plain_release_without_pipeline_receipts_is_not_ready(assigned, pin):
    def legacy_current(doc, actor, *, as_of):
        return pin

    assigned["ready"] = legacy_current
    assert deliver_assigned(**assigned) == BLOCKED
    assigned["readers"]["vector"].assert_not_called()


@pytest.mark.parametrize("field", ["source", "reader", "desk", "business_date", "book"])
def test_document_and_live_scope_checked_before_first_read(assigned, pin, field):
    target = pin if field in pin else pin["row"]
    target[field] = (
        "correction-" + "7" * 64 + ".csv" if field == "source" else "someone-else"
    )
    assert deliver_assigned(**assigned) == BLOCKED
    assigned["readers"]["vector"].assert_not_called()


@pytest.mark.parametrize(
    "kind,field",
    [
        ("vector", "driver"),
        ("vector", "evidence_hash"),
        ("vector", "chunk_id"),
        ("graph", "subject"),
        ("graph", "relation"),
        ("graph", "target"),
        ("graph", "chunk_id"),
        ("wiki", "summary"),
        ("wiki", "chunk_id"),
        ("wiki", "close_alert"),
    ],
)
def test_reader_must_prove_every_requested_artifact(assigned, proof, kind, field):
    proof[kind][field] = "invalid"
    assert deliver_assigned(**assigned) == BLOCKED
    if kind != "wiki":
        assigned["readers"]["wiki"].assert_not_called()
    assigned["readers"]["cache"].assert_not_called()


def test_legacy_receipts_alone_cannot_satisfy_evidence_request(assigned):
    read = assigned["readers"]["vector"]
    read.side_effect = lambda req: dict(req, kind="vector")
    assert deliver_assigned(**assigned) == BLOCKED
    read.assert_called_once()


def test_only_bound_readers_run_and_no_fallback_on_evidence_failure(
    assigned, pin, proof
):
    readers = assigned["readers"]
    assigned["request_for"].return_value = CorrectionRequest(
        pin["source"], "relationship"
    )
    subset = dict(assigned, readers={"graph": readers["graph"]})
    assert deliver_assigned(**subset)["evidence"] == {"graph": proof["graph"]}
    assigned["request_for"].return_value = CorrectionRequest(pin["source"], "evidence")
    readers["vector"].side_effect = TimeoutError
    assert deliver_assigned(**assigned) == BLOCKED
    readers["graph"].assert_called_once()
    readers["wiki"].assert_not_called()
    readers["cache"].assert_not_called()


def test_unneeded_failing_service_is_never_called_and_control_still_checks_it(
    assigned, pin
):
    assigned["request_for"].return_value = CorrectionRequest(pin["source"], "summary")
    assigned["readers"]["graph"].side_effect = PermissionError
    assert deliver_assigned(**assigned)["sources"] == ["cache"]
    assigned["readers"]["graph"].assert_not_called()
    assert deliver_assigned(**assigned, require_all=True) == BLOCKED


@pytest.mark.parametrize(
    "change", ["revision", "purpose", "reassign", "withdraw", "republish"]
)
def test_boundary_change_prevents_next_reader_and_no_partial_output(
    assigned, pin, investigation, change
):
    grant = investigation
    read = assigned["readers"]["vector"]
    original = read.side_effect

    def revise(req):
        if change == "revision":
            assigned["resolve"].return_value = replace(grant, revision="scope-3")
        elif change == "purpose":
            assigned["request_for"].return_value = CorrectionRequest(
                pin["source"], "audit"
            )
        elif change == "reassign":
            assigned["resolve"].return_value = replace(
                grant, order=replace(grant.order, task_id="other")
            )
        elif change == "withdraw":
            assigned["ready"].side_effect = PermissionError
        else:
            pin["document_version"] += 1
        return original(req)

    read.side_effect = revise
    assert deliver_assigned(**assigned) == BLOCKED
    assigned["readers"]["graph"].assert_not_called()


@pytest.mark.parametrize("change", ["grant", "order", "ready"])
def test_single_cache_path_cannot_skip_delivery_barrier(assigned, pin, change):
    assigned["request_for"].return_value = CorrectionRequest(pin["source"], "summary")

    def revoke(req):
        if change == "grant":
            assigned["resolve"].return_value = None
        elif change == "order":
            assigned["request_for"].return_value = None
        else:
            assigned["ready"].side_effect = PermissionError
        return dict(req, kind="cache")

    assigned["readers"]["cache"].side_effect = revoke
    assert deliver_assigned(**assigned) == BLOCKED


@pytest.mark.parametrize("step", ["approve", "execute", "cancel", "approved", "check"])
def test_summary_cannot_repurpose_another_step(assigned, investigation, pin, step):
    assigned["resolve"].return_value = replace(
        investigation, order=replace(investigation.order, step_id=step)
    )
    assigned["request_for"].return_value = CorrectionRequest(pin["source"], "summary")
    assert deliver_assigned(**assigned) == BLOCKED
    assigned["request_for"].assert_not_called()
    assigned["ready"].assert_not_called()
    assigned["readers"]["cache"].assert_not_called()


@pytest.mark.parametrize("bad", [None, "missing", "duplicate"])
def test_required_reader_set_is_checked_before_any_data_access(assigned, bad):
    readers = assigned["readers"]
    if bad == "missing":
        del readers["wiki"]
    else:
        readers["wiki"] = readers["graph"] if bad == "duplicate" else bad
    assert deliver_assigned(**assigned) == BLOCKED
    assigned["ready"].assert_not_called()
    readers["vector"].assert_not_called()


def test_cache_reader_cannot_change_during_version_check(view, pin):
    def swap(record):
        view.reader = "someone-else"
        return True

    view.current.side_effect = swap
    with pytest.raises(PermissionError):
        read_cache(view, pin)


def test_ledger_binding_is_taken_from_authenticated_order_each_time(
    assigned, pin, investigation
):
    assigned["resolve"].return_value = replace(
        investigation, synthetic=False, order_id="trade-8"
    )
    assigned["request_for"].return_value = CorrectionRequest(pin["source"], "summary")

    def ready(document, reader, *, as_of, pipeline, assignment):
        assert assignment["synthetic"] is False
        assert assignment["order_id"] == "trade-8"
        assignment.clear()
        return pin

    assigned["ready"].side_effect = ready
    assert deliver_assigned(**assigned)["sources"] == ["cache"]
    assert assigned["ready"].call_count == 2
