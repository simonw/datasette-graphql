"""
Tools for Datasette Agent (https://github.com/datasette/datasette-agent)
that help the agent write GraphQL queries, run them and show them to the
user in GraphiQL in the panel next to the chat.

This module is only imported if datasette-agent is installed.
"""

from datasette_agent.tools import AgentTool
from graphene.utils.str_converters import to_camel_case
from graphql import (
    GraphQLError,
    GraphQLObjectType,
    get_named_type,
    get_operation_ast,
    parse,
    print_ast,
    print_type,
    validate,
)
from graphql.execution.values import get_variable_values
import html
import json
import re
from urllib.parse import quote, urlencode

from . import _graphql_path, can_view_database, execute_graphql
from .utils import schema_for_database_via_cache

# Datasette Agent cuts tool output the model sees at 10,000 characters -
# these limits keep each result under that, so the tools can say what
# they cut instead of the agent truncating arbitrary values
OVERVIEW_LIMIT = 6000
SDL_LIMIT = 6000
EXAMPLE_QUERY_LIMIT = 2500
DATA_LIMIT = 7000
# Rows shown to the user in the chat for each top-level field
HTML_MAX_ROWS = 20
HTML_MAX_CELL = 200
# Datasette Agent ignores panel addresses longer than this when telling
# the model what the user has open
MAX_PANEL_URL_LENGTH = 2000

WORKFLOW = """Workflow for helping a user build a GraphQL query: call graphql_schema for the database (then with table= for the tables you need), draft the query, run it with graphql_query to check it works and returns what the user wants, then show it to the user with graphql_show_in_panel."""

GRAPHQL_SCHEMA_DESCRIPTION = (
    """Describe the GraphQL API for a Datasette database, so you can write GraphQL queries against it.

Use the GraphQL tools instead of SQL when the user asks for GraphQL, wants a query to use as an API from their own application, or wants nested related data (rows plus the rows they link to, or that link to them) in a single request. For questions you can answer yourself, SQL is usually simpler.

Without table, returns an overview: every table and view with its query fields and fields, and the conventions this API uses for filtering, sorting, search, pagination and related rows. With table (the SQL table name or its GraphQL name), returns the GraphQL SDL for that table's types, the arguments its query fields take, and an example query.

"""
    + WORKFLOW
)

GRAPHQL_QUERY_DESCRIPTION = (
    """Run a GraphQL query against a Datasette database, as the current user, and return the data and any errors.

The query is checked against the schema first: invalid queries are not run, and their errors give line and column numbers and often suggest the right name. Results that are too large are cut down, and data_truncated says so - ask for fewer rows with first: or fewer fields. The user sees a preview of the results and a link to open the query in GraphiQL.

The API is read-only. Pass variables as a JSON object when the query declares $variables, and operation_name when it contains more than one operation.

"""
    + WORKFLOW
)

GRAPHQL_SHOW_IN_PANEL_DESCRIPTION = (
    """Open a GraphQL query in GraphiQL, the interactive GraphQL editor, in the panel next to the chat. The query runs automatically, so the user sees the results straight away, and they can edit and re-run it there.

Use this to hand a query to the user once it works - run it with graphql_query first. The query is checked against the schema before the panel opens: if it is invalid nothing is opened and the errors come back to you to fix. The query is reformatted for readability.

The user may edit the query in the panel. When they send a message you are told the page open in the panel: for GraphiQL that is the GraphQL path with the user's current query, URL-encoded, in its query parameter (and their variables in variables). Read it to see their changes and build on their version rather than your earlier one.

Only available in the interactive web chat.

"""
    + WORKFLOW
)

