from datasette.app import Datasette
import pytest
import sqlite3


@pytest.fixture
def ds(tmp_path):
    # https://github.com/simonw/datasette-graphql/issues/94
    path = tmp_path / "dates.db"
    conn = sqlite3.connect(path)
    conn.executescript("""
        create table events (
            id integer primary key,
            happened DATETIME,
            day DATE,
            logged TIMESTAMP,
            at_time TIME,
            amount NUMERIC
        );
        insert into events values (
            1, '2021-09-01 15:43:00.000', '2021-09-01', '2021-09-01T15:43:00',
            '15:43', 12.5
        );
        """)
    conn.close()
    return Datasette([str(path)])


@pytest.mark.asyncio
async def test_date_and_time_columns_are_strings(ds):
    response = await ds.client.post(
        "/graphql/dates",
        json={"query": "{ events { nodes { happened day logged at_time amount } } }"},
    )
    assert response.status_code == 200
    assert response.json() == {
        "data": {
            "events": {
                "nodes": [
                    {
                        "happened": "2021-09-01 15:43:00.000",
                        "day": "2021-09-01",
                        "logged": "2021-09-01T15:43:00",
                        "at_time": "15:43",
                        "amount": 12.5,
                    }
                ]
            }
        }
    }


@pytest.mark.asyncio
async def test_date_column_filters_use_string_operations(ds):
    response = await ds.client.post(
        "/graphql/dates",
        json={
            "query": '{ events(filter: {day: {gt: "2021-01-01"}}) { nodes { id } } }'
        },
    )
    assert response.status_code == 200
    assert response.json() == {"data": {"events": {"nodes": [{"id": 1}]}}}
