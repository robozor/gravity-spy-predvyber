import io
import os
import subprocess
import sys

subprocess.check_call(
    [sys.executable, "-m", "pip", "install", "--quiet",
     "requests", "pandas", "psycopg2-binary"]
)

import pandas as pd
import psycopg2
import requests
from psycopg2 import sql

SCHEMA = os.environ["DATABASE_SCHEMA"]
TABLE = "raw_gravity_spy_classifications"
URL = "https://zenodo.org/api/records/5649212/files/H1_O1.csv/content"

TEXT_COLUMNS = {
    "ifo", "channel", "gravityspy_id", "ml_label",
    "url1", "url2", "url3", "url4",
}

print(f"Stahuji {URL} ...")
resp = requests.get(URL, timeout=300)
resp.raise_for_status()
df = pd.read_csv(io.BytesIO(resp.content))
print(f"Stazeno {len(df)} radku, {len(df.columns)} sloupcu.")

conn = psycopg2.connect(
    host=os.environ["CONNECTION_STRING_HOST"],
    port=os.environ["CONNECTION_STRING_PORT"],
    dbname=os.environ["CONNECTION_STRING_DATABASE"],
    user=os.environ["CONNECTION_STRING_USER"],
    password=os.environ["CONNECTION_STRING_PASSWORD"],
)
cur = conn.cursor()

col_defs = [
    sql.SQL("{} {}").format(
        sql.Identifier(col),
        sql.SQL("text" if col in TEXT_COLUMNS else "double precision"),
    )
    for col in df.columns
]

cur.execute(
    sql.SQL("DROP TABLE IF EXISTS {}.{}").format(
        sql.Identifier(SCHEMA), sql.Identifier(TABLE)
    )
)
cur.execute(
    sql.SQL("CREATE TABLE {}.{} ({})").format(
        sql.Identifier(SCHEMA), sql.Identifier(TABLE), sql.SQL(", ").join(col_defs)
    )
)

buf = io.StringIO()
df.to_csv(buf, index=False, header=False)
buf.seek(0)

cols_sql = sql.SQL(", ").join(sql.Identifier(c) for c in df.columns)
copy_sql = sql.SQL("COPY {}.{} ({}) FROM STDIN WITH (FORMAT csv)").format(
    sql.Identifier(SCHEMA), sql.Identifier(TABLE), cols_sql
)
cur.copy_expert(copy_sql.as_string(conn), buf)

conn.commit()

cur.execute(
    sql.SQL("SELECT COUNT(*) FROM {}.{}").format(
        sql.Identifier(SCHEMA), sql.Identifier(TABLE)
    )
)
count = cur.fetchone()[0]
print(f"Zapsano {count} radku do {SCHEMA}.{TABLE}")

cur.close()
conn.close()