CONVENTIONS = """Each table or view has two query fields:
- {table}(...) returns rows as a {table}Collection: {{ totalCount pageInfo {{ hasNextPage endCursor }} nodes {{ ...fields }} }} (or edges {{ cursor node {{ ...fields }} }}). It returns 10 rows unless you pass first: N. For the next page pass after: "<endCursor from the previous page>".
- {table_row}(<primary key arguments>) returns one row object, or null.
Both take filter: {{column: {{operation: value}}}} - text columns support eq, not, contains, startswith, endswith, gt, gte, lt, lte, like, notlike, glob, in, notin, arraycontains, date, isnull, notnull, isblank, notblank; integer and float columns support eq, not, gt, gte, lt, lte, in, notin, arraycontains, isnull, notnull, isblank, notblank. Several columns in one filter are combined with AND. Also where: "<SQL WHERE clause fragment>" (needs permission to execute SQL), sort: column or {sort_desc}: column (enum values, not strings), and search: "terms" for full-text search on tables marked [search].
Foreign key columns are objects: select fields inside them, e.g. owner {{ id name }}. Rows from other tables that have a foreign key to this one are fields named {other_list} (or {other_by_column_list} when that table has several foreign keys here); they take the same arguments as a table's query field and return a Collection.
Names are made GraphQL-safe: characters other than letters, digits and _ become _, a name starting with a digit gets a _ prefix, and Python keywords and "description" get a _ suffix (description_). Use the names exactly as listed.
The API is read-only: there are no mutations.{camel}"""


def _json(data):
    return json.dumps(data, default=repr)


def _error(message, **extra):
    return _json({"ok": False, "error": message, **extra})


async def _available_databases(datasette, actor):
    return [
        name
        for name in datasette.databases
        if await can_view_database(datasette, actor, name)
    ]


async def _check_database(datasette, actor, database):
    "Returns an error JSON string if the actor cannot use this database"
    if database in datasette.databases and await can_view_database(
        datasette, actor, database
    ):
        return None
    return _error(
        "Database {!r} does not exist or you do not have permission to view it".format(
            database
        ),
        available_databases=await _available_databases(datasette, actor),
    )


def _graphql_database_path(datasette, database):
    return datasette.urls.path(
        "{}/{}".format(_graphql_path(datasette), quote(database, safe=""))
    )


def graphiql_url(datasette, database, query, variables=None, operation_name=None):
    "URL to GraphiQL with this query filled in, which runs it on load"
    args = {"query": query}
    if variables:
        args["variables"] = json.dumps(variables, indent=2)
    if operation_name:
        args["operationName"] = operation_name
    args["run"] = "1"
    # The template decodes with decodeURIComponent(), which needs %20 not +
    return "{}?{}".format(
        _graphql_database_path(datasette, database),
        urlencode(args, quote_via=quote),
    )


def _format_errors(errors):
    formatted = []
    for error in errors:
        item = {"message": error.message}
        if error.locations:
            item["locations"] = [
                {"line": location.line, "column": location.column}
                for location in error.locations
            ]
        if error.path:
            item["path"] = error.path
        formatted.append(item)
    return formatted


def _normalize_variables(variables):
    "Returns (variables, error message)"
    if variables is None or variables == "":
        return None, None
    if isinstance(variables, str):
        try:
            variables = json.loads(variables)
        except ValueError as ex:
            return None, "variables is not valid JSON: {}".format(ex)
    if not isinstance(variables, dict):
        return None, "variables must be a JSON object"
    return variables, None


def check_query(graphql_schema, query, variables=None, operation_name=None):
    """
    Parse and validate the query against the schema, and check the
    variables against the operation that would run. Returns (document,
    errors) - errors is a list of GraphQLError.
    """
    try:
        document = parse(query)
    except GraphQLError as error:
        return None, [error]
    errors = validate(graphql_schema, document)
    if errors:
        return None, errors
    operation = get_operation_ast(document, operation_name)
    if operation is None:
        if operation_name:
            message = "Unknown operation named '{}'.".format(operation_name)
        else:
            message = (
                "The query contains several operations: pass operation_name "
                "to say which one to run."
            )
        return None, [GraphQLError(message)]
    coerced = get_variable_values(
        graphql_schema, operation.variable_definitions or [], variables or {}
    )
    if isinstance(coerced, list):
        return None, coerced
    return document, []


def _invalid_query(errors):
    return _json(
        {
            "ok": False,
            "error": "The query is not valid",
            "errors": _format_errors(errors),
        }
    )


# graphql_schema


