# Datarity — indexace znalostní vrstvy (v1, qwen3-embedding-0.6b@97b0c614).
# Šablona `datarity-knowledge-index`: ručně Celý projekt / Soubor / Složka ve Files (formulář);
# z asistenta datarity_knowledge_index (skrytý parametr KB_REQUEST = požadavek).
"""Indexace korpusu znalostní vrstvy — běží v kontejneru transformace (šablona
`datarity-knowledge-index`, nebo jednorázová transformace `kb-index-script` ze Store šablony
„Python Script“; v obou stejný kód).

Požadavek (Files) nese položky domovského projektu s textem — úseky zdrojů (text z výsledků
příjmu) a tvrzení — a otisk textu každé položky (připravil MCP pod právy uživatele). Skript:

1. rozdělí texty na kousky (~1200 znaků), klíč kousku = sha256(model + text),
2. porovná mapování `kb_index_item` (kousek → položka) s požadavkem: položky se změněným
   otiskem nebo zmizelé z ontologie z mapování odebere, nové / změněné přidá,
3. vektory **jen chybějících kousků** spočítá primárně službou embeddingů (`POST /embed`
   bez `prompt_name`, dávky ≤ 32 vstupů a ≤ 2048 tokenů), záložně (služba nedostupná a
   požadavek to povoluje) lokálně **stejným modelem a revizí** (transformers CPU, last-token
   pooling, L2 normalizace — vektory kompatibilní s TEI); vektory se **zapisují po každé
   dávce** (přerušený běh nic neztratí, další běh naváže) a jeden běh spočítá nejvýš
   `max_new_vectors` (služba na CPU je pomalá — ADAS ~12 s na kousek); položky, kterým
   vektory ještě chybí, se do mapování přidají až v dalším běhu,
4. zapíše vektory do `kb_index` (pgvector `halfvec(1024)`) a smaže vektory, na které už žádná
   položka neukazuje.

Index nenese text — jen otisky, vektory a adresy prvků ontologie. Hledání
(`datarity_knowledge_search`) běží bez transformace: vektor otázky z MCP + SELECT.
"""
import contextlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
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

CHUNK_CHARS = 1200
CHARS_PER_TOKEN = 3          # konzervativní odhad (čeština, vzorce) → dávka se vejde do limitu
LOCAL_BATCH = 8
SERVICE_TIMEOUT = 900        # TEI na CPU (ADAS): ~12 s na kousek 1200 znaků, dávka 2048 tokenů ~1 min
DEFAULT_MAX_NEW_VECTORS = 250  # ~50 min na CPU; zbytek dopočítá další běh (navázání)
LOCAL_ENV_DIR = "/opt/python-libs/aas-envs/knowledge-index-local@1"
LOCAL_PINS = ("torch==2.6.0",)
LOCAL_PINS_PYPI = ("transformers==4.53.2", "safetensors", "huggingface_hub", "tokenizers")
TORCH_INDEX = "https://download.pytorch.org/whl/cpu"
MODELS_DIR = "/opt/python-libs/aas-models"
LOCAL_FILES = ("config.json", "model.safetensors", "tokenizer.json", "tokenizer_config.json",
               "vocab.json", "merges.txt")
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


def item_hash(item):
    """Otisk textu položky (titulek + text) — změna = položka se přeindexuje."""
    return "sha256:" + sha256_hex(f"{item.get('t') or ''}\n{item.get('x') or ''}".encode())


def vec_literal(v):
    return "[" + ",".join(f"{float(x):.6g}" for x in v) + "]"


def est_tokens(text):
    return len(text) // CHARS_PER_TOKEN + 2


def batches(texts, max_inputs=32, max_tokens=2048):
    """Indexy textů po dávkách: ≤ `max_inputs` vstupů a ≤ `max_tokens` (odhad) na dávku.
    Text delší než limit jde sám (služba ho s `truncate` zkrátí)."""
    out, cur, tok = [], [], 0
    for i, t in enumerate(texts):
        n = est_tokens(t)
        if cur and (len(cur) >= max_inputs or tok + n > max_tokens):
            out.append(cur)
            cur, tok = [], 0
        cur.append(i)
        tok += n
    if cur:
        out.append(cur)
    return out


def plan_sync(items, current, model_id, full=True):
    """Co změnit v mapování. `current` = {adresa: otisk} v indexu (pro model).

    Vrací `(drop, add, rows)`: adresy k odebrání (zmizelé nebo se změněným otiskem), položky
    k přidání a řádky mapování `(adresa, druh, otisk, pořadí, klíč, text)` přidávaných položek.
    `full=False` (jen část, např. soubor či složka) = položky mimo rozsah se nemažou."""
    want = {}
    for it in items:
        want[it["a"]] = it
    drop = sorted(a for a, h in current.items()
                  if (a in want and want[a]["h"] != h) or (full and a not in want))
    add = [it for a, it in want.items() if current.get(a) != it["h"]]
    rows = []
    for it in add:
        for no, text in enumerate(item_chunks(it)):
            rows.append((it["a"], it["k"], it["h"], no, chunk_key(model_id, text), text))
    return drop, add, rows


