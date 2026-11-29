import os
from sqlalchemy import create_engine, inspect, text
from dotenv import load_dotenv

load_dotenv()
engine = create_engine(os.getenv("DATABASE_URL"))


def get_db_schema() -> str:
    inspector = inspect(engine)
    schema_info = []
    for table_name in inspector.get_table_names():
        columns = inspector.get_columns(table_name)
        col_defs = [f"{col['name']} ({col['type']})" for col in columns]
        schema_info.append(f"Table: {table_name}\nColumns: {', '.join(col_defs)}")
    return "\n\n".join(schema_info)


def execute_safe_query(sql_query: str):
    cleaned = sql_query.strip().upper()
    if not cleaned.startswith("SELECT"):
        raise ValueError("Security Alert: Only SELECT queries are allowed.")

    forbidden = ["DROP", "DELETE", "UPDATE", "INSERT", "ALTER", "TRUNCATE"]
    if any(word in cleaned.split() for word in forbidden):
        raise ValueError("Security Alert: Modifying data is prohibited.")

    with engine.connect() as conn:
        result = conn.execute(text(sql_query))
        columns = list(result.keys())
        rows = [dict(zip(columns, row)) for row in result.fetchall()]
        return rows