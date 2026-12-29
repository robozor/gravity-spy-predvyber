import os
import sys
import subprocess
from datetime import datetime, timezone

subprocess.check_call(
    [sys.executable, "-m", "pip", "install", "--quiet",
     "requests", "pandas", "psycopg2-binary", "panoptes-client"]
)

import pandas as pd
import psycopg2
import requests
from psycopg2 import sql
from psycopg2.extras import execute_values

SCHEMA = os.environ["DATABASE_SCHEMA"]
TABLE = "mart_similarity_search_results"

GRAVITYSPY_ID = os.environ["GRAVITYSPY_ID"].strip()
HOWMANY = int(os.environ.get("HOWMANY", "20"))
IFO_CODE = os.environ.get("IFO", "H1").strip()
ERA_CODE = os.environ.get("ERA", "ALL").strip()
CREATE_COLLECTION = os.environ.get("CREATE_COLLECTION", "NE").strip().upper() == "ANO"
ZOONIVERSE_USERNAME = os.environ.get("ZOONIVERSE_USERNAME", "").strip()
ZOONIVERSE_PASSWORD = os.environ.get("ZOONIVERSE_PASSWORD", "")

print(f"DEBUG: 'ZOONIVERSE_USERNAME' in os.environ = {'ZOONIVERSE_USERNAME' in os.environ}")
print(f"DEBUG: ZOONIVERSE_USERNAME value = {ZOONIVERSE_USERNAME!r}")
print(f"DEBUG: 'ZOONIVERSE_PASSWORD' in os.environ = {'ZOONIVERSE_PASSWORD' in os.environ}")
print(f"DEBUG: ZOONIVERSE_PASSWORD is empty = {not ZOONIVERSE_PASSWORD}")

IFO_MAP = {
    "H1": "'H1'",
    "L1": "'L1'",
    "H1+L1": "'H1', 'L1'",
    "H1+L1+V1": "'H1', 'L1', 'V1'",
    "L1+V1": "'L1', 'V1'",
    "V1": "'V1'",
}
ERA_MAP = {
    "ALL": "event_time BETWEEN 1126400000 AND 1584057618",
    "O1": "event_time BETWEEN 1126400000 AND 1137250000",
    "ER10": "event_time BETWEEN 1161907217 AND 1164499217",
    "O2a": "event_time BETWEEN 1164499217 AND 1219276818",
    "ER13": "event_time BETWEEN 1228838418 AND 1229176818",
    "ER14": "event_time BETWEEN 1235750418 AND 1238112018",
    "O3a": "event_time BETWEEN 1238166018 AND 1254009618",
    "O3b": "event_time BETWEEN 1256655642 AND 1272326418",
    "O3": "event_time BETWEEN 1238166018 AND 1272326418",
    "ER15": "event_time BETWEEN 1362960018 AND 1368921618",
    "O4": "event_time BETWEEN 1368921618 AND 1938112018",
}

if IFO_CODE not in IFO_MAP:
    raise ValueError(f"Neznamy kod IFO: {IFO_CODE!r}. Povolene: {sorted(IFO_MAP)}")
if ERA_CODE not in ERA_MAP:
    raise ValueError(f"Neznamy kod ERA: {ERA_CODE!r}. Povolene: {sorted(ERA_MAP)}")
if not (1 <= HOWMANY <= 200):
    raise ValueError(f"HOWMANY musi byt v rozsahu 1-200 (Gravity Spy Tools limit), je {HOWMANY}")

print(f"Similarity Search: gravityspy_id={GRAVITYSPY_ID}, howmany={HOWMANY}, ifo={IFO_CODE}, era={ERA_CODE}")

resp = requests.get(
    "https://gravityspytools.ciera.northwestern.edu/search/similarity_search_restful_API/",
    params={
        "database": "similarity_index_o3",
        "howmany": HOWMANY,
        "zooid": "",
        "imageid": GRAVITYSPY_ID,
        "ifo": IFO_MAP[IFO_CODE],
        "era": ERA_MAP[ERA_CODE],
    },
    timeout=60,
)
if not resp.ok:
    raise RuntimeError(
        f"Gravity Spy Tools API vratilo HTTP {resp.status_code} "
        f"(casto znamena neplatny gravityspy_id, nebo ze dany detektor/era pro nej neplati)."
    )