def _table_entries(db_schema):
    """
    One entry per table, in schema order: its SQL name, its list and row
    query fields, and its node type - all read from the generated schema
    so they reflect renamed tables, columns and auto_camelcase.
    """
    graphql_schema = db_schema.schema.graphql_schema
    node_types = {
        cls._meta.name: table for table, cls in db_schema.table_classes.items()
    }
    collection_types = {
        cls._meta.name: table
        for table, cls in db_schema.table_collection_classes.items()
    }
    entries = {}
    other_fields = []
    for name, field in graphql_schema.query_type.fields.items():
        type_name = get_named_type(field.type).name
        if type_name in collection_types:
            entry = entries.setdefault(collection_types[type_name], {})
            entry["list_field"] = (name, field)
        elif type_name in node_types:
            entry = entries.setdefault(node_types[type_name], {})
            entry["row_field"] = (name, field)
        else:
            other_fields.append((name, field))
    for table, entry in entries.items():
        entry["table"] = table
        entry["node_type"] = graphql_schema.get_type(
            db_schema.table_classes[table]._meta.name
        )
    return list(entries.values()), other_fields


def _field_signature(name, field, skip_args=()):
    args = ", ".join(
        "{}: {}".format(arg_name, arg.type)
        for arg_name, arg in field.args.items()
        if arg_name not in skip_args
    )
    return "{}({})".format(name, args)


def _describe_table(entry):
    list_name, list_field = entry["list_field"]
    heading = list_name
    # The description is "Rows from the {name} table" or "... view"
    is_view = (list_field.description or "").endswith(" view")
    if entry["table"] != list_name:
        heading += ' (SQL {} "{}")'.format(
            "view" if is_view else "table",
            entry["table"],
        )
    elif is_view:
        heading += " (view)"
    if "search" in list_field.args:
        heading += " [search]"
    if "row_field" in entry:
        row_name, row_field = entry["row_field"]
        heading += " - row: " + _field_signature(
            row_name, row_field, skip_args=list_field.args
        )
    fields = ", ".join(
        "{}: {}".format(name, field.type)
        for name, field in entry["node_type"].fields.items()
    )
    return "{}\n  {}\n".format(heading, fields)


async def _schema_overview(datasette, database, db_schema):
    entries, other_fields = _table_entries(db_schema)
    camel = (datasette.plugin_config("datasette-graphql") or {}).get(
        "auto_camelcase", False
    )
    name = to_camel_case if camel else (lambda s: s)
    conventions = CONVENTIONS.format(
        table="TABLE",
        table_row=name("TABLE_row"),
        sort_desc=name("sort_desc"),
        other_list=name("OTHER_list"),
        other_by_column_list=name("OTHER_by_COLUMN_list"),
        camel=(
            "\nauto_camelcase is on, so field and argument names are camelCased."
            if camel
            else ""
        ),
    )
    lines = []
    if other_fields:
        lines.append(
            "Other query fields: {}\n".format(
                ", ".join(
                    "{}: {}".format(_field_signature(n, f), f.type)
                    for n, f in other_fields
                )
            )
        )
    # Describe as many tables as fit, then name the rest
    names = [entry["list_field"][0] for entry in entries]
    used = sum(len(line) for line in lines)
    described = 0
    for i, entry in enumerate(entries):
        description = _describe_table(entry)
        rest = len(", ".join(names[i + 1 :]))
        if used + len(description) + rest > OVERVIEW_LIMIT:
            break
        lines.append(description)
        used += len(description)
        described += 1
    truncated = described < len(entries)
    if truncated:
        remaining = names[described:]
        shown = []
        for table_name in remaining:
            if used + len(table_name) + 2 > OVERVIEW_LIMIT:
                break
            shown.append(table_name)
            used += len(table_name) + 2
        line = "Not described here - call graphql_schema with table= for details: {}".format(
            ", ".join(shown)
        )
        if len(shown) < len(remaining):
            line += " ... and {} more".format(len(remaining) - len(shown))
        lines.append(line + "\n")
    return {
        "ok": True,
        "database": database,
        "graphql_path": _graphql_database_path(datasette, database),
        "table_count": len(entries),
        "overview": "".join(lines),
        "truncated": truncated,
        "conventions": conventions,
    }


_description_re = re.compile(r'^[ \t]*""".*?"""\n', re.DOTALL | re.MULTILINE)


def _without_descriptions(sdl):
    sdl = _description_re.sub("", sdl)
    return "\n".join(line for line in sdl.split("\n") if line.strip())


