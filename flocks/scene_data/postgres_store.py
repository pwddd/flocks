"""Scene records retain their original JSON text. Query predicates use JSONB."""

import json

import psycopg

from flocks.storage.postgres import connection_string
from .protocol import MAX_GROUPS, READ_METHODS, Conflict, InvalidArgument, Unavailable, ascii_lower, encode
from .sqlite_store import SQLiteStore, _filtered


def _numeric_json(value):
    # Python serializes some integral floats as rounded exponents. JSONB reads
    # those as exact decimals, which would alias distinct large integer keys.
    if isinstance(value, float) and value.is_integer():
        return f"{int(value)}.0"
    if isinstance(value, list):
        return "[" + ",".join(map(_numeric_json, value)) + "]"
    if isinstance(value, dict):
        return "{" + ",".join(encode(k) + ":" + _numeric_json(v) for k, v in value.items()) + "}"
    return encode(value)


def _record_params(sql, params):
    if sql.startswith("INSERT INTO scene_records"):
        index = 3
    elif sql.startswith("UPDATE scene_records SET data"):
        index = 0
    else:
        return params
    params = list(params)
    params[index] = _numeric_json(json.loads(params[index]))
    return params


SCHEMA = """
    CREATE TABLE IF NOT EXISTS scene_records (
        scene TEXT COLLATE "C", collection TEXT COLLATE "C", id TEXT COLLATE "C",
        data TEXT COLLATE "C" NOT NULL, created_at BIGINT NOT NULL, updated_at BIGINT NOT NULL,
        PRIMARY KEY (scene, collection, id)
    );
    CREATE INDEX IF NOT EXISTS scene_records_created
        ON scene_records (scene, collection, created_at, id)
"""


class Query:
    def __init__(self):
        self.params = []

    def bind(self, value):
        self.params.append(value)
        return "?"

    def field(self, path):
        return f"(data::jsonb #> {self.bind(path)}::text[])"

    def where(self, node):
        for key in ("and", "or"):
            if key in node:
                return "(" + f" {key} ".join(self.where(child) for child in node[key]) + ")"
        path, op, value = node["path"], node["op"], node["value"]
        field = self.field(path)
        if op == "exists":
            return f"{field} IS " + ("NOT NULL" if value else "NULL")
        if op in ("eq", "ne", "in", "nin"):
            values = value if op in ("in", "nin") else [value]
            return (
                f"COALESCE({field}, 'null'::jsonb) "
                + ("NOT " if op in ("ne", "nin") else "")
                + f"IN (SELECT jsonb_array_elements({self.bind(_numeric_json(values))}::jsonb))"
            )
        if op in ("gt", "gte", "lt", "lte"):
            sign = {"gt": ">", "gte": ">=", "lt": "<", "lte": "<="}[op]
            kind = "string" if isinstance(value, str) else "number"
            return (
                f"(jsonb_typeof({field}) = '{kind}' AND "
                f"{self.field(path)} {sign} {self.bind(_numeric_json(value))}::jsonb)"
            )
        if op == "has":
            return f"{field} @> {self.bind(_numeric_json([value]))}::jsonb"
        text = f"({self.field(path)} #>> '{{}}')"
        if op == "icontains":
            text = f'lower({text} COLLATE "C")'
            value = ascii_lower(value)
        if op in ("contains", "icontains", "starts_with"):
            match = "= 1" if op == "starts_with" else "> 0"
            return f"(jsonb_typeof({field}) = 'string' AND strpos({text}, {self.bind(value)}) {match})"
        raise InvalidArgument(f"unknown operator {op!r}")

    def sort_key(self, path, desc):
        direction = "DESC" if desc else "ASC"
        if len(path) == 1 and path[0] in ("id", "_created_at", "_updated_at"):
            return f"{path[0].lstrip('_')} {direction}"
        return (
            f"CASE jsonb_typeof({self.field(path)}) WHEN 'number' THEN 0 WHEN 'string' THEN 1 "
            "WHEN 'boolean' THEN 2 WHEN 'object' THEN 3 WHEN 'array' THEN 3 ELSE 4 END, "
            f"CASE WHEN jsonb_typeof({self.field(path)}) IN ('number','string','boolean') "
            f"THEN {self.field(path)} END {direction}"
        )


class Statements:
    def __init__(self, connection):
        self.connection = connection

    def execute(self, sql, params):
        return self.connection.execute(sql.replace("?", "%s"), _record_params(sql, params))

    def executemany(self, sql, rows):
        with self.connection.cursor() as cursor:
            cursor.executemany(sql.replace("?", "%s"), [_record_params(sql, row) for row in rows])


class PostgresStore(SQLiteStore):
    query_class = Query

    def __init__(self):
        self.ready = False

    def close(self):
        pass

    def call(self, method, request):
        operation = getattr(self, f"_op_{method}", None)
        if operation is None:
            raise InvalidArgument(f"unknown method {method!r}")
        try:
            with psycopg.connect(connection_string(), connect_timeout=10) as conn:
                if not self.ready:
                    conn.execute("SELECT pg_advisory_xact_lock(7382901)")
                    conn.execute(SCHEMA)
                    conn.commit()
                    self.ready = True
                if method not in READ_METHODS:
                    conn.execute("SELECT pg_advisory_xact_lock(7382902, hashtext(%s))", (request["scene"],))
                return operation(Statements(conn), request)
        except psycopg.errors.UniqueViolation:
            raise Conflict("A record with that id already exists") from None
        except psycopg.OperationalError:
            raise Unavailable("PostgreSQL scene store is unavailable") from None

    def _op_count(self, con, request):
        if request["group_by"] is None:
            return super()._op_count(con, request)
        query = Query()
        field = f"(data::json #> {query.bind(request['group_by'])}::text[])"
        source = _filtered(query, request, f"COALESCE({field}::text, 'null') AS raw")
        rows = con.execute(
            f"""
            SELECT min(raw), count(*) AS n FROM (SELECT raw, raw::jsonb AS v FROM ({source}) items) t GROUP BY v ORDER BY n DESC,
                CASE jsonb_typeof(v) WHEN 'number' THEN 0 WHEN 'string' THEN 1 WHEN 'boolean' THEN 2
                WHEN 'array' THEN 3 WHEN 'object' THEN 3 ELSE 4 END, v LIMIT ?
        """,
            [*query.params, MAX_GROUPS + 1],
        ).fetchall()
        return {
            "groups": [{"value": json.loads(v), "count": n} for v, n in rows[:MAX_GROUPS]],
            "truncated": len(rows) > MAX_GROUPS,
        }
