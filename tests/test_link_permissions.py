from datasette.app import Datasette
import pytest
import sqlite_utils


@pytest.fixture
def ds(tmp_path):
    # https://github.com/simonw/datasette-graphql/issues/98
    # A private instance with one public table
    path = tmp_path / "data.db"
    db = sqlite_utils.Database(path)
    db["public"].insert({"id": 1, "name": "visible"}, pk="id")
    db.close()
    return Datasette(
        [str(path)],
        config={
            "allow": {"id": "root"},
            "databases": {"data": {"tables": {"public": {"allow": True}}}},
        },
    )


@pytest.mark.asyncio
async def test_no_graphql_links_without_database_permission(ds):
    response = await ds.client.get("/data/public")
    assert response.status_code == 200
    # Neither the menu link nor the table action is shown
    assert 'href="/graphql' not in response.text
    # Because the GraphQL API would deny access
    response = await ds.client.get("/graphql/data", headers={"Accept": "text/html"})
    assert response.status_code == 403


@pytest.mark.asyncio
async def test_graphql_links_with_database_permission(ds):
    response = await ds.client.get("/data/public", actor={"id": "root"})
    assert response.status_code == 200
    assert '<a href="/graphql" role="menuitem">GraphQL API</a>' in response.text
    assert 'href="/graphql/data?query=' in response.text
    assert (
        '<span class="dropdown-description">Open example query for this table in GraphiQL</span>'
    ) in response.text
    response = await ds.client.get("/data", actor={"id": "root"})
    assert response.status_code == 200
    assert (
        '<a href="/graphql" role="menuitem" tabindex="-1">GraphQL API' in response.text
    )
    assert (
        '<span class="dropdown-description">Query this database in GraphiQL</span>'
    ) in response.text
