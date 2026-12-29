from datetime import UTC, datetime, timedelta

import pytest

from app.jobs.poll import retry_delay
from contracts.jobs import Status


@pytest.mark.parametrize("identifier", [42, "42", "库存-42"])
def test_acceptance_retains_original_remote_identifier(identifier):
    data = {"operation_id": "31", "id": identifier, "state": "accepted"}
    receipt = Status.from_reply(data, "31")
    assert type(receipt.remote_id) is type(identifier)
    assert receipt.remote_id == identifier
    later = {
        "operation_id": "31",
        "id": identifier,
        "state": "succeeded",
        "result": {"quantity": 3},
    }
    assert Status.from_reply(later, "31", receipt.remote_id).data == later


@pytest.mark.parametrize(
    "data",
    [
        {"text": '{"operation_id":"31","id":42,"state":"accepted"}'},
        {"operation_id": "31", "id": True, "state": "accepted"},
        {"operation_id": 31, "id": 42, "state": "accepted"},
        {"operation_id": "31", "id": 42.0, "state": "accepted"},
        {"operation_id": "31", "id": 42, "state": "succeeded"},
        {"operation_id": "31", "id": 42, "state": []},
    ],
)
def test_submit_requires_structured_acceptance(data):
    with pytest.raises(ValueError):
        Status.from_reply(data, "31")


@pytest.mark.parametrize("operation_id,identifier", [("31", "42"), ("31", 43), ("99", 42)])
def test_query_cannot_substitute_operation_or_identifier(operation_id, identifier):
    data = {"operation_id": operation_id, "id": identifier, "state": "succeeded"}
    with pytest.raises(ValueError):
        Status.from_reply(data, "31", 42)


def test_retry_after_supports_delay_and_http_date():
    current = datetime(2026, 12, 29, 10, 0, 0, tzinfo=UTC)
    assert retry_delay("9", current) == timedelta(seconds=9)
    assert retry_delay("Tue, 29 Dec 2026 10:00:31 GMT", current) == timedelta(seconds=31)
    assert retry_delay("Tue, 29 Dec 2026 09:59:00 GMT", current) == timedelta()
    assert retry_delay("invalid", current) == timedelta()
