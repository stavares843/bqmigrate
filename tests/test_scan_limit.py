from decimal import Decimal

import pytest
from google.api_core.exceptions import BadRequest, Forbidden
from pydantic import ValidationError

from bqmigrate.errors import ScanLimitExceededError
from bqmigrate.scan_limit import ScanLimit


def refusal(reason: str) -> BadRequest:
    return BadRequest("query refused", errors=[{"reason": reason, "message": "refused"}])


def test_a_limit_states_its_bytes_and_cost() -> None:
    limit = ScanLimit(tebibytes=3)

    assert limit.maximum_bytes_billed == 3 * 2**40
    assert limit.cost_dollars == Decimal("18.75")
    assert str(limit) == "3 TiB, about $18.75"


def test_a_limit_is_positive() -> None:
    with pytest.raises(ValidationError, match="greater than 0"):
        ScanLimit(tebibytes=0)


def test_the_refusal_is_found_directly() -> None:
    assert ScanLimitExceededError.caused(refusal("bytesBilledLimitExceeded"))


def test_the_refusal_is_found_through_the_wrappers() -> None:
    try:
        try:
            raise refusal("bytesBilledLimitExceeded")
        except BadRequest as inner:
            raise RuntimeError("dbapi") from inner
    except RuntimeError as dbapi:
        try:
            raise ValueError("sqlalchemy") from dbapi
        except ValueError as outer:
            wrapped = outer

    assert ScanLimitExceededError.caused(wrapped)


def test_the_refusal_is_found_through_an_implicit_context() -> None:
    def statement() -> None:
        try:
            raise Forbidden("denied", errors=[{"reason": "bytesBilledLimitExceeded"}])
        except Forbidden:
            raise RuntimeError("while handling") from None

    with pytest.raises(RuntimeError) as raised:
        statement()

    # `from None` hides the context from display but keeps it on the error.
    assert ScanLimitExceededError.caused(raised.value)


@pytest.mark.parametrize(
    "error",
    [refusal("invalidQuery"), RuntimeError("unrelated"), BadRequest("no details")],
)
def test_other_errors_are_not_the_refusal(error: Exception) -> None:
    assert not ScanLimitExceededError.caused(error)


def test_the_error_names_the_limit_and_the_remedy() -> None:
    message = str(ScanLimitExceededError(ScanLimit(tebibytes=1)))

    assert "1 TiB, about $6.25" in message
    assert "scan_limit_raised_to" in message
