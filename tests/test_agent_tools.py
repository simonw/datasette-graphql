from datasette.app import Datasette
from types import SimpleNamespace
from urllib.parse import parse_qsl, urlsplit
import html
import json
import os
import pytest
import pytest_asyncio
import re
import sqlite_utils
import subprocess
import sys
from .fixtures import db_path, db_path2

pytest.importorskip("datasette_agent")

from datasette_agent.tools import get_agent_tools  # noqa: E402
from datasette_graphql import agent_tools  # noqa: E402

PANEL = SimpleNamespace(supports_browser_tasks=True)
NO_PANEL = SimpleNamespace(supports_browser_tasks=False)


@pytest_asyncio.fixture
async def ds(db_path, db_path2):
    return await started(Datasette([str(db_path), str(db_path2)]))


async def started(ds):
    # Permission checks need the actions registered at startup
    await ds.invoke_startup()
    return ds


def query_args(path):
    # The GraphiQL template decodes with decodeURIComponent, which does
    # not treat + as a space - so the URL must use %20
    assert "+" not in urlsplit(path).query
    return dict(parse_qsl(urlsplit(path).query))


@pytest.mark.asyncio
async def test_hook_registers_tools(ds):
    tools = {tool.name: tool for tool in await get_agent_tools(ds)}
    for name in ("graphql_schema", "graphql_query", "graphql_show_in_panel"):
        assert name in tools
        assert tools[name].description
        assert tools[name].input_schema["type"] == "object"
        assert "database" in tools[name].input_schema["required"]


def test_plugin_works_without_datasette_agent(db_path):
    # Simulate datasette-agent not being installed: make importing it fail,
    # and only load this plugin from the installed entry points
    code = (
        "import sys, asyncio\n"
        "sys.modules['datasette_agent'] = None\n"
        "from datasette.app import Datasette\n"
        "import datasette_graphql\n"
        "ds = Datasette([sys.argv[1]])\n"
        "response = asyncio.run(ds.client.post(\n"
        "    '/graphql', json={'query': '{ users { totalCount } }'}\n"
        "))\n"
        "# The hook is never called, so the tools module is never imported\n"
        "assert 'datasette_graphql.agent_tools' not in sys.modules\n"
        "print(response.json())\n"
    )
    output = subprocess.run(
        [sys.executable, "-c", code, str(db_path)],
        capture_output=True,
        text=True,
        env={**os.environ, "DATASETTE_LOAD_PLUGINS": "datasette-graphql"},
    )
    assert (
        output.stdout.strip() == "{'data': {'users': {'totalCount': 2}}}"
    ), output.stderr


# graphql_schema


@pytest.mark.asyncio
async def test_schema_overview(ds):
    result = json.loads(await agent_tools.graphql_schema(ds, None, database="test"))
    assert result["ok"] is True
    assert result["graphql_path"] == "/graphql/test"
    overview = result["overview"]
    # Tables with their list and single-row fields and primary keys
    assert "repos_row(id: Int)" in overview
    assert "issues" in overview
    # Foreign keys and reverse relations, with the related table
    assert "owner: users" in overview
    assert "issues_by_user_list: issues" in overview
    # Names that differ from the SQL name are mapped
    assert '_1_images (SQL table "1_images")' in overview
    assert "[search]" in overview
    # Conventions
    conventions = result["conventions"]
    for snippet in ("first:", "after:", "filter:", "sort_desc:", "search:", "nodes"):
        assert snippet in conventions
    assert result["truncated"] is False


@pytest.mark.asyncio
async def test_schema_overview_truncated_for_large_database(tmp_path):
    path = tmp_path / "big.db"
    db = sqlite_utils.Database(path)
    for i in range(300):
        db["table_number_{}".format(i)].insert(
            {"column_{}".format(j): j for j in range(10)}
        )
    db.close()
    ds = await started(Datasette([str(path)]))
    output = await agent_tools.graphql_schema(ds, None, database="big")
    assert len(output) < 10000
    result = json.loads(output)
    assert result["truncated"] is True
    assert "table_number_0" in result["overview"]
    # Every table is still named, even if its details were cut
    assert "table_number_299" in output