async def _schema_for_table(datasette, database, db_schema, table):
    entries, _ = _table_entries(db_schema)
    entry = None
    for candidate in entries:
        if table in (
            candidate["table"],
            candidate["list_field"][0],
            candidate["node_type"].name,
        ):
            entry = candidate
            break
    if entry is None:
        return {
            "ok": False,
            "error": "Table {!r} not found in database {!r}".format(table, database),
            "available_tables": [candidate["table"] for candidate in entries],
        }
    graphql_schema = db_schema.schema.graphql_schema
    query_fields = {name: field for name, field in [entry["list_field"]]}
    if "row_field" in entry:
        query_fields[entry["row_field"][0]] = entry["row_field"][1]
    node_name = entry["node_type"].name
    type_names = [
        node_name,
        node_name + "Collection",
        node_name + "Edge",
        node_name + "Filter",
        node_name + "Sort",
        node_name + "SortDesc",
    ]
    filter_type = graphql_schema.get_type(node_name + "Filter")
    operations = sorted(
        {get_named_type(field.type).name for field in filter_type.fields.values()}
    )
    # Descriptions are left out of the table's own types, where they
    # repeat for every argument, but kept for the filter operations
    pieces = [
        (
            "Query",
            _without_descriptions(print_type(GraphQLObjectType("Query", query_fields))),
        )
    ] + [
        (
            type_name,
            (
                print_type(graphql_schema.get_type(type_name))
                if type_name in operations
                else _without_descriptions(
                    print_type(graphql_schema.get_type(type_name))
                )
            ),
        )
        for type_name in type_names + operations
        if graphql_schema.get_type(type_name) is not None
    ]
    sdl = []
    omitted = []
    used = 0
    for type_name, piece in pieces:
        if used + len(piece) + 2 <= SDL_LIMIT:
            sdl.append(piece)
            used += len(piece) + 2
        elif type_name == node_name:
            # The fields matter most - show as many as fit
            sdl.append(piece[: max(SDL_LIMIT - used - 20, 0)] + "\n  ...")
            used = SDL_LIMIT
            omitted.append(type_name + " (cut short)")
        else:
            omitted.append(type_name)
    example_query = await db_schema.table_classes[entry["table"]].example_query()
    result = {
        "ok": True,
        "database": database,
        "table": entry["table"],
        "sdl": "\n\n".join(sdl),
        "example_query": example_query[:EXAMPLE_QUERY_LIMIT],
        "truncated": bool(omitted) or len(example_query) > EXAMPLE_QUERY_LIMIT,
    }
    if omitted:
        result["omitted_types"] = omitted
    return result


async def graphql_schema(datasette, actor, database, table=None):
    error = await _check_database(datasette, actor, database)
    if error:
        return error
    db_schema = await schema_for_database_via_cache(datasette, database=database)
    if table:
        return _json(await _schema_for_table(datasette, database, db_schema, table))
    return _json(await _schema_overview(datasette, database, db_schema))


# graphql_query


def _trim_lists(value, max_items):
    if isinstance(value, list):
        return [_trim_lists(item, max_items) for item in value[:max_items]]
    if isinstance(value, dict):
        return {key: _trim_lists(item, max_items) for key, item in value.items()}
    return value


def _cap_data(data):
    "Returns (data, truncated) with data small enough for the model"
    if len(_json(data)) <= DATA_LIMIT:
        return data, False
    for max_items in (50, 20, 10, 5, 3, 1):
        trimmed = _trim_lists(data, max_items)
        if len(_json(trimmed)) <= DATA_LIMIT:
            return trimmed, True
    # Even one item per list is too big: show the start of the JSON
    return _json(data)[:DATA_LIMIT], True


def _cell(value):
    if value is None:
        text = ""
    elif isinstance(value, (dict, list)):
        text = json.dumps(value, default=repr)
    else:
        text = str(value)
    if len(text) > HTML_MAX_CELL:
        text = text[:HTML_MAX_CELL] + "…"
    return "<td>{}</td>".format(html.escape(text))