def complete_items(add, rows, have):
    """Přidávané položky, jejichž VŠECHNY kousky už mají vektor (`have` = klíče v indexu)
    → (položky, jejich řádky mapování, počet odložených položek)."""
    by_item = {}
    for r in rows:
        by_item.setdefault(r[0], []).append(r)
    ok_items, ok_rows, pending = [], [], 0
    for it in add:
        rs = by_item.get(it["a"], [])
        if all(r[4] in have for r in rs):
            ok_items.append(it)
            ok_rows += rs
        else:
            pending += 1
    return ok_items, ok_rows, pending


# ── položky z ontologie (sdílí MCP i ruční běh šablony) ──

T_SOURCES = "knowledge.sources"
T_CLAIMS = "knowledge.claims"
T_CONFIG = "knowledge.config"
INGEST_PREFIX = "knowledge/_ingest/result-"
MAX_RESULT_FILES = 200


def _records(docs, t, key):
    d = (docs or {}).get(t) or {}
    return [x for x in d.get(key) or [] if isinstance(x, dict)]


def wanted_sections(docs):
    """{(pid, loc): {hash, title}} úseků s otiskem — text se hledá ve výsledcích příjmu."""
    out = {}
    for src in _records(docs, T_SOURCES, "sources"):
        for sec in src.get("sections") or []:
            if isinstance(sec, dict) and sec.get("loc") and sec.get("text_hash"):
                title = " — ".join(x for x in (str(src.get("title") or ""),
                                               str(sec.get("title") or "")) if x)
                out[(str(src.get("pid")), str(sec["loc"]))] = {"hash": sec["text_hash"],
                                                               "title": title[:300]}
    return out


def texts_from_result(res, wanted):
    """Texty úseků z výsledku příjmu, jen když otisk sedí s ontologií."""
    out = {}
    if not isinstance(res, dict) or res.get("ok") is not True:
        return out
    pid = res.get("pid")
    for sec in res.get("sections") or []:
        if not isinstance(sec, dict) or not isinstance(sec.get("text"), str):
            continue
        w = wanted.get((str(pid), str(sec.get("loc"))))
        if w and "sha256:" + sha256_hex(sec["text"].encode("utf-8")) == w["hash"]:
            out[(str(pid), str(sec["loc"]))] = sec["text"]
    return out


def claim_text(cl):
    t = cl.get("text")
    if isinstance(t, dict):
        return "\n".join(str(t[x]) for x in ("cs", "en") if isinstance(t.get(x), str))
    return str(t or "")


def build_items(docs, texts, only_pids=None):
    """Položky indexu projektu (`a` lokální adresa, `k`, `t`, `x`, `h`) a počet úseků bez
    textu. `only_pids` = jen úseky těchto zdrojů a tvrzení z nich vytěžená."""
    items, missing = [], 0
    pids = set(only_pids) if only_pids else None
    for (pid, loc), w in wanted_sections(docs).items():
        if pids is not None and pid not in pids:
            continue
        x = texts.get((pid, loc))
        if x is None:
            missing += 1
            continue
        items.append({"a": f"section:{pid}#{loc}", "k": "section", "t": w["title"], "x": x})
    for cl in _records(docs, T_CLAIMS, "claims"):
        x = claim_text(cl)
        if not (cl.get("id") and x.strip()):
            continue
        if pids is not None:
            src = [str(a) for a in cl.get("extracted_from") or []]
            if not any(a.startswith("section:") and a[len("section:"):].split("#")[0] in pids
                       for a in src):
                continue
        items.append({"a": f"claim:{cl['id']}", "k": "claim", "t": "", "x": x})
    for it in items:
        it["h"] = item_hash(it)
    return items, missing


def path_rel(raw, project_id):
    """Hodnota pole `filePath` → relativní cesta souboru či složky v oblasti projektu (bez
    `root_<pid>/` a lomítek). Tvar hodnoty z FE není naměřený — snese `/root_<pid>/a/b`, `root_<pid>/a/b`
    i `a/b`."""
    rel = str(raw or "").strip().strip("/")
    root = f"root_{project_id}"
    if rel == root:
        return ""
    return rel.removeprefix(root + "/").strip("/")


def files_at_path(files, path):
    """{rel: file_id} → (druh, file_id). Vybraný soubor (cesta je mezi soubory) = jen ten
    soubor; jinak složka = soubory v ní a v podsložkách."""
    if path in files:
        return "soubor", {str(files[path])}
    pre = path + "/" if path else ""
    return "složka", {str(fid) for rel, fid in files.items() if rel.startswith(pre)}


