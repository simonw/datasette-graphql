from datasette.app import Datasette
import pytest
import sqlite_utils

QUERY = "{ secret { nodes { id name } } }"

TEMPLATE = """
{% set secret = graphql("{ secret { nodes { name } } }")["secret"] %}
{% for row in secret.nodes %}<p>{{ row.name }}</p>{% endfor %}
"""


@pytest.fixture
def db_path(tmp_path):
    path = tmp_path / "data.db"
    db = sqlite_utils.Database(path)
    db["secret"].insert({"id": 1, "name": "hidden"}, pk="id")
    db["public"].insert({"id": 1, "name": "visible"}, pk="id")
    db.close()
    return path


@pytest.mark.asyncio
async def test_actor_can_query_instance_only_they_can_view(db_path):
    # https://github.com/simonw/datasette-graphql/issues/97
    ds = Datasette([str(db_path)], config={"allow": {"id": "root"}})
    response = await ds.client.post(
        "/graphql/data", json={"query": QUERY}, actor={"id": "root"}
    )
    assert response.status_code == 200
    assert response.json() == {
        "data": {"secret": {"nodes": [{"id": 1, "name": "hidden"}]}}
    }


@pytest.mark.asyncio
async def test_actor_from_api_token(db_path):
    ds = Datasette([str(db_path)], config={"allow": {"id": "root"}})
    token = await ds.create_token("root")
    response = await ds.client.post(
        "/graphql/data",
        json={"query": QUERY},
        headers={"Authorization": "Bearer {}".format(token)},
    )
    assert response.status_code == 200
    assert response.json()["data"]["secret"]["nodes"] == [{"id": 1, "name": "hidden"}]


@pytest.mark.asyncio
async def test_table_permissions_apply_to_actor(db_path):
    ds = Datasette(
        [str(db_path)],
        config={
            "databases": {"data": {"tables": {"secret": {"allow": {"id": "root"}}}}}
        },
    )
    # root can see the table
    response = await ds.client.post(
        "/graphql/data", json={"query": QUERY}, actor={"id": "root"}
    )
    assert response.status_code == 200
    assert response.json()["data"]["secret"]["nodes"] == [{"id": 1, "name": "hidden"}]
    # Anonymous users get a permission error, other tables still work
    response = await ds.client.post(
        "/graphql/data",
        json={"query": "{ public { nodes { name } } " + QUERY[1:]},
    )
    assert response.status_code == 500
    data = response.json()
    assert data["data"] == {"public": {"nodes": [{"name": "visible"}]}, "secret": None}
    assert [error["message"] for error in data["errors"]] == [
        "403: You do not have permission to view this table"
    ]


@pytest.mark.asyncio
async def test_template_function_uses_request_actor(db_path, tmp_path):
    template_dir = tmp_path / "templates"
    (template_dir / "pages").mkdir(parents=True)
    (template_dir / "pages" / "about.html").write_text(TEMPLATE)
    ds = Datasette(
        [str(db_path)],
        template_dir=str(template_dir),
        config={
            "databases": {"data": {"tables": {"secret": {"allow": {"id": "root"}}}}}
        },
    )
    response = await ds.client.get("/about", actor={"id": "root"})
    assert response.status_code == 200
    assert response.text.strip() == "<p>hidden</p>"