def _rows_html(rows, total=None):
    columns = []
    for row in rows:
        for key in row:
            if key not in columns:
                columns.append(key)
    shown = rows[:HTML_MAX_ROWS]
    head = "".join("<th>{}</th>".format(html.escape(str(c))) for c in columns)
    body = "".join(
        "<tr>{}</tr>".format("".join(_cell(row.get(c)) for c in columns))
        for row in shown
    )
    foot = ""
    count = total if isinstance(total, int) else len(rows)
    if count > len(shown):
        foot = '<tfoot><tr><td colspan="{}">Showing {} of {} rows</td></tr></tfoot>'.format(
            max(len(columns), 1), len(shown), count
        )
    return (
        '<div class="agent-sql-result-scroll"><table class="agent-sql-result">'
        "<thead><tr>{}</tr></thead><tbody>{}</tbody>{}</table></div>"
    ).format(head, body, foot)


def _result_html(data, errors):
    parts = []
    for key, value in (data or {}).items():
        rows = None
        total = None
        if isinstance(value, dict) and isinstance(value.get("nodes"), list):
            rows = value["nodes"]
            total = value.get("totalCount")
        elif isinstance(value, dict):
            rows = [value]
        elif isinstance(value, list) and all(isinstance(v, dict) for v in value):
            rows = value
        if rows is not None and all(isinstance(row, dict) for row in rows):
            caption = html.escape(key)
            if isinstance(total, int):
                caption += " - {} total".format(total)
            parts.append("<p><strong>{}</strong></p>".format(caption))
            parts.append(_rows_html(rows, total) if rows else "<p>No rows</p>")
        else:
            parts.append(
                "<p><strong>{}</strong></p><pre>{}</pre>".format(
                    html.escape(key),
                    html.escape(json.dumps(value, indent=2, default=repr)[:2000]),
                )
            )
    if errors:
        parts.append(
            "<pre>{}</pre>".format(
                html.escape("\n".join(error["message"] for error in errors))
            )
        )
    return "".join(parts)


# Copies with the clipboard API, falling back to a hidden textarea on
# pages that are not a secure context (plain http on another host)
_COPY_CURL_JS = """
const b = this;
const q = s => "'" + s.replace(/'/g, "'\\\\''") + "'";
const cmd = 'curl ' + q(location.origin + b.dataset.path)
  + " -H 'Content-Type: application/json' --data-raw " + q(b.dataset.body);
const done = () => {
  b.textContent = 'Copied';
  clearTimeout(b._reset);
  b._reset = setTimeout(() => { b.textContent = 'Copy as cURL'; }, 1500);
};
const fallback = () => {
  const t = document.createElement('textarea');
  t.value = cmd;
  t.style.position = 'fixed';
  t.style.opacity = '0';
  document.body.appendChild(t);
  t.select();
  const ok = document.execCommand('copy');
  t.remove();
  if (ok) done();
};
if (navigator.clipboard && window.isSecureContext) {
  navigator.clipboard.writeText(cmd).then(done, fallback);
} else {
  fallback();
}
""".strip()

_COPY_CURL_STYLE = (
    "display:inline-flex;align-items:center;margin-left:4px;padding:2px 6px;"
    "border:1px solid #d0d7de;border-radius:3px;background:#fff;color:#57606a;"
    "font:inherit;font-weight:500;cursor:pointer"
)


def _copy_curl_button(datasette, database, query, variables=None, operation_name=None):
    "Button that copies a curl command running this query against the API"
    body = {"query": query}
    if variables:
        body["variables"] = variables
    if operation_name:
        body["operationName"] = operation_name
    return (
        '<button type="button" class="graphql-copy-curl" style="{}" '
        'data-path="{}" data-body="{}" onclick="{}">Copy as cURL</button>'
    ).format(
        _COPY_CURL_STYLE,
        html.escape(_graphql_database_path(datasette, database)),
        html.escape(json.dumps(body)),
        html.escape(_COPY_CURL_JS),
    )


def _graphiql_link(url, text, panel=False, extra=""):
    return '<p class="agent-sql-edit-link"><a href="{}"{}>{}</a>{}</p>'.format(
        html.escape(url), " data-agent-panel-link" if panel else "", text, extra
    )