@pytest.mark.asyncio
async def test_schema_for_table(ds):
    result = json.loads(
        await agent_tools.graphql_schema(ds, None, database="test", table="repos")
    )
    assert result["ok"] is True
    assert result["table"] == "repos"
    sdl = result["sdl"]
    assert "type repos {" in sdl
    assert "input reposFilter {" in sdl
    assert "enum reposSort {" in sdl
    assert "type reposCollection {" in sdl
    # The Query fields for this table, with their arguments
    assert "repos(" in sdl and "repos_row(" in sdl
    assert "search: String" in sdl
    assert "input StringOperations {" in sdl
    db_schema = await agent_tools.schema_for_database_via_cache(ds, "test")
    assert (
        result["example_query"]
        == await db_schema.table_classes["repos"].example_query()
    )


@pytest.mark.asyncio
async def test_schema_for_table_by_graphql_name(ds):
    result = json.loads(
        await agent_tools.graphql_schema(ds, None, database="test", table="_1_images")
    )
    assert result["table"] == "1_images"
    assert "type _1_images {" in result["sdl"]


@pytest.mark.asyncio
async def test_schema_unknown_table(ds):
    result = json.loads(
        await agent_tools.graphql_schema(ds, None, database="test", table="nope")
    )
    assert result["ok"] is False
    assert "repos" in result["available_tables"]


@pytest.mark.asyncio
async def test_schema_unknown_database(ds):
    result = json.loads(await agent_tools.graphql_schema(ds, None, database="nope"))
    assert result["ok"] is False
    assert result["available_databases"] == ["test", "test2"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tool,kwargs",
    (
        (agent_tools.graphql_schema, {}),
        (agent_tools.graphql_query, {"query": "{ test_table { totalCount } }"}),
        (
            agent_tools.graphql_show_in_panel,
            {"query": "{ test_table { totalCount } }", "context": PANEL},
        ),
    ),
)
async def test_permission_denied(db_path, db_path2, tool, kwargs):
    ds = Datasette(
        [str(db_path), str(db_path2)],
        config={"databases": {"test2": {"allow": {"id": "root"}}}},
    )
    await started(ds)
    result = json.loads(await tool(ds, None, database="test2", **kwargs))
    assert result["ok"] is False
    assert result["available_databases"] == ["test"]
    assert "_panel_url" not in result
    # root can use it
    result = json.loads(await tool(ds, {"id": "root"}, database="test2", **kwargs))
    assert result["ok"] is True


# graphql_query


@pytest.mark.asyncio
async def test_query(ds):
    query = "{ users(sort: id) { totalCount nodes { id name } } }"
    result = json.loads(await agent_tools.graphql_query(ds, None, "test", query))
    assert result["ok"] is True
    assert result["data"] == {
        "users": {
            "totalCount": 2,
            "nodes": [{"id": 1, "name": "cleopaws"}, {"id": 2, "name": "simonw"}],
        }
    }
    assert "errors" not in result
    html = result["_html"]
    assert "<td>cleopaws</td>" in html
    assert '<p class="agent-sql-edit-link">' in html
    href = html.split('href="')[1].split('"')[0].replace("&amp;", "&")
    assert href.startswith("/graphql/test?")
    assert query_args(href) == {"query": query, "run": "1"}


@pytest.mark.asyncio
async def test_query_variables_and_operation_name(ds):
    query = (
        "query one($id: Int!) { users_row(id: $id) { name } }\n"
        "query two { users { totalCount } }"
    )
    result = json.loads(
        await agent_tools.graphql_query(
            ds, None, "test", query, variables={"id": 2}, operation_name="one"
        )
    )
    assert result["ok"] is True
    assert result["data"] == {"users_row": {"name": "simonw"}}
    href = result["_html"].split('href="')[1].split('"')[0].replace("&amp;", "&")
    args = query_args(href)
    assert json.loads(args["variables"]) == {"id": 2}
    assert args["operationName"] == "one"


@pytest.mark.asyncio
async def test_query_validation_errors_not_executed(ds):
    result = json.loads(
        await agent_tools.graphql_query(ds, None, "test", "{ user { nodes { name } } }")
    )
    assert result["ok"] is False
    error = result["errors"][0]
    assert "Did you mean" in error["message"]
    assert error["locations"] == [{"line": 1, "column": 3}]
    assert "data" not in result


