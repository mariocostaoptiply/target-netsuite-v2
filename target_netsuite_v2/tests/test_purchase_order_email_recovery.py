import json
from copy import deepcopy
from unittest.mock import Mock

import pytest
import requests

from target_netsuite_v2.sink.purchase_order_sink import PurchaseOrderSink
from target_netsuite_v2.suite_talk_client import SuiteTalkRestClient

MISSING_EMAIL = {
    "detail": "Error while accessing a resource. Please specify an email address to send to.",
    "o:errorCode": "USER_ERROR",
}


def response(status, body=None, record_id=None):
    result = requests.Response()
    result.status_code = status
    result._content = json.dumps(body).encode()
    result.request = requests.Request("POST", "https://example.invalid").prepare()
    if record_id:
        result.headers["Location"] = f"https://example.invalid/purchaseOrder/{record_id}"
    return result


def rejection(detail=MISSING_EMAIL, status=400):
    return response(status, {"o:errorDetails": [detail]})


@pytest.fixture
def transport(monkeypatch):
    send = Mock()
    monkeypatch.setattr("target_netsuite_v2.suite_talk_client.requests.request", send)
    return send


@pytest.fixture
def client(transport):
    return SuiteTalkRestClient(
        {
            "ns_account": "1234567_SB1",
            "ns_consumer_key": "synthetic-consumer",
            "ns_consumer_secret": "synthetic-consumer-secret",
            "ns_token_key": "synthetic-token",
            "ns_token_secret": "synthetic-token-secret",
        },
        Mock(),
    )


@pytest.fixture
def record():
    return {
        "externalId": "po-123",
        "entity": {"id": "42"},
        "custbody_transaction_contact": {"id": "7"},
        "item": {"items": [{"item": {"id": "51"}, "quantity": 2}]},
    }


@pytest.fixture
def contact():
    return {"id": "7", "company": {"id": "42"}, "isInactive": False,
            "email": "orders@example.invalid"}


def missing_order():
    return rejection({"o:errorCode": "NONEXISTENT_ID", "detail": "Record does not exist."}, 404)


def sent_record(transport, index):
    return json.loads(transport.call_args_list[index].kwargs["data"])


def test_recovers_with_selected_contact_email_once(client, transport, record, contact):
    original = deepcopy(record)
    transport.side_effect = [rejection(), response(200, contact), missing_order(),
                             response(204, record_id="9001")]
    sink = object.__new__(PurchaseOrderSink)
    sink.suite_talk_client = client

    assert sink.upsert_record(record, {}) == ("9001", True, {})
    assert [call.kwargs["method"] for call in transport.call_args_list] == [
        "POST", "GET", "GET", "POST"
    ]
    base = client.record_url
    assert [call.kwargs["url"] for call in transport.call_args_list] == [
        f"{base}/purchaseOrder", f"{base}/contact/7",
        f"{base}/purchaseOrder/eid:po-123", f"{base}/purchaseOrder",
    ]
    assert sent_record(transport, 0) == original
    assert sent_record(transport, 3) == {**original, "email": contact["email"]}
    assert record == original


@pytest.mark.parametrize("status", [401, 403, 429, 500, 503])
def test_does_not_recover_other_http_statuses(client, transport, record, status):
    transport.return_value = rejection(status=status)
    assert client.create_record("purchaseOrder", record) == (
        None, False, json.dumps([MISSING_EMAIL])
    )
    assert transport.call_count == 1


@pytest.mark.parametrize("details", [
    [{"detail": "Another validation failed.", "o:errorCode": "USER_ERROR"}],
    [{**MISSING_EMAIL, "o:errorCode": "INVALID_CONTENT"}],
    [MISSING_EMAIL, {"detail": "Another validation failed.", "o:errorCode": "USER_ERROR"}],
    None,
])
def test_does_not_recover_other_validation_errors(client, transport, record, details):
    transport.return_value = response(400, {"o:errorDetails": details})
    assert client.create_record("purchaseOrder", record) == (None, False, json.dumps(details))
    assert transport.call_count == 1


@pytest.mark.parametrize("record_type", ["vendor", "invoice", "vendorBill"])
def test_does_not_change_other_record_types(client, transport, record, record_type):
    transport.return_value = rejection()
    assert client.create_record(record_type, record) == (None, False, json.dumps([MISSING_EMAIL]))
    assert transport.call_count == 1