def pids_with_files(docs, file_ids, checksums=()):
    """pid zdrojů, jejichž originál je ve výběru: `location: file:<file_id>` je mezi
    `file_ids`, NEBO `checksum` zdroje (`sha256:…` originálu) je mezi `checksums` vybraných
    souborů. Obsahem se páruje proto, že příjem originál kopíruje do `knowledge/originals/`
    a zdroj ukazuje na kopii, ne na soubor, který uživatel vidí a vybírá. Zdroje
    s `location: url:` se nezahrnují."""
    out, sums = [], set(checksums)
    for src in _records(docs, T_SOURCES, "sources"):
        loc = str(src.get("location") or "")
        if not loc.startswith("file:"):
            continue
        if loc[len("file:"):] in file_ids or str(src.get("checksum") or "") in sums:
            out.append(str(src.get("pid")))
    return out


#: Strop párování obsahem (vybrané soubory se stahují a hashují).
MAX_MATCH_FILES = 200
MAX_MATCH_BYTES = 500 * 1024 * 1024


def selection_checksums(api, docs, file_ids):
    """`sha256:…` vybraných souborů — jen když je co párovat obsahem (zdroj s originálem
    ve Files a s checksumem, který se nespároval podle file_id)."""
    need = [s for s in _records(docs, T_SOURCES, "sources")
            if str(s.get("location") or "").startswith("file:") and s.get("checksum")
            and str(s["location"])[len("file:"):] not in file_ids]
    if not need or not file_ids:
        return set()
    if len(file_ids) > MAX_MATCH_FILES:
        raise RuntimeError(f"výběr má {len(file_ids)} souborů — párování se zdroji podle "
                           f"obsahu zvládne nejvýš {MAX_MATCH_FILES}; vyber menší složku")
    out, total = set(), 0
    for fid in sorted(file_ids):
        _, data = api.download(fid)
        total += len(data)
        if total > MAX_MATCH_BYTES:
            raise RuntimeError("výběr má přes "
                               f"{MAX_MATCH_BYTES // (1024 * 1024)} MB — párování se zdroji "
                               "podle obsahu by bylo příliš velké; vyber menší složku")
        out.add("sha256:" + sha256_hex(data))
    return out


def normalize(v):
    n = math.sqrt(sum(float(x) * float(x) for x in v)) or 1.0
    return [float(x) / n for x in v]


def cosine(a, b):
    a, b = normalize(a), normalize(b)
    return sum(x * y for x, y in zip(a, b))


def min_cosine(a_vecs, b_vecs):
    """Nejmenší kosinus párů — test kompatibility lokálního výpočtu se službou (≥ 0.999)."""
    return min(cosine(a, b) for a, b in zip(a_vecs, b_vecs))


def info_problem(info, model):
    """Stejné pravidlo jako `api/embeddings.info_problem` (MCP)."""
    if not isinstance(info, dict) or "model_id" not in info or "model_sha" not in info:
        return ("/info neodpovídá formátu Hugging Face Text Embeddings Inference (TEI; čekám "
                "model_id a model_sha) — služba musí běžet na image TEI")
    mid = str(info.get("model_id") or "")
    if mid.rstrip("/").split("/")[-2:] != model["repo"].split("/"):
        return f"služba nese model {mid or '?'}, index potřebuje {model['repo']}"
    sha = str(info.get("model_sha") or info.get("revision") or "")
    if sha != model["revision"]:
        return f"služba nese revizi {sha[:12] or '?'}, index potřebuje {model['revision'][:12]}"
    return None


# ═══════════════════════════════ služba embeddingů ═══════════════════════════════

class ServiceUnavailable(Exception):
    pass


class ServiceEmbedder:
    """TEI `/embed` pro texty korpusu (bez `prompt_name`)."""
    kind = "service"

    def __init__(self, svc, model):
        self.url = (svc.get("url") or "").rstrip("/")
        # klíč jen u externí služby z formuláře (KB_EMBEDDINGS_API_KEY); standardní služba
        # instance ani požadavek z MCP klíč nepoužívají
        self.key = (os.environ.get("KB_EMBEDDINGS_API_KEY") or ""
                    if svc.get("use_key") is True else "")
        self.model = model
        self.max_inputs = int(model.get("max_batch_inputs") or 32)
        self.max_tokens = int(model.get("max_batch_tokens") or 2048)

    def _req(self, method, path, body=None):
        data = json.dumps(body).encode() if body is not None else None
        r = urllib.request.Request(self.url + path, data=data, method=method)
        r.add_header("Content-Type", "application/json")
        r.add_header("User-Agent", "datarity-knowledge-index/1")
        if self.key:
            r.add_header("Authorization", f"Bearer {self.key}")
        try:
            with urllib.request.urlopen(r, timeout=SERVICE_TIMEOUT) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            if e.code in (413, 422):
                raise ValueError(f"HTTP {e.code}") from e
            if e.code in (401, 403):
                raise RuntimeError(f"služba embeddingů odmítla přístup (HTTP {e.code})") from e
            raise ServiceUnavailable(f"HTTP {e.code}") from e
        except (urllib.error.URLError, OSError) as e:
            raise ServiceUnavailable(f"{type(e).__name__}: {e}") from e

    def check(self):
        if not self.url:
            raise ServiceUnavailable("adresa služby chybí")
        why = info_problem(self._req("GET", "/info"), self.model)
        if why:
            raise RuntimeError(f"služba embeddingů: {why} — indexaci odmítám")

    def _embed_batch(self, texts):
        try:
            res = self._req("POST", "/embed", {"inputs": texts, "normalize": True,
                                               "truncate": True})
        except ValueError:
            if len(texts) == 1:
                raise RuntimeError("služba odmítla jediný kousek (příliš dlouhý?)")
            mid = len(texts) // 2
            return self._embed_batch(texts[:mid]) + self._embed_batch(texts[mid:])
        if not (isinstance(res, list) and len(res) == len(texts)):
            raise RuntimeError("/embed nevrátilo vektor ke každému vstupu")
        return res

    def embed_batches(self, texts):
        """Po dávkách: `(indexy, vektory)` — volající zapíše každou dávku hned."""
        for idx in batches(texts, self.max_inputs, self.max_tokens):
            vecs = []
            for v in self._embed_batch([texts[i] for i in idx]):
                if len(v) != self.model["dim"]:
                    raise RuntimeError(f"vektor má {len(v)} rozměrů, čekám {self.model['dim']}")
                vecs.append(normalize(v))
            yield idx, vecs