@pytest.mark.asyncio
async def test_query_syntax_error(ds):
    result = json.loads(
        await agent_tools.graphql_query(ds, None, "test", "{ users { nodes { name }")
    )
    assert result["ok"] is False
    assert result["errors"][0]["message"].startswith("Syntax Error")
    assert result["errors"][0]["locations"][0]["line"] == 1


@pytest.mark.asyncio
async def test_query_execution_error_uses_actor(tmp_path):
    path = tmp_path / "data.db"
    db = sqlite_utils.Database(path)
    db["secret"].insert({"id": 1, "name": "hidden"}, pk="id")
    db.close()
    ds = Datasette(
        [str(path)],
        config={
            "databases": {"data": {"tables": {"secret": {"allow": {"id": "root"}}}}}
        },
    )
    await started(ds)
    query = "{ secret { nodes { name } } }"
    result = json.loads(await agent_tools.graphql_query(ds, None, "data", query))
    assert result["ok"] is False
    assert result["errors"][0]["message"] == (
        "403: You do not have permission to view this table"
    )
    result = json.loads(
        await agent_tools.graphql_query(ds, {"id": "root"}, "data", query)
    )
    assert result["data"] == {"secret": {"nodes": [{"name": "hidden"}]}}


@pytest.mark.asyncio
async def test_query_escapes_html(tmp_path):
    path = tmp_path / "data.db"
    db = sqlite_utils.Database(path)
    db["things"].insert({"id": 1, "name": "<script>alert(1)</script>"}, pk="id")
    db.close()
    ds = await started(Datasette([str(path)]))
    query = "{ things(where: \"name != '<b>'\") { nodes { name } } }"
    result = json.loads(await agent_tools.graphql_query(ds, None, "data", query))
    assert result["ok"] is True
    html = result["_html"]
    assert "<script>" not in html
    assert "<b>" not in html
    assert "&lt;script&gt;" in html


@pytest.mark.asyncio
async def test_query_large_result_truncated(tmp_path):
    path = tmp_path / "data.db"
    db = sqlite_utils.Database(path)
    db["rows"].insert_all([{"id": i, "text": "x" * 100} for i in range(500)], pk="id")
    db.close()
    ds = await started(Datasette([str(path)]))
    output = await agent_tools.graphql_query(
        ds, None, "data", "{ rows(first: 500) { totalCount nodes { id text } } }"
    )
    result = json.loads(output)
    model_view = json.dumps({k: v for k, v in result.items() if not k.startswith("_")})
    assert len(model_view) < 10000
    assert result["ok"] is True
    assert result["data_truncated"] is True
    assert result["data"]["rows"]["totalCount"] == 500
    assert 0 < len(result["data"]["rows"]["nodes"]) < 500


# graphql_show_in_panel


def copy_curl_button(tool_html):
    "The path and JSON body the Copy as cURL button would send"
    button = re.search(r"<button[^>]*>Copy as cURL</button>", tool_html).group(0)
    attrs = {
        name: html.unescape(value)
        for name, value in re.findall(r'(data-\w+)="([^"]*)"', button)
    }
    return attrs["data-path"], json.loads(attrs["data-body"])


@pytest.mark.asyncio
async def test_query_has_copy_as_curl_button(ds):
    query = "query one($id: Int!) { users_row(id: $id) { name } }"
    result = json.loads(
        await agent_tools.graphql_query(
            ds, None, "test", query, variables={"id": 2}, operation_name="one"
        )
    )
    # The button sits next to the Open in GraphiQL link
    assert re.search(r"Open in GraphiQL</a><button", result["_html"])
    path, body = copy_curl_button(result["_html"])
    assert path == "/graphql/test"
    assert body == {"query": query, "variables": {"id": 2}, "operationName": "one"}
    # What curl would send gets the same answer from the API
    response = await ds.client.post(path, json=body)
    assert response.json() == {"data": result["data"]}


@pytest.mark.asyncio
async def test_show_in_panel_has_copy_as_curl_button(ds):
    result = json.loads(
        await agent_tools.graphql_show_in_panel(
            ds, None, context=PANEL, database="test", query="{users{totalCount}}"
        )
    )
    path, body = copy_curl_button(result["_html"])
    assert path == "/graphql/test"
    # The pretty-printed query, as shown in the panel
    assert body == {"query": result["query"]}


