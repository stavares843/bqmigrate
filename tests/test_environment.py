import pytest
from pydantic import ValidationError

from bqmigrate.environment import Environment
from bqmigrate.spec import Column, Dataset, Table
from bqmigrate.types import ColumnType

EVENTS = Table(name="events", columns=(Column(name="id", type=ColumnType.STRING),))
ANALYTICS = Dataset(name="analytics", tables=(EVENTS,))


def test_a_prefixed_environment_addresses_its_own_copy() -> None:
    staging = Environment(name="staging", project="acme-data", dataset_prefix="staging_")

    table = staging.dataset(ANALYTICS).table(EVENTS)

    assert table.qualified == "acme-data.staging_analytics.events"
    assert table.sql == "`acme-data.staging_analytics.events`"


def test_an_unprefixed_environment_uses_the_declared_names() -> None:
    production = Environment(name="production", project="acme-data")

    assert production.dataset("analytics").qualified == "acme-data.analytics"


def test_a_table_no_spec_declares_is_addressed_by_name() -> None:
    production = Environment(name="production", project="acme-data")

    assert production.dataset(ANALYTICS).table("events_snapshot").name == "events_snapshot"


@pytest.mark.parametrize("prefix", ["staging-", "a b", "x."])
def test_a_prefix_that_would_break_a_dataset_name_is_refused(prefix: str) -> None:
    with pytest.raises(ValidationError, match="String should match pattern"):
        Environment(name="staging", project="acme-data", dataset_prefix=prefix)