# ═══════════════════════════════ záložní lokální výpočet ═══════════════════════════════

@contextlib.contextmanager
def _locked(path):
    """Výhradní zámek souboru `<path>.lock` (souběžné běhy v instanci sdílejí volume)."""
    import fcntl
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path + ".lock", "w") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield


def ensure_local_env():
    """torch (CPU) + transformers jednou do sdíleného volume (~0.9 GB po instalaci)."""
    if not os.path.isdir(LOCAL_ENV_DIR):
        with _locked(LOCAL_ENV_DIR):
            if not os.path.isdir(LOCAL_ENV_DIR):
                tmp = f"{LOCAL_ENV_DIR}.tmp-{os.getpid()}"
                shutil.rmtree(tmp, ignore_errors=True)
                t0 = time.time()
                pip = [sys.executable, "-m", "pip", "install", "--quiet", "--no-cache-dir",
                       "--disable-pip-version-check", "--target", tmp]
                print(f"instaluji {', '.join(LOCAL_PINS + LOCAL_PINS_PYPI)} do {LOCAL_ENV_DIR}")
                subprocess.run(pip + ["--index-url", TORCH_INDEX] + list(LOCAL_PINS), check=True)
                subprocess.run(pip + list(LOCAL_PINS_PYPI), check=True)
                os.rename(tmp, LOCAL_ENV_DIR)
                print(f"balíčky nainstalovány za {time.time() - t0:.1f} s")
    if LOCAL_ENV_DIR not in sys.path:
        sys.path.insert(0, LOCAL_ENV_DIR)


def _download(url, dest):
    """Stáhne soubor; vrací sha256 (zapíše se do výsledku — audit revize)."""
    import hashlib
    h = hashlib.sha256()
    req = urllib.request.Request(url, headers={"User-Agent": "datarity-knowledge-index/1"})
    with urllib.request.urlopen(req, timeout=1800) as r, open(dest, "wb") as f:
        while True:
            b = r.read(1 << 20)
            if not b:
                break
            h.update(b)
            f.write(b)
    return h.hexdigest()


def ensure_local_model(m):
    """Model v připnuté revizi do `aas-models/<id>/` (jen jednou, ~1.2 GB)."""
    d = f"{MODELS_DIR}/{m['id'].replace('/', '_')}"
    if not os.path.isdir(d):
        with _locked(d):
            if not os.path.isdir(d):
                tmp = f"{d}.tmp-{os.getpid()}"
                shutil.rmtree(tmp, ignore_errors=True)
                os.makedirs(tmp, exist_ok=True)
                sums = {}
                for f in LOCAL_FILES:
                    url = f"https://huggingface.co/{m['repo']}/resolve/{m['revision']}/{f}"
                    print(f"stahuji {f} ({m['repo']}@{m['revision'][:8]})")
                    sums[f] = _download(url, os.path.join(tmp, f))
                with open(os.path.join(tmp, "SHA256SUMS.json"), "w") as fh:
                    json.dump(sums, fh, indent=1)
                os.rename(tmp, d)
    os.environ["HF_HUB_OFFLINE"] = "1"
    return d


class LocalEmbedder:
    """Qwen3-Embedding lokálně: float32 CPU, levé doplnění, vektor posledního tokenu,
    L2 normalizace — totéž, co dělá TEI (pooling `last-token`)."""
    kind = "local"

    def __init__(self, m):
        ensure_local_env()
        d = ensure_local_model(m)
        import torch
        from transformers import AutoModel, AutoTokenizer
        torch.set_num_threads(max(1, min(4, os.cpu_count() or 1)))
        self.torch = torch
        self.tok = AutoTokenizer.from_pretrained(d, padding_side="left")
        self.model = AutoModel.from_pretrained(d, torch_dtype=torch.float32).eval()
        self.dim = m["dim"]
        with open(os.path.join(d, "SHA256SUMS.json")) as fh:
            self.sums = json.load(fh)

    def embed_batches(self, texts):
        for i in range(0, len(texts), LOCAL_BATCH):
            enc = self.tok(texts[i:i + LOCAL_BATCH], padding=True, truncation=True,
                           max_length=8192, return_tensors="pt")
            with self.torch.inference_mode():
                hidden = self.model(**enc).last_hidden_state
            vecs = []
            for v in hidden[:, -1, :].tolist():
                if len(v) != self.dim:
                    raise RuntimeError(f"lokální vektor má {len(v)} rozměrů")
                vecs.append(normalize(v))
            yield list(range(i, i + len(vecs))), vecs


