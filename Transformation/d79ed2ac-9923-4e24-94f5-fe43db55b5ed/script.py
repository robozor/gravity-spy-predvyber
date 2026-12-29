# Znalostní vrstva — sémantická rešerše `mechanismus-sumu` (v1).
# Spravuje datarity_knowledge_research (MCP): skript se před každým během
# aktualizuje na místě. Ručně needitovat — změny se přepíšou.
REQUEST = {"file_id": "7dda3503-265a-41d3-bdf3-166d5aff9be1", "path": "knowledge/_research/request-mechanismus-sumu-20261215T195958-a872cb.json", "project_id": 10, "environment_id": 2}
"""Sémantická rešerše (kb-6) — běží v kontejneru transformace `kb-research-<název>`.

Požadavek (Files) nese otázky, model a položky k prohledání: úseky zdrojů a tvrzení
domovského projektu i projektů z `uses` s textem (připravil MCP pod právy uživatele).
Skript:
1. jednou nainstaluje `onnxruntime` + `tokenizers` do sdíleného volume a stáhne model
   (připnutá revize, kontrola sha256) do `/opt/python-libs/aas-models/…`; další běh offline,
2. rozdělí texty na kousky, spočítá vektory **jen kousků, které v indexu chybí**
   (klíč = sha256 textu kousku + model) a uloží je do tabulky `kb_index` ve schématu projektu
   (pgvector `halfvec`),
3. vektory otázek → nejbližší kousky v pgvector (jen v rozsahu požadavku) → položky podle
   nejlepšího kousku → výsledek do Files a do tabulky `kb_research_result`.

Index nese jen otisky a vektory, žádný text. Model a revize se zapisují k vektorům —
změna modelu = jiný klíč, starý index se nepoužije.
"""
import contextlib
import hashlib
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.request

# ── _common.py (vloženo MCP) ──
"""Společné funkce adaptérů příjmu (běží v kontejneru transformace, jen stdlib).

MCP tenhle soubor vloží do skriptu transformace na místo importu z tohoto modulu
v adaptéru (řádky s poznámkou pro vložení). Čisté funkce (bez I/O) jsou nahoře, volání API Datarity dole.
"""
import hashlib
import json
import os
import re
import sys
import unicodedata
import urllib.parse
import urllib.request
import uuid

USER_AGENT = "datarity-knowledge-ingest/1"
HTTP_TIMEOUT = 120
#: Lokátor úseku — stejné pravidlo jako `_LOC_RE` v `api/knowledge_records.py`.
LOC_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@()+-]{0,119}$")


# ═══════════════════════════════ čisté funkce ═══════════════════════════════

def sha256_hex(data):
    return hashlib.sha256(data).hexdigest()


def text_hash(text):
    """Otisk textu úseku — `sha256:` z UTF-8 přesně uloženého textu."""
    return "sha256:" + sha256_hex(text.encode("utf-8"))


def slugify(name, limit=60):
    """ASCII slug bez diakritiky: malá písmena, číslice, pomlčky."""
    s = unicodedata.normalize("NFKD", str(name or "")).encode("ascii", "ignore").decode()
    s = re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")
    return (s[:limit].strip("-") or "x")


