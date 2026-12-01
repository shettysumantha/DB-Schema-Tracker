import psycopg2
from psycopg2.extras import RealDictCursor
from typing import Any, Dict, List, Optional, Set, Tuple
from contextlib import contextmanager
import logging

from config import PUBLIC_SCHEMA

logger = logging.getLogger(__name__)


def _build_connection_params(connection_data: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "host": connection_data["host"],
        "port": connection_data["port"],
        "dbname": connection_data["database"],
        "user": connection_data.get("username", connection_data.get("user")),
        "password": connection_data["password"],
    }


@contextmanager
def get_connection_from(connection_record: Dict[str, Any]):
    conn = None
    try:
        params = _build_connection_params(connection_record)
        conn = psycopg2.connect(**params)
        yield conn
    except Exception:
        logger.exception("PostgreSQL connection failed")
        raise
    finally:
        if conn:
            conn.close()


def test_connection(connection_data: Dict[str, Any]) -> None:
    with psycopg2.connect(**_build_connection_params(connection_data)) as conn:
        with conn.cursor():
            pass


def list_tables(connection_record: Dict[str, Any], schema: Optional[str] = None, limit: int = 100) -> List[str]:
    schema = schema or connection_record.get("schema") or PUBLIC_SCHEMA
    query = """
    SELECT table_name
    FROM information_schema.tables
    WHERE table_schema = %s
      AND table_type = 'BASE TABLE'
    ORDER BY table_name
    LIMIT %s
    """
    with get_connection_from(connection_record) as conn:
        with conn.cursor() as cur:
            cur.execute(query, (schema, limit))
            return [r[0] for r in cur.fetchall()]


def search_tables(connection_record: Dict[str, Any], q: str, exact: bool = False, limit: int = 50) -> List[str]:
    schema = connection_record.get("schema") or PUBLIC_SCHEMA
    if exact:
        query = """
        SELECT table_name
        FROM information_schema.tables
        WHERE table_schema = %s
          AND table_type = 'BASE TABLE'
          AND table_name = %s
        ORDER BY table_name
        LIMIT 1
        """
        params = (schema, q)
    else:
        query = """
        SELECT table_name
        FROM information_schema.tables
        WHERE table_schema = %s
          AND table_type = 'BASE TABLE'
          AND table_name ILIKE %s
        ORDER BY table_name
        LIMIT %s
        """
        params = (schema, f"%{q}%", limit)
    with get_connection_from(connection_record) as conn:
        with conn.cursor() as cur:
            cur.execute(query, params)
            return [r[0] for r in cur.fetchall()]


def get_tables_columns(
    connection_record: Dict[str, Any],
    table_names: List[str],
) -> Dict[str, List[Dict[str, Any]]]:
    table_names = list(dict.fromkeys(table_names))
    if not table_names:
        return {}

    schema = connection_record.get("schema") or PUBLIC_SCHEMA
    cols_query = """
    SELECT
      c.relname as table_name,
      a.attnum as ordinal_position,
      a.attname as column_name,
      format_type(a.atttypid, a.atttypmod) as data_type,
      (SELECT pg_get_expr(def.adbin, def.adrelid) FROM pg_attrdef def WHERE def.adrelid = a.attrelid AND def.adnum = a.attnum) as column_default,
      NOT a.attnotnull as is_nullable,
      col_description(a.attrelid, a.attnum) as column_comment
    FROM pg_attribute a
    JOIN pg_class c ON a.attrelid = c.oid
    JOIN pg_namespace n ON c.relnamespace = n.oid
    WHERE c.relname = ANY(%s)
      AND c.relkind IN ('r', 'p')
      AND n.nspname = %s
      AND a.attnum > 0
      AND NOT a.attisdropped
    ORDER BY c.relname, a.attnum
    """

    pk_query = """
    SELECT kcu.table_name, kcu.column_name
    FROM information_schema.table_constraints tc
    JOIN information_schema.key_column_usage kcu
      ON tc.constraint_catalog = kcu.constraint_catalog
      AND tc.constraint_schema = kcu.constraint_schema
      AND tc.constraint_name = kcu.constraint_name
      AND tc.table_schema = kcu.table_schema
      AND tc.table_name = kcu.table_name
    WHERE tc.constraint_type = 'PRIMARY KEY'
      AND tc.table_name = ANY(%s)
      AND tc.table_schema = %s
    """

    fk_query = """
    SELECT
      source_class.relname AS table_name,
      source_attribute.attname AS column_name,
      referenced_class.relname AS foreign_table_name,
      referenced_attribute.attname AS foreign_column_name,
      fk.conname AS constraint_name
    FROM pg_constraint fk
    JOIN pg_class source_class ON source_class.oid = fk.conrelid
    JOIN pg_namespace source_namespace ON source_namespace.oid = source_class.relnamespace
    JOIN pg_class referenced_class ON referenced_class.oid = fk.confrelid
    JOIN LATERAL unnest(fk.conkey) WITH ORDINALITY AS source_key(attnum, ordinal_position) ON TRUE
    JOIN LATERAL unnest(fk.confkey) WITH ORDINALITY AS referenced_key(attnum, ordinal_position)
      ON referenced_key.ordinal_position = source_key.ordinal_position
    JOIN pg_attribute source_attribute
      ON source_attribute.attrelid = fk.conrelid AND source_attribute.attnum = source_key.attnum
    JOIN pg_attribute referenced_attribute
      ON referenced_attribute.attrelid = fk.confrelid AND referenced_attribute.attnum = referenced_key.attnum
    WHERE fk.contype = 'f'
      AND source_class.relname = ANY(%s)
      AND source_namespace.nspname = %s
    """

    result: Dict[str, List[Dict[str, Any]]] = {name: [] for name in table_names}
    pk_columns: Dict[str, Set[str]] = {}
    fk_map: Dict[Tuple[str, str], Dict[str, Any]] = {}

    with get_connection_from(connection_record) as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(cols_query, (table_names, schema))
            columns = cur.fetchall()

            cur.execute(pk_query, (table_names, schema))
            for row in cur.fetchall():
                table_name = row.get("table_name") if isinstance(row, dict) else row[0]
                column_name = row.get("column_name") if isinstance(row, dict) else row[1]
                if table_name and column_name:
                    pk_columns.setdefault(table_name, set()).add(column_name)

            cur.execute(fk_query, (table_names, schema))
            for row in cur.fetchall():
                if isinstance(row, dict):
                    source_table = row.get("table_name")
                    column_name = row.get("column_name")
                    foreign_table = row.get("foreign_table_name")
                    foreign_column = row.get("foreign_column_name")
                    constraint = row.get("constraint_name")
                else:
                    source_table, column_name, foreign_table, foreign_column, constraint = row
                if source_table and column_name:
                    fk_map[(source_table, column_name)] = {
                        "referenced_table": foreign_table,
                        "referenced_column": foreign_column,
                        "constraint_name": constraint,
                    }

    for column in columns:
        table_name = column["table_name"]
        column_name = column["column_name"]
        result[table_name].append(
            {
                "column_name": column_name,
                "ordinal_position": column["ordinal_position"],
                "data_type": column["data_type"],
                "is_nullable": bool(column["is_nullable"]),
                "column_default": column.get("column_default"),
                "column_comment": column.get("column_comment"),
                "is_primary": column_name in pk_columns.get(table_name, set()),
                "foreign_key": fk_map.get((table_name, column_name)),
            }
        )

    return result


def get_table_columns(connection_record: Dict[str, Any], table_name: str) -> List[Dict[str, Any]]:
    return get_tables_columns(connection_record, [table_name]).get(table_name, [])