def check_service(req):
    """Ověří službu PŘED jakýmkoli zápisem: `(služba, None)`, nebo `(None, důvod)` když je
    nedostupná a požadavek povoluje lokální výpočet. Jiný model / revize nebo nedostupnost
    bez povolené zálohy = výjimka (nic se nezapíše)."""
    svc = ServiceEmbedder(req.get("service") or {}, req["model"])
    try:
        svc.check()
        print(f"služba {svc.url}: model {req['model']['repo']}@{req['model']['revision'][:8]} OK")
        return svc, None
    except ServiceUnavailable as e:
        if not req.get("local_fallback"):
            raise RuntimeError(f"služba embeddingů {svc.url} nedostupná ({e}); záložní "
                               "lokální výpočet není povolený — nic se nezapsalo") from e
        print(f"služba embeddingů nedostupná ({e}) — vektory se spočítají lokálně")
        return None, str(e)


def pick_embedder(req, checked=None):
    """Služba (ověřená) → lokálně (jen když to požadavek povoluje)."""
    svc, why = checked if checked is not None else check_service(req)
    return (svc, None) if svc is not None else (LocalEmbedder(req["model"]), why)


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
    """`kb_index` (vektory kousků; tvar stejný jako v kb-6 — staré řádky jiného modelu
    zůstávají a nepoužijí se) + `kb_index_item` (kousek → položka ontologie)."""
    from psycopg2 import sql
    s = sql.Identifier(schema)
    cur.execute(sql.SQL(
        "CREATE TABLE IF NOT EXISTS {}.kb_index (chunk_key text NOT NULL, model text NOT NULL,"
        " vec public.halfvec({}) NOT NULL, created_at timestamptz NOT NULL DEFAULT now(),"
        " PRIMARY KEY (chunk_key, model))").format(s, sql.Literal(dim)))
    cur.execute(sql.SQL(
        "COMMENT ON TABLE {}.kb_index IS 'Znalostní vrstva: vektory kousků textu (bez textu)."
        " Klíč = sha256(model + text kousku). Spravuje indexace (datarity_knowledge_index).'"
    ).format(s))
    cur.execute(sql.SQL(
        "CREATE TABLE IF NOT EXISTS {}.kb_index_item (model text NOT NULL,"
        " address text NOT NULL, kind text NOT NULL, item_hash text NOT NULL,"
        " chunk_no int NOT NULL, chunk_key text NOT NULL,"
        " indexed_at timestamptz NOT NULL DEFAULT now(),"
        " PRIMARY KEY (model, address, chunk_no))").format(s))
    cur.execute(sql.SQL("CREATE INDEX IF NOT EXISTS kb_index_item_chunk ON {}.kb_index_item"
                        " (model, chunk_key)").format(s))
    cur.execute(sql.SQL(
        "COMMENT ON TABLE {}.kb_index_item IS 'Znalostní vrstva: mapování kousek indexu →"
        " prvek ontologie (adresa claim:/section:, pořadí kousku, otisk textu prvku; bez textu)."
        " Spravuje indexace (datarity_knowledge_index).'").format(s))


def current_items(cur, schema, model_id):
    from psycopg2 import sql
    cur.execute(sql.SQL("SELECT address, min(item_hash) FROM {}.kb_index_item WHERE model = %s"
                        " GROUP BY address").format(sql.Identifier(schema)), (model_id,))
    return {r[0]: r[1] for r in cur.fetchall()}


def existing_keys(cur, schema, model_id, keys):
    from psycopg2 import sql
    cur.execute(sql.SQL("SELECT chunk_key FROM {}.kb_index WHERE model = %s"
                        " AND chunk_key = ANY(%s)").format(sql.Identifier(schema)),
                (model_id, list(keys)))
    return {r[0] for r in cur.fetchall()}


# ═══════════════════════════════ běh ═══════════════════════════════