data = resp.json()
results = pd.DataFrame(data)
if results.empty:
    raise RuntimeError("Similarity search nevratil zadne vysledky - zkontroluj gravityspy_id/ifo/era.")

print(f"Nalezeno {len(results)} zaznamu (vcetne hledane poruchy samotne).")

searched_zoo_id = int(float(results["searchedzooID"].iloc[0]))
collection_url = ""

if CREATE_COLLECTION:
    if not ZOONIVERSE_USERNAME or not ZOONIVERSE_PASSWORD:
        raise ValueError(
            "CREATE_COLLECTION=ANO vyzaduje vyplnene ZOONIVERSE_USERNAME a ZOONIVERSE_PASSWORD."
        )

    import random
    import string

    from panoptes_client import Collection, Panoptes

    Panoptes.connect(username=ZOONIVERSE_USERNAME, password=ZOONIVERSE_PASSWORD)

    valid = results.loc[results["links_subjects"] != 1e20].copy()
    subject_ids = valid["links_subjects"].apply(lambda x: int(float(x))).tolist()

    random_hash = "".join(
        random.SystemRandom().choice(string.ascii_uppercase + string.digits + string.ascii_lowercase)
        for _ in range(5)
    )

    collection = Collection()
    collection.links.project = "1104"
    collection.display_name = f"Collection Similar to {searched_zoo_id} ID {random_hash}"
    collection.private = False
    collection.save()
    collection.add(subject_ids)
    collection.set_default_subject(searched_zoo_id)

    collection_url = (
        "https://www.zooniverse.org/projects/zooniverse/gravity-spy/collections/"
        + collection.slug
    )
    print(f"Zoo Collection vytvorena: {collection_url}")
else:
    print("CREATE_COLLECTION=NE - kolekce se nezaklada, jen se ulozi vysledky hledani.")

conn = psycopg2.connect(
    host=os.environ["CONNECTION_STRING_HOST"],
    port=os.environ["CONNECTION_STRING_PORT"],
    dbname=os.environ["CONNECTION_STRING_DATABASE"],
    user=os.environ["CONNECTION_STRING_USER"],
    password=os.environ["CONNECTION_STRING_PASSWORD"],
)
cur = conn.cursor()

cur.execute(
    sql.SQL(
        """
        CREATE TABLE IF NOT EXISTS {}.{} (
            run_at timestamptz,
            searched_gravityspy_id text,
            searched_zoo_id bigint,
            gravityspy_id text,
            zoo_id bigint,
            ifo text,
            snr double precision,
            peak_frequency double precision,
            ml_label text,
            url1 text,
            url2 text,
            url3 text,
            url4 text,
            collection_url text
        )
        """
    ).format(sql.Identifier(SCHEMA), sql.Identifier(TABLE))
)

run_at = datetime.now(timezone.utc)


def _float_or_none(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _int_or_none(v):
    f = _float_or_none(v)
    return int(f) if f is not None else None


rows = [
    (
        run_at,
        GRAVITYSPY_ID,
        searched_zoo_id,
        r.get("gravityspy_id"),
        _int_or_none(r.get("links_subjects")),
        r.get("ifo"),
        _float_or_none(r.get("snr")),
        _float_or_none(r.get("peak_frequency")),
        r.get("ml_label"),
        r.get("url1"),
        r.get("url2"),
        r.get("url3"),
        r.get("url4"),
        collection_url or None,
    )
    for _, r in results.iterrows()
]

insert_sql = sql.SQL(
    "INSERT INTO {}.{} "
    "(run_at, searched_gravityspy_id, searched_zoo_id, gravityspy_id, zoo_id, ifo, "
    "snr, peak_frequency, ml_label, url1, url2, url3, url4, collection_url) VALUES %s"
).format(sql.Identifier(SCHEMA), sql.Identifier(TABLE))

execute_values(cur, insert_sql.as_string(conn), rows)
conn.commit()
print(f"Zapsano {len(rows)} radku do {SCHEMA}.{TABLE}")

cur.close()
conn.close()