def clean_text(text):
    """Sjednotí konce řádků a mezery, zahodí prázdné řádky na krajích."""
    lines = [re.sub(r"[ \t ]+", " ", ln).strip()
             for ln in str(text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")]
    out = "\n".join(lines)
    return re.sub(r"\n{3,}", "\n\n", out).strip()


def make_section(loc, title, text):
    text = clean_text(text)
    return {"loc": loc, "title": (title or "")[:200], "text": text, "text_hash": text_hash(text)}


def unique_locs(sections):
    """Duplicitní lokátory dostanou příponu `-2`, `-3`…; neplatné se nahradí `s<N>`."""
    seen = set()
    for i, s in enumerate(sections, 1):
        loc = s["loc"] if LOC_RE.match(s["loc"] or "") else f"s{i}"
        base, n = loc, 2
        while loc in seen:
            loc = f"{base}-{n}"
            n += 1
        seen.add(loc)
        s["loc"] = loc
    return sections


def filename_from_disposition(header):
    """Název souboru z `Content-Disposition` (`filename*=UTF-8''…` má přednost)."""
    h = header or ""
    m = re.search(r"filename\*\s*=\s*([^']*)''([^;]+)", h, re.IGNORECASE)
    if m:
        return urllib.parse.unquote(m.group(2).strip().strip('"'), encoding=m.group(1) or "utf-8")
    m = re.search(r'filename\s*=\s*"([^"]+)"', h, re.IGNORECASE) or re.search(r"filename\s*=\s*([^;]+)", h, re.IGNORECASE)
    return m.group(1).strip() if m else ""


def multipart(field, filename, data, content_type):
    boundary = "kbingest" + uuid.uuid4().hex
    safe = slugify(filename.rsplit(".", 1)[0]) + ("." + slugify(filename.rsplit(".", 1)[1], 10)
                                                  if "." in filename else "")
    head = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"{field}\"; "
            f"filename=\"{safe}\"\r\nContent-Type: {content_type}\r\n\r\n").encode()
    body = head + data + f"\r\n--{boundary}--\r\n".encode()
    return body, f"multipart/form-data; boundary={boundary}"


# ═══════════════════════════════ API Datarity (Files) ═══════════════════════════════

class Api:
    """Volání `/dwa` pod tokenem běhu (`API_ADDRESS`, `API_TOKEN` z prostředí kontejneru)."""

    def __init__(self, project_id, environment_id):
        self.base = os.environ["API_ADDRESS"].rstrip("/")
        self.token = os.environ["API_TOKEN"]
        self.project_id = int(project_id)
        self.environment_id = int(environment_id)

    def _req(self, method, path, params=None, data=None, ctype=None):
        url = self.base + path + ("?" + urllib.parse.urlencode(params) if params else "")
        r = urllib.request.Request(url, data=data, method=method)
        r.add_header("X-Auth-Token", self.token)
        r.add_header("Environment", str(self.environment_id))
        r.add_header("User-Agent", USER_AGENT)
        if ctype:
            r.add_header("Content-Type", ctype)
        with urllib.request.urlopen(r, timeout=HTTP_TIMEOUT) as resp:
            return resp.read(), resp.headers.get("Content-Disposition", "")

    def download(self, file_id):
        """(název, bajty) souboru z Files."""
        data, disp = self._req("GET", f"/File/{urllib.parse.quote(str(file_id))}")
        return filename_from_disposition(disp), data

    def upload(self, path, data, content_type="application/octet-stream"):
        """Nahraje soubor na `path` (relativní k Files projektu, včetně názvu) → odpověď API."""
        body, ctype = multipart("file", path.rsplit("/", 1)[-1], data, content_type)
        raw, _ = self._req("POST", "/File/api", {"projectId": self.project_id, "path": path},
                           body, ctype)
        res = json.loads(raw.decode("utf-8") or "{}")
        if isinstance(res, str):
            res = json.loads(res)
        if not isinstance(res, dict) or not res.get("id"):
            raise RuntimeError(f"upload {path}: API nevrátilo id souboru")
        return res

    def list_files(self, first_component):
        """{relativní cesta: file_id} souborů oblasti projektu pod první komponentou cesty."""
        raw, _ = self._req("GET", "/File/api/list", {"environmentId": self.environment_id,
                                                     "projectId": self.project_id,
                                                     "prefix": first_component})
        res = json.loads(raw.decode("utf-8") or "[]")
        root = f"root_{self.project_id}"
        out = {}
        for it in res if isinstance(res, list) else []:
            head, _, rel = str(it.get("path") or "").strip("/").partition("/")
            if head == root and rel:
                out[rel] = str(it.get("id"))
        return out

    def existing_same(self, path, data):
        """file_id souboru na `path`, když tam už je se stejným obsahem; jinak None."""
        try:
            fid = self.list_files(path.split("/", 1)[0]).get(path)
            if not fid:
                return None
            _, back = self.download(fid)
            return fid if sha256_hex(back) == sha256_hex(data) else None
        except Exception as e:     # noqa: BLE001 — kontrola je jen úspora, ne podmínka
            print(f"kontrola existujícího originálu {path} selhala ({e}) — nahraji znovu")
            return None

    def put_original(self, path, data, content_type="application/octet-stream"):
        """Originál do Files → `(file_id, nahráno)`; stejný obsah na stejné cestě se znovu
        nenahrává."""
        fid = self.existing_same(path, data)
        if fid:
            print(f"originál {path} už je ve Files se stejným otiskem (file_id {fid})")
            return fid, False
        res = self.upload(path, data, content_type)
        print(f"originál nahrán: {path} ({len(data)} B, file_id {res['id']})")
        return str(res["id"]), True


def run(request, process):
    """Načte požadavek z Files, zavolá `process(req, api)` a zapíše výsledek.

    `request` = konstanty vložené MCP (`file_id`, `path`, `project_id`, `environment_id`).
    Chyba → výsledek `{ok: false, error}` (když jde zapsat) a `sys.exit(1)`."""
    api = Api(request["project_id"], request["environment_id"])
    print(f"požadavek {request['path']} (file_id {request['file_id']})")
    _, raw = api.download(request["file_id"])
    req = json.loads(raw.decode("utf-8"))
    out_path = req["out"]["result_path"]
    try:
        result = process(req, api)
        result = {"req_id": req["req_id"], "ok": True, **result}
    except Exception as e:      # noqa: BLE001 — chyba se zapíše do výsledku a běh selže
        print(f"error: {type(e).__name__}: {e}")
        result = {"req_id": req["req_id"], "ok": False, "error": f"{type(e).__name__}: {e}"}
    data = json.dumps(result, ensure_ascii=False, indent=1).encode("utf-8")
    res = api.upload(out_path, data, "application/json")
    print(f"výsledek zapsán: {out_path} ({len(data)} B, file_id {res['id']})")
    if not result["ok"]:
        sys.exit(1)
    if result.get("pid"):
        print(f"hotovo: {result.get('pid')} — úseků {len(result.get('sections') or [])}")
    else:
        print("hotovo")
# ── adaptér ──

ENV_DIR = "/opt/python-libs/aas-envs/knowledge-research@1"
LIB_PINS = ("onnxruntime==1.32.0", "flatbuffers", "packaging", "protobuf>=4.25.8")
NODEPS_PINS = ("tokenizers==0.22.2",)  # 1.0.0 nemá kolo pro Python 3.12 (ADAS 15. 12.)
MODELS_DIR = "/opt/python-libs/aas-models"
CHUNK_CHARS = 1200
MAX_TOKENS = 512
BATCH = 8
_SENT_RE = re.compile(r"(?<=[.!?])\s+|\n+")


# ═══════════════════════════════ čisté funkce ═══════════════════════════════

def chunks(text, limit=CHUNK_CHARS):
    """Text → kousky do `limit` znaků po větách / řádcích (věta delší než limit se dělí)."""
    parts = [p.strip() for p in _SENT_RE.split(text or "") if p and p.strip()]
    out, cur = [], ""
    for p in parts:
        while len(p) > limit:
            if cur:
                out.append(cur)
                cur = ""
            out.append(p[:limit])
            p = p[limit:].strip()
        if not p:
            continue
        if cur and len(cur) + 1 + len(p) > limit:
            out.append(cur)
            cur = p
        else:
            cur = f"{cur} {p}".strip()
    if cur:
        out.append(cur)
    return out


def item_chunks(item):
    """Kousky položky s titulkem na začátku (titulek nese kontext úseku)."""
    title = (item.get("t") or "").strip()
    return [f"{title}\n{c}" if title else c for c in chunks(item.get("x") or "")]


def chunk_key(model_id, text):
    return sha256_hex(f"{model_id}\n{text}".encode())


def vec_literal(v):
    return "[" + ",".join(f"{float(x):.6f}" for x in v) + "]"


def aggregate(rows, owners, k):
    """Řádky `(klíč, skóre)` od nejbližšího → položky podle nejlepšího kousku (max k)."""
    best = {}
    for key, score in rows:
        for idx, ci in owners.get(key, ()):
            if idx not in best or score > best[idx][0]:
                best[idx] = (score, ci)
    order = sorted(best.items(), key=lambda kv: -kv[1][0])[:k]
    return [(idx, sc, ci) for idx, (sc, ci) in order]


# ═══════════════════════════════ prostředí a model ═══════════════════════════════

@contextlib.contextmanager
def _locked(path):
    """Výhradní zámek souboru `<path>.lock` (souběžné běhy v instanci sdílejí volume)."""
    import fcntl
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path + ".lock", "w") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield


def ensure_env():
    """Balíčky jednou do sdíleného volume (dočasný adresář + přejmenování pod zámkem)."""
    if not os.path.isdir(ENV_DIR):
        with _locked(ENV_DIR):
            if not os.path.isdir(ENV_DIR):
                tmp = f"{ENV_DIR}.tmp-{os.getpid()}"
                shutil.rmtree(tmp, ignore_errors=True)   # zbytek po spadlém běhu (PID 1)
                t0 = time.time()
                print(f"instaluji {', '.join(LIB_PINS + NODEPS_PINS)} do {ENV_DIR}")
                pip = [sys.executable, "-m", "pip", "install", "--quiet", "--no-cache-dir",
                       "--disable-pip-version-check", "--target", tmp]
                subprocess.run(pip + list(LIB_PINS), check=True)
                subprocess.run(pip + ["--no-deps"] + list(NODEPS_PINS), check=True)
                os.rename(tmp, ENV_DIR)
                print(f"balíčky nainstalovány za {time.time() - t0:.1f} s")
    if ENV_DIR not in sys.path:
        sys.path.insert(0, ENV_DIR)


def _download(url, dest, sha):
    h = hashlib.sha256()
    req = urllib.request.Request(url, headers={"User-Agent": "datarity-knowledge-research/1"})
    with urllib.request.urlopen(req, timeout=600) as r, open(dest, "wb") as f:
        while True:
            b = r.read(1 << 20)
            if not b:
                break
            h.update(b)
            f.write(b)
    if h.hexdigest() != sha:
        raise RuntimeError(f"{url}: sha256 nesedí ({h.hexdigest()[:16]}… ≠ {sha[:16]}…)")