def process(req, api):
    t0 = time.time()
    checked = check_service(req)      # model a revize služby ověřit dřív, než se cokoli zapíše
    from psycopg2 import sql
    m = req["model"]
    mid = m["id"]
    items = req["items"]
    for it in items:
        it["h"] = it.get("h") or item_hash(it)
    schema = os.environ["DATABASE_SCHEMA"]
    s = sql.Identifier(schema)
    conn = connect()
    emb_kind, fallback_why, sums, done, pending, missing_all = None, None, None, 0, 0, []
    try:
        cur = conn.cursor()
        ensure_tables(cur, schema, m["dim"])
        conn.commit()
        current = current_items(cur, schema, mid)
        drop, add, rows = plan_sync(items, current, mid, full=req.get("full", True))
        texts = {}
        for _a, _k, _h, _no, key, text in rows:
            texts.setdefault(key, text)
        have = existing_keys(cur, schema, mid, texts.keys()) if texts else set()
        missing_all = [k for k in texts if k not in have]
        budget = max(1, int(req.get("max_new_vectors") or DEFAULT_MAX_NEW_VECTORS))
        missing = missing_all[:budget]
        print(f"položek {len(items)}, v indexu {len(current)}; odebrat {len(drop)}, "
              f"přidat {len(add)} ({len(rows)} kousků), chybí vektorů {len(missing_all)}, "
              f"v tomto běhu nejvýš {len(missing)}")
        t_embed = 0.0
        done = 0
        if missing:
            t1 = time.time()
            emb, fallback_why = pick_embedder(req, checked)
            emb_kind = emb.kind
            ins = sql.SQL("INSERT INTO {}.kb_index (chunk_key, model, vec) VALUES"
                          " (%s, %s, %s::public.halfvec) ON CONFLICT DO NOTHING").format(s)
            for idx, vecs in emb.embed_batches([texts[k] for k in missing]):
                keys = [missing[i] for i in idx]
                cur.executemany(ins, [(k, mid, vec_literal(v)) for k, v in zip(keys, vecs)])
                conn.commit()           # průběžně: přerušený běh nic neztratí
                have.update(keys)
                done += len(keys)
                print(f"vektory {done}/{len(missing)} ({emb_kind}), {time.time() - t1:.0f} s")
            sums = getattr(emb, "sums", None)
            t_embed = time.time() - t1
        add, rows, pending = complete_items(add, rows, have)
        if drop:
            cur.execute(sql.SQL("DELETE FROM {}.kb_index_item WHERE model = %s"
                                " AND address = ANY(%s)").format(s), (mid, drop))
        if rows:
            cur.executemany(sql.SQL(
                "INSERT INTO {}.kb_index_item (model, address, kind, item_hash, chunk_no,"
                " chunk_key) VALUES (%s, %s, %s, %s, %s, %s)").format(s),
                [(mid, a, k, h, no, key) for a, k, h, no, key, _t in rows])
        cur.execute(sql.SQL(
            "DELETE FROM {}.kb_index c WHERE c.model = %s AND NOT EXISTS (SELECT 1 FROM"
            " {}.kb_index_item i WHERE i.model = c.model AND i.chunk_key = c.chunk_key)"
        ).format(s, s), (mid,))
        orphans = cur.rowcount
        cur.execute(sql.SQL("SELECT count(DISTINCT address), count(*) FROM {}.kb_index_item"
                            " WHERE model = %s").format(s), (mid,))
        n_items, n_chunks = cur.fetchone()
        conn.commit()
    finally:
        conn.close()
    return {"model": mid, "embedder": emb_kind, "fallback_reason": fallback_why,
            "local_model_sha256": sums,
            "index": {"items_in_request": len(items), "removed_items": len(drop),
                      "added_items": len(add), "new_vectors": done,
                      "pending_items": pending,
                      "pending_vectors": len(missing_all) - done,
                      "orphan_vectors_removed": orphans, "items_in_index": n_items,
                      "chunks_in_index": n_chunks},
            "timing_s": {"embed": round(t_embed, 1), "total": round(time.time() - t0, 1)}}


def main(request):
    run(request, process)


# ═══════════════════════════════ ruční běh šablony (bez MCP) ═══════════════════════════════

MODEL = {"name": "qwen3-embedding-0.6b", "id": "qwen3-embedding-0.6b@97b0c614",
         "repo": "Qwen/Qwen3-Embedding-0.6B",
         "revision": "97b0c614be4d77ee51c0cef4e5f07c00f9eb65b3", "dim": 1024,
         "max_batch_inputs": 32, "max_batch_tokens": 2048}
MODES = ("project", "file", "folder", "path")  # path = 1.0.1 (soubor nebo složka)


def _load(text):
    try:
        return json.loads(text)
    except ValueError:
        import yaml  # dokument ontologie upravený ručně / changelog serveru je YAML
        return yaml.safe_load(text)


def _api_json(api, method, path, params=None, body=None):
    data = json.dumps(body).encode() if body is not None else None
    raw, _ = api._req(method, path, params, data, "application/json" if data else None)
    return json.loads(raw.decode("utf-8") or "null")


def project_id_for_schema(api, schema):
    """Id projektu podle názvu (= DB schéma) — `/Project` prostředí pod tokenem běhu."""
    rows = _api_json(api, "GET", "/Project") or []
    hit = [p for p in rows if isinstance(p, dict) and p.get("name") == schema]
    if not hit:
        raise RuntimeError(f"projekt se schématem {schema} nenajdu v /Project")
    return int(hit[0]["id"])


