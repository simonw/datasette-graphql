from click import ClickException
from datasette import hookimpl
from datasette.utils.asgi import Response, NotFound, Forbidden
from datasette.plugins import pm
from datasette.resources import DatabaseResource
from graphql import graphql, print_schema
import json
from .utils import schema_for_database_via_cache
from . import hookspecs
import pathlib
import time
import urllib

pm.add_hookspecs(hookspecs)

DEFAULT_TIME_LIMIT_MS = 1000
DEFAULT_NUM_QUERIES_LIMIT = 100
TABLE_ACTION_DESCRIPTION = "Open example query for this table in GraphiQL"
DATABASE_ACTION_DESCRIPTION = "Query this database in GraphiQL"


async def post_body(request):
    body = b""
    more_body = True
    while more_body:
        message = await request.receive()
        assert message["type"] == "http.request", message
        body += message.get("body", b"")
        more_body = message.get("more_body", False)

    return body


async def view_graphql_schema(request, datasette):
    database = request.url_vars.get("database")
    try:
        db = datasette.get_database(database)
    except KeyError:
        raise NotFound("Database does not exist")
    await check_permissions(request, datasette, db.name)
    schema = await schema_for_database_via_cache(datasette, database=database)
    return Response.text(print_schema(schema.schema.graphql_schema))


CORS_HEADERS = {
    "Access-Control-Allow-Headers": "content-type",
    "Access-Control-Allow-Method": "POST",
    "Access-Control-Allow-Origin": "*",
    "Vary": "accept",
}


async def view_graphql(request, datasette):
    if request.method == "OPTIONS":
        return Response.text("ok", headers=CORS_HEADERS if datasette.cors else {})

    body = await post_body(request)
    database = request.url_vars.get("database")

    try:
        db = datasette.get_database(database)
    except KeyError:
        raise NotFound("Database does not exist")

    await check_permissions(request, datasette, db.name)

    if not body and "text/html" in request.headers.get("accept", ""):
        static = pathlib.Path(__file__).parent / "static"
        js_filenames = [p.name for p in static.glob("*.js")]
        # These need to be sorted so react loads first
        order = "react", "react-dom", "graphiql"
        js_filenames.sort(key=lambda filename: order.index(filename.split(".")[0]))
        return Response.html(
            await datasette.render_template(
                "graphiql.html",
                {
                    "database": database,
                    "graphiql_css": [p.name for p in static.glob("*.css")],
                    "graphiql_js": js_filenames,
                    "graphql_path": datasette.urls.path(_graphql_path(datasette)),
                },
                request=request,
            ),
            headers=CORS_HEADERS if datasette.cors else {},
        )

    if request.args.get("schema"):
        schema = (
            await schema_for_database_via_cache(datasette, database=database)
        ).schema
        return Response.text(print_schema(schema.graphql_schema))

    incoming = {}
    if body:
        incoming = json.loads(body)
        query = incoming.get("query")
        variables = incoming.get("variables")
        operation_name = incoming.get("operationName")
    else:
        query = request.args.get("query")
        variables = request.args.get("variables", "")
        if variables:
            variables = json.loads(variables)
        operation_name = request.args.get("operationName")

    if not query:
        return Response.json(
            {"error": "Missing query"},
            status=400,
            headers=CORS_HEADERS if datasette.cors else {},
        )

    result = await execute_graphql(
        datasette,
        database,
        query,
        variables=variables,
        operation_name=operation_name,
        actor=request.actor,
    )
    response = {"data": result.data}
    if result.errors:
        response["errors"] = [error.formatted for error in result.errors]

    return Response.json(
        response,
        status=200 if not result.errors else 500,
        headers=CORS_HEADERS if datasette.cors else {},
    )


async def execute_graphql(
    datasette, database, query, variables=None, operation_name=None, actor=None
):
    """
    Execute a GraphQL query against a database as the actor, with the
    configured execution limits. Used by the API and by the agent tools.
    Returns a graphql-core ExecutionResult.
    """
    schema = (await schema_for_database_via_cache(datasette, database=database)).schema
    config = datasette.plugin_config("datasette-graphql") or {}
    context = {
        "time_started": time.monotonic(),
        "time_limit_ms": config.get("time_limit_ms") or DEFAULT_TIME_LIMIT_MS,
        "num_queries_executed": 0,
        "num_queries_limit": config.get("num_queries_limit")
        or DEFAULT_NUM_QUERIES_LIMIT,
        # Table queries run as this actor, so their permissions apply
        "actor": actor,
    }
    return await schema.execute_async(
        query,
        operation_name=operation_name,
        variable_values=variables or {},
        context_value=context,
    )