def ensure_model(m):
    """Model do `aas-models/<id>/` — stažení jen jednou, sha256 každého souboru."""
    d = f"{MODELS_DIR}/{m['dir']}"
    if not os.path.isdir(d):
        with _locked(d):
            if not os.path.isdir(d):
                tmp = f"{d}.tmp-{os.getpid()}"
                shutil.rmtree(tmp, ignore_errors=True)
                os.makedirs(tmp, exist_ok=True)
                t0 = time.time()
                for f in m["files"]:
                    url = f"https://huggingface.co/{m['repo']}/resolve/{m['revision']}/{f['path']}"
                    print(f"stahuji {f['path']} ({m['repo']}@{m['revision'][:8]})")
                    _download(url, os.path.join(tmp, os.path.basename(f["path"])), f["sha256"])
                os.rename(tmp, d)
                print(f"model stažen za {time.time() - t0:.1f} s")
    os.environ["HF_HUB_OFFLINE"] = "1"
    return d


class Embedder:
    def __init__(self, model_dir, m):
        import numpy as np
        import onnxruntime as ort
        from tokenizers import Tokenizer
        self.np = np
        self.tok = Tokenizer.from_file(os.path.join(model_dir, "tokenizer.json"))
        self.tok.enable_truncation(MAX_TOKENS)
        pad = self.tok.token_to_id("<pad>")
        self.tok.enable_padding(pad_id=1 if pad is None else pad, pad_token="<pad>")
        so = ort.SessionOptions()
        so.intra_op_num_threads = max(1, min(4, os.cpu_count() or 1))
        onnx = os.path.join(model_dir, os.path.basename(m["onnx"]))
        self.sess = ort.InferenceSession(onnx, so, providers=["CPUExecutionProvider"])
        self.inputs = {i.name for i in self.sess.get_inputs()}

    def embed(self, texts):
        np = self.np
        out = []
        for i in range(0, len(texts), BATCH):
            enc = self.tok.encode_batch(texts[i:i + BATCH])
            ids = np.array([e.ids for e in enc], dtype=np.int64)
            mask = np.array([e.attention_mask for e in enc], dtype=np.int64)
            feed = {"input_ids": ids, "attention_mask": mask}
            if "token_type_ids" in self.inputs:
                feed["token_type_ids"] = np.zeros_like(ids)
            hidden = self.sess.run(None, {k: v for k, v in feed.items() if k in self.inputs})[0]
            cls = hidden[:, 0, :]                     # BGE-M3 dense = CLS, L2 normalizace
            cls = cls / np.linalg.norm(cls, axis=1, keepdims=True).clip(1e-12)
            out.extend(cls.astype("float32"))
        return out