def read_ontology(api, pid):
    """Záznamy znalostní vrstvy projektu `{typ: dokument}` — oblast Ontologie (výchozí
    verze, jinak open; stejně jako čtení v MCP), nebo Files (etapa 1)."""
    try:
        _api_json(api, "GET", "/Ontologies/api-info")
        area = True
    except urllib.error.HTTPError as e:
        if e.code not in (404, 405):
            raise
        area = False
    if area:
        onts = [o for o in _api_json(api, "GET", "/Ontologies", {"projectId": pid}) or []
                if isinstance(o, dict) and pid in (o.get("projects") or [])]
        if not onts:
            raise RuntimeError("projekt nemá ontologii (oblast Ontologie)")
        vers = _api_json(api, "GET", f"/Ontologies/{onts[0]['id']}/versions") or []
        pick = (next((v for v in vers if v.get("isDefault")), None)
                or next((v for v in vers if v.get("isOpen")), None))
        if not pick:
            raise RuntimeError("ontologie nemá verzi")
        vid = pick["id"]
        man = _load(str((_api_json(api, "GET", f"/Ontologies/versions/{vid}/manifest")
                         or {}).get("manifest") or "{}"))
        recs = {r.get("type"): r for r in (man or {}).get("records") or []
                if isinstance(r, dict) and r.get("path")}
        want = [recs[t]["path"] for t in (T_CONFIG, T_SOURCES, T_CLAIMS) if t in recs]
        res = _api_json(api, "POST", f"/Ontologies/versions/{vid}/documents/read",
                        body={"items": [{"key": k} for k in want]}) or {}
        content = {str(it.get("key")): str((it.get("document") or {}).get("content") or "")
                   for it in res.get("items") or [] if it.get("status") == 200}
        return {t: _load(content[recs[t]["path"]]) for t in (T_CONFIG, T_SOURCES, T_CLAIMS)
                if t in recs and content.get(recs[t]["path"])}
    files = api.list_files("ontology")
    if "ontology/ontology.yaml" not in files:
        raise RuntimeError("projekt nemá ontologii (Files ontology/ontology.yaml)")
    man = _load(api.download(files["ontology/ontology.yaml"])[1].decode("utf-8"))
    out = {}
    for r in (man or {}).get("records") or []:
        if isinstance(r, dict) and r.get("type") in (T_CONFIG, T_SOURCES, T_CLAIMS):
            fid = r.get("file_id") or files.get(str(r.get("path")))
            if fid:
                out[r["type"]] = _load(api.download(fid)[1].decode("utf-8"))
    return out


def section_texts_from_files(api, wanted):
    """Texty úseků z výsledků příjmu ve Files (od nejnovějšího)."""
    out = {}
    if not wanted:
        return out
    files = api.list_files("knowledge")
    for rel in sorted((r for r in files if r.startswith(INGEST_PREFIX) and r.endswith(".json")),
                      reverse=True)[:MAX_RESULT_FILES]:
        try:
            res = json.loads(api.download(files[rel])[1].decode("utf-8"))
        except Exception as e:  # noqa: BLE001 — nečitelný výsledek se přeskočí
            print(f"výsledek příjmu {rel} nejde přečíst ({e}) — přeskakuji")
            continue
        for key, text in texts_from_result(res, wanted).items():
            out.setdefault(key, text)
        if len(out) >= len(wanted):
            break
    return out


def manual_request(params, api):
    """Požadavek ručního běhu (režim `project` / `path`) z formuláře šablony. Soubor
    nebo složka: zdroje s originálem v tom souboru / ve složce (a podsložkách) + tvrzení
    z jejich úseků; položky mimo výběr se z indexu nemažou (`full` jen u celého projektu)."""
    mode = params.get("KB_MODE") or "project"
    docs = read_ontology(api, api.project_id)
    if T_CONFIG not in docs:
        raise RuntimeError("znalostní vrstva v projektu není zapnutá (knowledge.config)")
    pids = None
    if mode in ("file", "folder", "path"):
        code = "KB_FOLDER" if mode == "folder" else "KB_PATH"
        if not str(params.get(code) or "").strip():
            raise RuntimeError({"file": "režim Soubor ve Files: vyber soubor (prázdný seznam "
                                        "= vyber projekt v záhlaví FE)",
                                "folder": "režim Složka ve Files: zadej cestu složky, např. "
                                          "smernice",
                                "path": "režim Soubor nebo složka ve Files: vyber soubor "
                                        "nebo složku"}[mode])
        path = path_rel(params.get(code), api.project_id)
        files = api.list_files(path.split("/", 1)[0])
        if mode == "file":
            if path not in files:
                raise RuntimeError(f"soubor '{path}' ve Files projektu není")
            kind, ids = "soubor", {str(files[path])}
        elif mode == "folder":
            kind, ids = "složka", {str(fid) for rel, fid in files.items()
                                   if rel.startswith(path + "/")}
            if not ids:
                raise RuntimeError(f"složka '{path}' ve Files projektu není nebo je prázdná "
                                   "(cesta bez úvodního lomítka, např. smernice/2026)")
        else:
            kind, ids = files_at_path(files, path)
        pids = pids_with_files(docs, ids, selection_checksums(api, docs, ids))
        print(f"{kind} '{path or '/'}': souborů {len(ids)}, zdrojů s originálem {len(pids)}")
        if not pids:
            raise RuntimeError(
                f"{kind} '{path or '/'}': souborů {len(ids)}, žádný neodpovídá originálu "
                "zdroje znalostní vrstvy (ani file_id, ani obsahem — sha256 se checksum "
                "zdroje neshoduje; soubor asi neprošel příjmem). Zdroje s adresou url: se "
                "nezahrnují.")
    texts = section_texts_from_files(api, wanted_sections(docs))
    items, missing = build_items(docs, texts, pids)
    print(f"ruční běh ({mode}): položek {len(items)}, úseků bez textu ve Files {missing}")
    try:
        budget = int(float(params.get("KB_MAX_NEW_VECTORS") or DEFAULT_MAX_NEW_VECTORS))
    except ValueError:
        budget = DEFAULT_MAX_NEW_VECTORS
    service = service_from_params(params)
    return {"model": MODEL, "items": items, "full": mode == "project",
            "service": service,
            # ruční běh lokální výpočet nepoužívá: nedostupná služba = chyba, nic se nezapíše
            "local_fallback": False,
            "max_new_vectors": budget}