async def can_view_database(datasette, actor, database):
    # This already incorporates instance-level permissions
    return await datasette.allowed(
        actor=actor,
        action="view-database",
        resource=DatabaseResource(database),
    )


async def check_permissions(request, datasette, database):
    if not await can_view_database(datasette, request.actor, database):
        raise Forbidden("view-database")


@hookimpl
def menu_links(datasette, actor):
    async def inner():
        # The menu links to the GraphQL API for the default database
        try:
            database = datasette.get_database().name
        except KeyError:
            return []
        if not await can_view_database(datasette, actor, database):
            return []
        graphql_path = _graphql_path(datasette)
        return [
            {"href": datasette.urls.path(graphql_path), "label": "GraphQL API"},
        ]

    return inner


def _graphql_path(datasette):
    config = datasette.plugin_config("datasette-graphql") or {}
    graphql_path = None
    if "path" not in config:
        graphql_path = "/graphql"
    else:
        graphql_path = config["path"]
    assert graphql_path.startswith("/") and not graphql_path.endswith(
        "/"
    ), '"path" must start with / and must not end with /'
    return graphql_path


@hookimpl
def register_routes(datasette):
    graphql_path = _graphql_path(datasette)
    return [
        (
            r"^{}/(?P<database>[^/]+)\.graphql$".format(graphql_path),
            view_graphql_schema,
        ),
        (r"^{}/(?P<database>[^/]+)$".format(graphql_path), view_graphql),
        (r"^{}$".format(graphql_path), view_graphql),
    ]


@hookimpl
def extra_template_vars(datasette, request):
    async def graphql_template_tag(query, database=None, variables=None):
        schema = (
            await schema_for_database_via_cache(datasette, database=database)
        ).schema
        result = await schema.execute_async(
            query,
            variable_values=variables or {},
            context_value={"actor": request.actor if request else None},
        )
        if result.errors:
            raise Exception(result.errors)
        else:
            return result.data

    return {
        "graphql": graphql_template_tag,
    }


@hookimpl
def startup(datasette):
    # Validate configuration
    config = datasette.plugin_config("datasette-graphql") or {}
    if "databases" in config:
        for database_name, database_config in config["databases"].items():
            try:
                datasette.get_database(database_name)
            except KeyError:
                raise ClickException(
                    "datasette-graphql config error: '{}' is not a connected database".format(
                        database_name
                    )
                )
            if database_config and "tables" in database_config:
                tables = database_config["tables"]
                if not isinstance(tables, list) or not all(
                    isinstance(name, str) for name in tables
                ):
                    raise ClickException(
                        "datasette-graphql config error: 'tables' for '{}' must be a list of names".format(
                            database_name
                        )
                    )


@hookimpl
def table_actions(datasette, actor, database, table):
    async def inner():
        if not await can_view_database(datasette, actor, database):
            return []
        graphql_path = datasette.urls.path(
            "{}/{}".format(_graphql_path(datasette), database)
        )
        db_schema = await schema_for_database_via_cache(datasette, database=database)
        try:
            example_query = await db_schema.table_classes[table].example_query()
        except KeyError:
            # https://github.com/simonw/datasette-graphql/issues/90
            return []
        return [
            {
                "href": "{}?query={}".format(
                    graphql_path, urllib.parse.quote(example_query)
                ),
                "label": "GraphQL API for {}".format(table),
                "description": TABLE_ACTION_DESCRIPTION,
            }
        ]

    return inner


@hookimpl
def database_actions(datasette, actor, database):
    async def inner():
        if not await can_view_database(datasette, actor, database):
            return []
        graphql_path = _graphql_path(datasette)
        if len(datasette.databases) > 1:
            return [
                {
                    "href": datasette.urls.path("{}/{}".format(graphql_path, database)),
                    "label": "GraphQL API for {}".format(database),
                    "description": DATABASE_ACTION_DESCRIPTION,
                }
            ]
        else:
            return [
                {
                    "href": datasette.urls.path(graphql_path),
                    "label": "GraphQL API",
                    "description": DATABASE_ACTION_DESCRIPTION,
                }
            ]

    return inner


@hookimpl
def register_agent_tools(datasette):
    # A datasette-agent hook, so this is only called when that is installed
    from .agent_tools import get_agent_tools

    return get_agent_tools(datasette)