# ═══════════════════════════════ DWH ═══════════════════════════════

def connect():
    import psycopg2
    e = os.environ
    return psycopg2.connect(host=e["CONNECTION_STRING_HOST"],
                            port=e.get("CONNECTION_STRING_PORT") or 5432,
                            dbname=e["CONNECTION_STRING_DATABASE"],
                            user=e["CONNECTION_STRING_USER"],
                            password=e["CONNECTION_STRING_PASSWORD"])


def ensure_tables(cur, schema, dim):
    from psycopg2 import sql
    s = sql.Identifier(schema)
    cur.execute(sql.SQL(
        "CREATE TABLE IF NOT EXISTS {}.kb_index (chunk_key text NOT NULL, model text NOT NULL,"
        " vec public.halfvec({}) NOT NULL, created_at timestamptz NOT NULL DEFAULT now(),"
        " PRIMARY KEY (chunk_key, model))").format(s, sql.Literal(dim)))
    cur.execute(sql.SQL(
        "COMMENT ON TABLE {}.kb_index IS 'Znalostní vrstva: vektory kousků textu (bez textu)."
        " Spravuje transformace kb-research-*.'").format(s))
    cur.execute(sql.SQL(
        "CREATE TABLE IF NOT EXISTS {}.kb_research_result (research text NOT NULL,"
        " req_id text NOT NULL, created_at timestamptz NOT NULL DEFAULT now(),"
        " question_no int NOT NULL, question text NOT NULL, rank int NOT NULL,"
        " address text NOT NULL, project text, kind text, score real NOT NULL,"
        " PRIMARY KEY (req_id, question_no, rank))").format(s))
    cur.execute(sql.SQL(
        "COMMENT ON TABLE {}.kb_research_result IS 'Znalostní vrstva: výsledky rešerší"
        " (adresy prvků ontologie a skóre). Spravuje transformace kb-research-*.'").format(s))


def existing_keys(cur, schema, model_id, keys):
    from psycopg2 import sql
    cur.execute(sql.SQL("SELECT chunk_key FROM {}.kb_index WHERE model = %s"
                        " AND chunk_key = ANY(%s)").format(sql.Identifier(schema)),
                (model_id, list(keys)))
    return {r[0] for r in cur.fetchall()}


def nearest(cur, schema, model_id, qvec, keys, limit):
    from psycopg2 import sql
    lit = vec_literal(qvec)
    cur.execute(sql.SQL(
        "SELECT chunk_key, 1 - (vec OPERATOR(public.<=>) %s::public.halfvec) AS score"
        " FROM {}.kb_index WHERE model = %s AND chunk_key = ANY(%s)"
        " ORDER BY vec OPERATOR(public.<=>) %s::public.halfvec LIMIT %s"
    ).format(sql.Identifier(schema)), (lit, model_id, list(keys), lit, limit))
    return [(r[0], float(r[1])) for r in cur.fetchall()]