@pytest.mark.asyncio
async def test_show_in_panel(ds):
    result = json.loads(
        await agent_tools.graphql_show_in_panel(
            ds,
            None,
            context=PANEL,
            database="test",
            query="{users(first:1){nodes{name}}}",
            variables={"a": 1},
        )
    )
    assert result["ok"] is True
    pretty = "{\n  users(first: 1) {\n    nodes {\n      name\n    }\n  }\n}"
    assert result["query"] == pretty
    panel_url = result["_panel_url"]
    assert panel_url.startswith("/graphql/test?")
    args = query_args(panel_url)
    assert args["query"] == pretty
    assert json.loads(args["variables"]) == {"a": 1}
    assert args["run"] == "1"
    assert "data-agent-panel-link" in result["_html"]
    assert 'href="{}"'.format(panel_url.replace("&", "&amp;")) in result["_html"]
    # The page itself renders
    response = await ds.client.get(panel_url, headers={"Accept": "text/html"})
    assert response.status_code == 200
    assert "GraphiQL" in response.text


@pytest.mark.asyncio
async def test_show_in_panel_keeps_comments(ds):
    query = "# Two users\n{ users(first: 2) { nodes { name } } }"
    result = json.loads(
        await agent_tools.graphql_show_in_panel(
            ds, None, context=PANEL, database="test", query=query
        )
    )
    assert result["ok"] is True
    assert query_args(result["_panel_url"])["query"] == query


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "query,variables,expected",
    (
        ("{ users { nodes { nam } } }", None, "Did you mean 'name'?"),
        ("{ users { nodes { name }", None, "Syntax Error"),
        (
            "query q($id: Int!) { users_row(id: $id) { name } }",
            None,
            "Variable '$id' of required type 'Int!' was not provided.",
        ),
        (
            "query q($id: Int!) { users_row(id: $id) { name } }",
            {"id": "x"},
            "Variable '$id' got invalid value 'x'",
        ),
    ),
)
async def test_show_in_panel_invalid_query_does_not_open_panel(
    ds, query, variables, expected
):
    result = json.loads(
        await agent_tools.graphql_show_in_panel(
            ds, None, context=PANEL, database="test", query=query, variables=variables
        )
    )
    assert result["ok"] is False
    assert "_panel_url" not in result
    assert "_html" not in result
    assert expected in result["errors"][0]["message"]
    assert result["errors"][0]["locations"][0]["line"] == 1


@pytest.mark.asyncio
async def test_show_in_panel_requires_interactive_chat(ds):
    result = json.loads(
        await agent_tools.graphql_show_in_panel(
            ds,
            None,
            context=NO_PANEL,
            database="test",
            query="{ users { totalCount } }",
        )
    )
    assert result["ok"] is False
    assert "_panel_url" not in result


@pytest.mark.asyncio
async def test_base_url_and_custom_path(db_path):
    ds = Datasette(
        [str(db_path)],
        settings={"base_url": "/prefix/"},
        config={"plugins": {"datasette-graphql": {"path": "/-/graphql"}}},
    )
    await started(ds)
    result = json.loads(
        await agent_tools.graphql_show_in_panel(
            ds, None, context=PANEL, database="test", query="{ users { totalCount } }"
        )
    )
    assert result["_panel_url"].startswith("/prefix/-/graphql/test?")
    result = json.loads(
        await agent_tools.graphql_query(ds, None, "test", "{ users { totalCount } }")
    )
    assert 'href="/prefix/-/graphql/test?' in result["_html"]
    assert copy_curl_button(result["_html"])[0] == "/prefix/-/graphql/test"
    result = json.loads(await agent_tools.graphql_schema(ds, None, database="test"))
    assert result["graphql_path"] == "/prefix/-/graphql/test"


# The run=1 parameter in the GraphiQL template


@pytest.mark.asyncio
async def test_graphiql_template_supports_run_parameter(ds):
    response = await ds.client.get("/graphql/test", headers={"Accept": "text/html"})
    html = response.text
    # run is read from the URL, removed from the parameters that are
    # written back to the URL, and triggers execution once the editors exist
    assert "parameters.run === '1'" in html
    assert "delete parameters.run" in html
    assert "useExecutionContext" in html
    # and only for queries, never a mutation or subscription
    assert "operation.operation === 'query'" in html
