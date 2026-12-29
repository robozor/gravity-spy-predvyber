"""Import L1_O1.csv (Gravity Spy, Glanzer et al. 2023, Zenodo 5649212) do DWH projektu.

Stejný tvar jako raw_gravity_spy_classifications (H1_O1), jen druhá observatoř.
Jen stdlib + psycopg2 (v image), CSV jde do PostgreSQL přes COPY beze změny.
"""
import csv
import io
import os
import urllib.request

import psycopg2
from psycopg2 import sql

SCHEMA = os.environ["DATABASE_SCHEMA"]
TABLE = "raw_gravity_spy_classifications_l1_o1"
URL = "https://zenodo.org/api/records/5649212/files/L1_O1.csv/content"
TEXT_COLUMNS = {"ifo", "channel", "gravityspy_id", "ml_label", "url1", "url2", "url3", "url4"}

print(f"Stahuji {URL} ...")
req = urllib.request.Request(URL, headers={"User-Agent": "datarity-transformation/1"})
with urllib.request.urlopen(req, timeout=600) as r:
    data = r.read()
print(f"Stazeno {len(data)} B")
text = data.decode("utf-8")
header = next(csv.reader(io.StringIO(text)))

conn = psycopg2.connect(
    host=os.environ["CONNECTION_STRING_HOST"],
    port=os.environ["CONNECTION_STRING_PORT"],
    dbname=os.environ["CONNECTION_STRING_DATABASE"],
    user=os.environ["CONNECTION_STRING_USER"],
    password=os.environ["CONNECTION_STRING_PASSWORD"],
)
cur = conn.cursor()
ident = sql.SQL("{}.{}").format(sql.Identifier(SCHEMA), sql.Identifier(TABLE))
cols = [sql.SQL("{} {}").format(sql.Identifier(c),
                                sql.SQL("text" if c in TEXT_COLUMNS else "double precision"))
        for c in header]
cur.execute(sql.SQL("DROP TABLE IF EXISTS {}").format(ident))
cur.execute(sql.SQL("CREATE TABLE {} ({})").format(ident, sql.SQL(", ").join(cols)))
copy_sql = sql.SQL("COPY {} ({}) FROM STDIN WITH (FORMAT csv, HEADER true)").format(
    ident, sql.SQL(", ").join(sql.Identifier(c) for c in header))
cur.copy_expert(copy_sql.as_string(conn), io.StringIO(text))
cur.execute(sql.SQL("COMMENT ON TABLE {} IS %s").format(ident),
            ("Gravity Spy klasifikace L1 O1 (Zenodo 5649212, CC BY 4.0), import 1:1.",))
conn.commit()
cur.execute(sql.SQL("SELECT count(*) FROM {}").format(ident))
print(f"Zapsano {cur.fetchone()[0]} radku do {SCHEMA}.{TABLE}")
cur.close()
conn.close()