# ═══════════════════════════════ běh ═══════════════════════════════

def process(req, api):
    t0 = time.time()
    m = req["model"]
    items = req["items"]
    k = max(1, min(int(req.get("k") or 8), 50))
    owners, todo = {}, {}
    for idx, it in enumerate(items):
        for ci, text in enumerate(item_chunks(it)):
            key = chunk_key(m["id"], text)
            owners.setdefault(key, []).append((idx, ci))
            todo.setdefault(key, text)
    print(f"položek {len(items)}, kousků {len(todo)}, otázek {len(req['questions'])}")
    ensure_env()
    model_dir = ensure_model(m)
    t_setup = time.time() - t0
    schema = os.environ["DATABASE_SCHEMA"]
    conn = connect()
    try:
        cur = conn.cursor()
        ensure_tables(cur, schema, m["dim"])
        conn.commit()
        have = existing_keys(cur, schema, m["id"], todo.keys()) if todo else set()
        missing = [key for key in todo if key not in have]
        print(f"v indexu {len(have)}, chybí {len(missing)}")
        emb, t_load, t_embed = None, 0.0, 0.0
        if missing or req["questions"]:
            t1 = time.time()
            emb = Embedder(model_dir, m)
            t_load = time.time() - t1
        if missing:
            t1 = time.time()
            vecs = emb.embed([todo[key] for key in missing])
            from psycopg2 import sql
            q = sql.SQL("INSERT INTO {}.kb_index (chunk_key, model, vec) VALUES"
                        " (%s, %s, %s::public.halfvec) ON CONFLICT DO NOTHING").format(
                sql.Identifier(schema))
            cur.executemany(q, [(key, m["id"], vec_literal(v)) for key, v in zip(missing, vecs)])
            conn.commit()
            t_embed = time.time() - t1
            print(f"vektory {len(missing)} kousků za {t_embed:.1f} s")
        t1 = time.time()
        qvecs = emb.embed(req["questions"]) if req["questions"] else []
        answers = []
        for qi, (question, qv) in enumerate(zip(req["questions"], qvecs)):
            rows = nearest(cur, schema, m["id"], qv, todo.keys(), k * 4) if todo else []
            hits = [{"a": items[idx]["a"], "p": items[idx].get("p"), "k": items[idx]["k"],
                     "score": round(sc, 4), "chunk": ci}
                    for idx, sc, ci in aggregate(rows, owners, k)]
            answers.append({"q": question, "hits": hits})
        from psycopg2 import sql
        ins = sql.SQL("INSERT INTO {}.kb_research_result (research, req_id, question_no,"
                      " question, rank, address, project, kind, score) VALUES"
                      " (%s, %s, %s, %s, %s, %s, %s, %s, %s)").format(sql.Identifier(schema))
        cur.executemany(ins, [(req["research"], req["req_id"], qi, a["q"], r, h["a"], h["p"],
                               h["k"], h["score"])
                              for qi, a in enumerate(answers) for r, h in enumerate(a["hits"], 1)])
        cur.execute(sql.SQL("SELECT count(*) FROM {}.kb_index WHERE model = %s").format(
            sql.Identifier(schema)), (m["id"],))
        total = cur.fetchone()[0]
        conn.commit()
    finally:
        conn.close()
    t_search = time.time() - t1
    return {"research": req["research"], "model": m["id"], "answers": answers,
            "index": {"items": len(items), "chunks": len(todo), "new_chunks": len(missing),
                      "total_in_index": total},
            "timing_s": {"setup": round(t_setup, 1), "model_load": round(t_load, 1),
                         "embed_new": round(t_embed, 1), "search": round(t_search, 1),
                         "total": round(time.time() - t0, 1)}}


def main(request):
    run(request, process)


main(REQUEST)