@pytest.mark.parametrize("updates", [
    {"email": "explicit@example.invalid"},
    {"custbody_transaction_contact": None},
    {"custbody_transaction_contact": "7"},
    {"custbody_transaction_contact": {"id": "../other"}},
    {"entity": None},
    {"entity": {"id": "not-an-internal-id"}},
    {"externalId": None},
    {"externalId": "po|123"},
    {"externalId": "../other"},
])
def test_skips_unsafe_or_inapplicable_recovery(client, transport, record, updates):
    record.update(updates)
    transport.return_value = rejection()
    assert client.create_record("purchaseOrder", record) == (
        None, False, json.dumps([MISSING_EMAIL])
    )
    assert transport.call_count == 1


@pytest.mark.parametrize("updates", [
    {"id": "8"},
    {"company": {"id": "43"}},
    {"company": None},
    {"company": "42"},
    {"isInactive": True},
    {"isInactive": None},
    {"email": None},
    {"email": "  "},
    {"email": ["orders@example.invalid"]},
])
def test_rejects_unusable_or_unrelated_contacts(client, transport, record, contact, updates):
    contact.update(updates)
    transport.side_effect = [rejection(), response(200, contact)]
    assert client.create_record("purchaseOrder", record) == (
        None, False, json.dumps([MISSING_EMAIL])
    )
    assert transport.call_count == 2


@pytest.mark.parametrize("status", [401, 403, 404, 500])
def test_does_not_retry_when_contact_read_fails(client, transport, record, status):
    transport.side_effect = [rejection(), rejection(status=status)]
    assert client.create_record("purchaseOrder", record) == (
        None, False, json.dumps([MISSING_EMAIL])
    )
    assert transport.call_count == 2


@pytest.mark.parametrize("body", [None, [], "invalid contact"])
def test_does_not_retry_malformed_contact_data(client, transport, record, body):
    transport.side_effect = [rejection(), response(200, body)]
    assert client.create_record("purchaseOrder", record) == (
        None, False, json.dumps([MISSING_EMAIL])
    )
    assert transport.call_count == 2


@pytest.mark.parametrize("status", [200, 400, 401, 403, 500])
def test_does_not_create_again_unless_order_is_missing(
    client, transport, record, contact, status
):
    transport.side_effect = [rejection(), response(200, contact), response(status, {"id": "9001"})]
    assert client.create_record("purchaseOrder", record) == (
        None, False, json.dumps([MISSING_EMAIL])
    )
    assert transport.call_count == 3


@pytest.mark.parametrize("stage", ["contact", "order"])
def test_read_timeouts_never_trigger_another_create(client, transport, record, contact, stage):
    replies = [rejection()]
    if stage == "order":
        replies.append(response(200, contact))
    transport.side_effect = replies + [requests.Timeout("Synthetic read timeout")]
    assert client.create_record("purchaseOrder", record) == (
        None, False, json.dumps([MISSING_EMAIL])
    )
    assert [call.kwargs["method"] for call in transport.call_args_list].count("POST") == 1


def test_second_failure_is_final_and_reported(client, transport, record, contact):
    second_error = {"detail": "Recipient rejected by validation.", "o:errorCode": "USER_ERROR"}
    transport.side_effect = [rejection(), response(200, contact), missing_order(),
                             rejection(second_error)]
    sink = object.__new__(PurchaseOrderSink)
    sink.suite_talk_client = client
    assert sink.upsert_record(record, {}) == (
        None, False, {"error": json.dumps([second_error])}
    )
    assert transport.call_count == 4


def test_repeated_missing_email_error_is_not_retried_again(client, transport, record, contact):
    transport.side_effect = [rejection(), response(200, contact), missing_order(), rejection()]
    assert client.create_record("purchaseOrder", record) == (
        None, False, json.dumps([MISSING_EMAIL])
    )
    assert transport.call_count == 4


def test_successful_initial_create_performs_no_extra_requests(client, transport, record):
    transport.return_value = response(204, record_id="9001")
    assert client.create_record("purchaseOrder", record) == ("9001", True, None)
    assert transport.call_count == 1


def test_updates_keep_the_existing_behavior(client, transport, record):
    transport.return_value = response(204)
    assert client.update_record("purchaseOrder", "9001", record) == ("9001", True, None)
    assert transport.call_count == 1
    assert transport.call_args.kwargs["method"] == "PATCH"