STANDARD_URL = "http://datarity-embeddings"


def service_from_params(params):
    """Tokenizér z formuláře: standard = služba instance bez klíče; externí = adresa a klíč
    povinné (model a revizi ověří `/info` před indexací)."""
    if (params.get("KB_EMBEDDINGS") or "standard") != "external":
        return {"url": STANDARD_URL, "use_key": False}
    url = (params.get("KB_EMBEDDINGS_URL") or "").strip()
    if not re.match(r"^https?://\S+$", url):
        raise RuntimeError("externí služba: vyplň Adresu služby (např. http://192.168.1.20:8080)")
    if not (params.get("KB_EMBEDDINGS_API_KEY") or "").strip():
        raise RuntimeError("externí služba: vyplň API klíč")
    return {"url": url.rstrip("/"), "use_key": True}


def request_from_param(raw, project_id, environment_id, api):
    """`KB_REQUEST` (vyplňuje MCP): cesta požadavku ve Files, nebo JSON konstant. `None`,
    když soubor požadavku už ve Files není (MCP ho po přečtení výsledku maže; parametr
    v transformaci zůstává) — pak jde o ruční běh."""
    raw = (raw or "").strip()
    if raw.startswith("{"):
        return json.loads(raw)
    rel = path_rel(raw, project_id)
    fid = api.list_files(rel.split("/", 1)[0]).get(rel)
    if not fid:
        print(f"požadavek asistenta {rel} už ve Files není (vyřízený) — ruční běh podle "
              "formuláře")
        return None
    return {"file_id": fid, "path": rel, "project_id": project_id,
            "environment_id": environment_id}


def main_from_env(request=None):
    """Vstup skriptu. `request` = konstanty vložené do skriptu (jen jednorázová transformace
    z „Python Script“). Šablona `datarity-knowledge-index` běží vždy se svým skriptem: režim
    určuje skrytý parametr `KB_REQUEST` — neprázdný = požadavek z MCP (Files), prázdný =
    ruční běh podle formuláře."""
    if request:
        main(request)
        return
    import datetime
    import uuid
    e = os.environ
    env_id = int(e["ENVIRONMENT_ID"])
    api = Api(0, env_id)
    api.project_id = project_id_for_schema(api, e["DATABASE_SCHEMA"])
    if (e.get("KB_REQUEST") or "").strip():
        req = request_from_param(e["KB_REQUEST"], api.project_id, env_id, api)
        if req:
            main(req)
            return
    mode = e.get("KB_MODE") or "project"
    if mode not in MODES:
        raise SystemExit(f"KB_MODE {mode}: povolené {', '.join(MODES)}")
    rid = datetime.datetime.now(datetime.UTC).strftime("%Y%m%dT%H%M%S") + "-" + uuid.uuid4().hex[:6]
    req = {"req_id": rid, **manual_request(e, api),
           "out": {"result_path": f"knowledge/_index/result-{rid}.json"}}
    try:
        result = {"req_id": rid, "ok": True, **process(req, api)}
    except Exception as ex:  # noqa: BLE001 — chyba do výsledku a běh selže
        print(f"error: {type(ex).__name__}: {ex}")
        result = {"req_id": rid, "ok": False, "error": f"{type(ex).__name__}: {ex}"}
    api.upload(req["out"]["result_path"],
               json.dumps(result, ensure_ascii=False, indent=1).encode("utf-8"),
               "application/json")
    print(f"výsledek zapsán: {req['out']['result_path']}")
    if not result["ok"]:
        sys.exit(1)
    print("hotovo: " + json.dumps(result.get("index"), ensure_ascii=False))



main_from_env()
