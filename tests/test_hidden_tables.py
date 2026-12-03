from datasette.app import Datasette
import pytest
import sqlite_utils


@pytest.fixture
def ds(tmp_path):
    # https://github.com/simonw/datasette-graphql/issues/78
    path = tmp_path / "books.db"
    db = sqlite_utils.Database(path)
    db["author"].insert({"id": 1, "name": "Ann"}, pk="id")
    db["book"].insert(
        {"id": 1, "title": "Book", "author_id": 1},
        pk="id",
        foreign_keys=[("author_id", "author", "id")],
    )
    db["review"].insert(
        {"id": 1, "book_id": 1, "stars": 5},
        pk="id",
        foreign_keys=[("book_id", "book", "id")],
    )
    db.close()
    return Datasette(
        [str(path)],
        config={
            "databases": {
                "books": {
                    "tables": {"author": {"hidden": True}, "review": {"hidden": True}}
                }
            }
        },
    )


@pytest.mark.asyncio
async def test_foreign_key_to_hidden_table_is_a_plain_column(ds):
    response = await ds.client.post(
        "/graphql/books", json={"query": "{ book { nodes { title author_id } } }"}
    )
    assert response.status_code == 200
    assert response.json() == {
        "data": {"book": {"nodes": [{"title": "Book", "author_id": 1}]}}
    }


@pytest.mark.asyncio
async def test_hidden_tables_left_out_of_schema(ds):
    response = await ds.client.get("/graphql/books.graphql")
    assert response.status_code == 200
    schema = response.text
    # book is visible, but nothing links to the hidden author or review tables
    assert "type book {" in schema
    assert "  author_id: Int\n" in schema
    assert "type author" not in schema
    assert "review" not in schema


@pytest.mark.asyncio
async def test_table_action_for_table_with_foreign_key_to_hidden_table(ds):
    response = await ds.client.get("/books/book")
    assert response.status_code == 200
    assert "GraphQL API for book" in response.text