async def graphql_query(
    datasette, actor, database, query, variables=None, operation_name=None
):
    error = await _check_database(datasette, actor, database)
    if error:
        return error
    variables, variables_error = _normalize_variables(variables)
    if variables_error:
        return _error(variables_error)
    db_schema = await schema_for_database_via_cache(datasette, database=database)
    _, errors = check_query(
        db_schema.schema.graphql_schema, query, variables, operation_name
    )
    if errors:
        return _invalid_query(errors)
    result = await execute_graphql(
        datasette,
        database,
        query,
        variables=variables,
        operation_name=operation_name,
        actor=actor,
    )
    output = {"ok": not result.errors}
    errors = _format_errors(result.errors or [])
    data, truncated = _cap_data(result.data)
    output["data"] = data
    if truncated:
        output["data_truncated"] = True
        output["note"] = (
            "The data was too large to show you in full, so lists were cut "
            "short - totalCount is still accurate. Ask for fewer rows or fields "
            "if you need to see everything."
        )
    if errors:
        output["errors"] = errors
    output["_html"] = _result_html(result.data, errors) + _graphiql_link(
        graphiql_url(datasette, database, query, variables, operation_name),
        "Open in GraphiQL",
        extra=_copy_curl_button(datasette, database, query, variables, operation_name),
    )
    return _json(output)


# graphql_show_in_panel


def _pretty(document, query):
    # print_ast() drops comments - keep the query as written if it has any
    if "#" in query:
        return query.strip()
    return print_ast(document)


async def graphql_show_in_panel(
    datasette, actor, context, database, query, variables=None, operation_name=None
):
    if not context.supports_browser_tasks:
        return _error(
            "The panel is only available in the interactive web chat - use "
            "graphql_query to run the query instead"
        )
    error = await _check_database(datasette, actor, database)
    if error:
        return error
    variables, variables_error = _normalize_variables(variables)
    if variables_error:
        return _error(variables_error)
    db_schema = await schema_for_database_via_cache(datasette, database=database)
    document, errors = check_query(
        db_schema.schema.graphql_schema, query, variables, operation_name
    )
    if errors:
        return _invalid_query(errors)
    pretty = _pretty(document, query)
    url = graphiql_url(datasette, database, pretty, variables, operation_name)
    output = {
        "ok": True,
        "query": pretty,
        "message": (
            "GraphiQL is now showing this query in the panel next to the chat, "
            "and is running it"
        ),
        "_panel_url": url,
        "_html": _graphiql_link(
            url,
            "Opened in GraphiQL",
            panel=True,
            extra=_copy_curl_button(
                datasette, database, pretty, variables, operation_name
            ),
        ),
    }
    if len(url) > MAX_PANEL_URL_LENGTH:
        output["note"] = (
            "This query makes a long URL, so you will not be told about the "
            "user's edits to it in the panel - ask them to paste their version "
            "if you need it"
        )
    return _json(output)


def get_agent_tools(datasette):
    "The tools for the register_agent_tools() plugin hook"
    database_property = {
        "type": "string",
        "description": "Name of the database",
    }
    query_properties = {
        "database": database_property,
        "query": {
            "type": "string",
            "description": "The GraphQL query",
        },
        "variables": {
            "type": "object",
            "description": "Values for the variables the query declares, if any",
        },
        "operation_name": {
            "type": "string",
            "description": "Which operation to run, if the query contains several",
        },
    }
    return [
        AgentTool(
            name="graphql_schema",
            description=GRAPHQL_SCHEMA_DESCRIPTION,
            input_schema={
                "type": "object",
                "properties": {
                    "database": database_property,
                    "table": {
                        "type": "string",
                        "description": "A table or view (SQL or GraphQL name) to describe in detail. Omit for an overview of the whole database.",
                    },
                },
                "required": ["database"],
            },
            fn=graphql_schema,
        ),
        AgentTool(
            name="graphql_query",
            description=GRAPHQL_QUERY_DESCRIPTION,
            input_schema={
                "type": "object",
                "properties": query_properties,
                "required": ["database", "query"],
            },
            fn=graphql_query,
        ),
        AgentTool(
            name="graphql_show_in_panel",
            description=GRAPHQL_SHOW_IN_PANEL_DESCRIPTION,
            input_schema={
                "type": "object",
                "properties": query_properties,
                "required": ["database", "query"],
            },
            fn=graphql_show_in_panel,
        ),
    ]
