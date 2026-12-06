#!/usr/bin/env python3
"""JARVIS Bayt al-Hikma R1B. Independent loopback-only, read-only library API."""
import argparse
import contextlib
import hmac
import json
import os
import re
import secrets
import shutil
import socket
import sqlite3
import stat
import subprocess
import tempfile
import threading
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HOME = Path.home()
BASE = Path("/run/media") / HOME.name / "STORAGE_2TB"
ROOT = BASE / "Library"
APP = HOME / ".local/share/jarvis-bayt-al-hikma"
TOKEN = HOME / ".config/jarvis-bayt-al-hikma/token"
UNIT = HOME / ".config/systemd/user/jarvis-bayt-al-hikma.service"
PORT = 8766
XPERION_IP = "100.107.228.31"
SPECS = {
    "islamic": ("Islamic Library", "26_Religion/01_Islam",
                "_Catalog/bayt_al_hikma.sqlite"),
    "literature": ("World Literature", "25_Literature",
                   "_Catalog/world_literature_r41.sqlite"),
    "knowledge": ("Knowledge & Learning", "", "_Catalog/knowledge_r44.sqlite"),
}
SELECT = {
    "islamic": """SELECT f.id AS id, r.title, r.author, r.category AS subject,
        r.language, r.source, f.format, f.bytes, f.local_path AS path
        FROM files f JOIN records r ON r.id=f.record_id
        WHERE f.available=1 AND coalesce(f.local_path,'')<>''""",
    "literature": """SELECT f.id AS id, b.title, b.author, '' AS subject,
        b.language, b.source, f.format, f.bytes, f.path
        FROM files f JOIN books b ON b.id=f.book_id
        WHERE coalesce(f.path,'')<>''""",
    "knowledge": """SELECT id, title, author, topic AS subject,
        '' AS language, '' AS source, format, bytes, path
        FROM books WHERE coalesce(path,'')<>''""",
}
EXCLUDED = {"00_inbox", "98_staging", "99_quarantine", "_catalog",
            "91_archives", "43_datasets", "afg-war-diary.html"}
FORMATS = {".pdf", ".epub", ".mobi", ".azw", ".azw3", ".djvu", ".djv",
           ".txt", ".md", ".html", ".htm", ".doc", ".docx", ".odt",
           ".rtf", ".ppt", ".pptx", ".odp", ".xls", ".xlsx", ".ods", ".chm"}


def fold(value):
    return unicodedata.normalize("NFKC", str(value or "")).casefold()


def allowed_rel(path):
    return all(fold(part) not in EXCLUDED and not part.startswith(".")
               for part in Path(path).parts if part not in ("/", "")) and ".." not in Path(path).parts


class Catalogue:
    def __init__(self, root):
        self.root = Path(root).resolve()

    def location(self, collection):
        _, sub, db = SPECS[collection]
        return self.root / sub, self.root / sub / db

    @contextlib.contextmanager
    def connect(self, collection):
        _, db = self.location(collection)
        if not db.is_file() or not db.resolve().is_relative_to(self.root):
            raise FileNotFoundError(collection)
        con = sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True, timeout=4)
        try:
            con.row_factory = sqlite3.Row
            con.execute("PRAGMA query_only=ON")
            con.create_function("bah_fold", 1, fold, deterministic=True)
            con.create_function("bah_allowed", 1, lambda p: int(bool(p) and allowed_rel(p)), deterministic=True)
            yield con
        finally:
            con.close()

    def status(self):
        items = []
        for key, (label, _, _) in SPECS.items():
            try:
                with self.connect(key) as con:
                    count = con.execute("SELECT count(*) FROM (" + SELECT[key] +
                                        ") WHERE bah_allowed(path)=1").fetchone()[0]
                items.append({"id": key, "label": label, "available": True, "indexed_files": count})
            except (OSError, sqlite3.Error):
                items.append({"id": key, "label": label, "available": False})
        return items

    def search(self, key, q, limit, offset):
        tokens = fold(q).split()[:8]
        expr = "bah_fold(coalesce(title,'')||' '||coalesce(author,'')||' '||coalesce(subject,'')||' '||coalesce(language,'')||' '||coalesce(source,'')||' '||coalesce(path,''))"
        where = " WHERE bah_allowed(path)=1"
        for _ in tokens:
            where += " AND instr(" + expr + ",?)>0"
        sql = ("SELECT id,title,author,subject,language,source,format,bytes FROM (" +
               SELECT[key] + ")" + where +
               " ORDER BY title COLLATE NOCASE,id LIMIT ? OFFSET ?")
        with self.connect(key) as con:
            rows = con.execute(sql, tokens + [limit + 1, offset]).fetchall()
        items = []
        for row in rows[:limit]:
            d = dict(row)
            d["id"] = str(d["id"])
            d["collection"] = key
            d["download_url"] = "/api/library/document/" + key + "/" + urllib.parse.quote(d["id"], safe="")
            items.append(d)
        return {"collection": key, "items": items, "has_more": len(rows) > limit, "offset": offset}

    def document(self, key, ident):
        with self.connect(key) as con:
            row = con.execute("SELECT path,source,format FROM (" + SELECT[key] + ") WHERE id=? AND bah_allowed(path)=1",
                              (ident,)).fetchone()
        if row is None:
            raise FileNotFoundError("record")
        # BAH R1E.1A OpenITI
        openiti = (key == "islamic" and
                   str(row["source"]).casefold() == "openiti" and
                   str(row["format"]).upper() == "TEXT")
        raw = Path(row["path"])
        shelf, _ = self.location(key)
        candidates = [raw] if raw.is_absolute() else [shelf / raw, self.root / raw]
        valid = set()
        for item in candidates:
            try:
                p = item.resolve(strict=True)
                rel = p.relative_to(self.root)
                if (p.is_relative_to(shelf.resolve()) and allowed_rel(rel) and
                        (p.suffix.lower() in FORMATS or openiti) and p.is_file()):
                    valid.add(p)
            except (OSError, ValueError, RuntimeError):
                continue
        if len(valid) != 1:
            raise FileNotFoundError("document unavailable or ambiguous")
        p = valid.pop()
        fd = os.open(p, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            actual = Path("/proc/self/fd/" + str(fd)).resolve(strict=True)
            info = os.fstat(fd)
            if (actual != p or not stat.S_ISREG(info.st_mode) or
                    not actual.is_relative_to(shelf.resolve())):
                raise FileNotFoundError("document rejected")
            if openiti:
                head = os.pread(fd, 1024, 0)
                if b"OpenITI" not in head or b"\x00" in head:
                    raise FileNotFoundError("OpenITI text signature missing")
                import codecs
                try:
                    codecs.getincrementaldecoder("utf-8")().decode(head, final=False)
                except UnicodeError:
                    raise FileNotFoundError("OpenITI text is not valid UTF-8") from None
            return os.fdopen(fd, "rb"), p.name, info.st_size
        except BaseException:
            os.close(fd)
            raise


class Handler(BaseHTTPRequestHandler):
    server_version = "BAH/1B"
    sys_version = ""

    def log_message(self, fmt, *args):
        # Do not log query strings, document IDs or request headers.
        pass

    def reply(self, status, data):
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        try:
            self.dispatch()
        except (BrokenPipeError, ConnectionResetError):
            pass
        except (OSError, sqlite3.Error):
            self.reply(503, {"error": "catalog unavailable"})

    def dispatch(self):
        parsed = urllib.parse.urlsplit(self.path)
        if parsed.path == "/health":
            self.reply(200, {"service": "JARVIS Bayt al-Hikma", "revision": "R1B", "status": "online"})
            return
        auth = self.headers.get("Authorization", "")
        expected = "Bearer " + self.server.token
        if not hmac.compare_digest(auth.encode("utf-8"), expected.encode("utf-8")):
            self.reply(401, {"error": "authorization required"})
            return
        cat = self.server.catalogue
        if parsed.path == "/api/library/collections":
            self.reply(200, {"collections": cat.status()})
            return
        if parsed.path == "/api/library/search":
            try:
                p = urllib.parse.parse_qs(parsed.query, max_num_fields=12)
                key = p.get("collection", ["all"])[0]
                q = p.get("q", [""])[0]
                limit = int(p.get("limit", ["30"])[0])
                offset = int(p.get("offset", ["0"])[0])
                if key not in (*SPECS, "all") or len(q) > 200 or not 1 <= limit <= 100 or not 0 <= offset <= 100000:
                    raise ValueError
            except ValueError:
                self.reply(400, {"error": "invalid search parameters"})
                return
            groups = []
            for k in SPECS if key == "all" else [key]:
                try:
                    groups.append(cat.search(k, q, limit, offset))
                except (OSError, sqlite3.Error):
                    groups.append({"collection": k, "items": [], "error": "catalog unavailable", "has_more": False})
            self.reply(200, {"groups": groups, "query": q})
            return
        m = re.fullmatch(r"/api/library/document/([a-z]+)/([^/]{1,200})", parsed.path)
        if m and m[1] in SPECS:
            try:
                f, name, size = cat.document(m[1], urllib.parse.unquote(m[2]))
            except (OSError, ValueError):
                self.reply(404, {"error": "document not available"})
                return
            with f:
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Disposition", "attachment; filename*=UTF-8''" + urllib.parse.quote(name, safe=""))
                self.send_header("Content-Length", str(size))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.end_headers()
                try:
                    shutil.copyfileobj(f, self.wfile, 256 * 1024)
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass
            return
        self.reply(404, {"error": "not found"})


def make_server(root, token, port=PORT):
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    server.catalogue = Catalogue(root)
    server.token = token
    return server


def guard():
    ips = subprocess.check_output(["tailscale", "ip", "-4"], text=True, timeout=8).split()
    if XPERION_IP not in ips or not os.path.ismount(BASE) or not ROOT.is_dir():
        raise SystemExit("STOP: Xperion / STORAGE_2TB verification failed")
    for key in SPECS:
        with Catalogue(ROOT).connect(key) as con:
            con.execute("SELECT * FROM (" + SELECT[key] + ") LIMIT 1").fetchone()


def token_value():
    return TOKEN.read_text(encoding="ascii").strip()


def probe():
    token = token_value()
    endpoint = f"http://127.0.0.1:{PORT}"
    def get(path, authenticated=True):
        headers = {"Authorization": "Bearer " + token} if authenticated else {}
        with urllib.request.urlopen(urllib.request.Request(endpoint + path, headers=headers), timeout=30) as r:
            return json.load(r)
    print(json.dumps(get("/health", False), ensure_ascii=False))
    try:
        get("/api/library/collections", False)
        raise RuntimeError("Authentication check failed")
    except urllib.error.HTTPError as e:
        if e.code != 401:
            raise
    print("PASS: unauthenticated catalog denied")
    print(json.dumps(get("/api/library/collections"), ensure_ascii=False, indent=2))
    for key in SPECS:
        response = get("/api/library/search?collection=" + key + "&limit=1")
        group = response["groups"][0]
        if "error" in group:
            raise RuntimeError(key + " catalog search failed")
        print("PASS:", key, "search; sample rows:", len(group["items"]))
        samples = get("/api/library/search?collection=" + key + "&limit=10")["groups"][0]["items"]
        usable = 0
        for item in samples:
            try:
                f, _, _ = Catalogue(ROOT).document(key, item["id"])
                f.close()
                usable += 1
            except (OSError, ValueError):
                pass
        print("Document path check:", key, usable, "of", len(samples), "samples readable")


def install():
    guard()
    target = APP / "library_r1b.py"
    source = Path(__file__).resolve().read_bytes()
    unit = """[Unit]
Description=JARVIS Bayt al-Hikma R1B read-only library
After=default.target

[Service]
Type=simple
ExecStart=/usr/bin/python3 %h/.local/share/jarvis-bayt-al-hikma/library_r1b.py --serve
Restart=on-failure
RestartSec=5
NoNewPrivileges=yes
UMask=0077

[Install]
WantedBy=default.target
"""
    # Never overwrite an independently modified installation.
    if target.exists() and target.read_bytes() != source:
        raise SystemExit("STOP: service script already exists with different contents")
    if UNIT.exists() and UNIT.read_text() != unit:
        raise SystemExit("STOP: service unit already exists with different contents")
    if not UNIT.exists():
        with socket.socket() as s:
            try:
                s.bind(("127.0.0.1", PORT))
            except OSError:
                raise SystemExit("STOP: loopback port 8766 already in use")
    os.umask(0o077)
    APP.mkdir(parents=True, exist_ok=True)
    TOKEN.parent.mkdir(parents=True, exist_ok=True)
    UNIT.parent.mkdir(parents=True, exist_ok=True)
    if not TOKEN.exists():
        with TOKEN.open("x", encoding="ascii") as f:
            f.write(secrets.token_urlsafe(48) + "\n")
    if TOKEN.is_symlink() or TOKEN.stat().st_mode & 0o077 or len(token_value()) < 32:
        raise SystemExit("STOP: token file has unsafe permissions or content")
    if not target.exists():
        with target.open("xb") as f:
            f.write(source)
    if not UNIT.exists():
        with UNIT.open("x", encoding="utf-8") as f:
            f.write(unit)
    subprocess.run(["systemctl", "--user", "daemon-reload"], check=True)
    subprocess.run(["systemctl", "--user", "enable", "--now", UNIT.name], check=True)
    import time
    for _ in range(20):
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{PORT}/health", timeout=1) as r:
                if r.status == 200:
                    break
        except (OSError, urllib.error.URLError):
            time.sleep(0.5)
    probe()
    print("===== R1B COMPLETE — LOOPBACK ONLY =====")
    print("No wallpaper, original catalog or JARVIS repository changed.")
    print("Token stored privately; do not paste its contents into chat.")


def self_test():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        for key, (_, sub, dbname) in SPECS.items():
            db = root / sub / dbname
            db.parent.mkdir(parents=True, exist_ok=True)
            with sqlite3.connect(db) as con:
                if key == "knowledge":
                    con.executescript("CREATE TABLE books(id INTEGER, path TEXT, topic TEXT, title TEXT, author TEXT, format TEXT, bytes INTEGER);")
                    con.execute("INSERT INTO books VALUES(1,'sample.pdf','Computer Science','Cloud Systems','Test','PDF',8)")
                    con.execute("INSERT INTO books VALUES(2,'99_Quarantine/bad.pdf','Test','Hidden','Test','PDF',8)")
                elif key == "literature":
                    con.executescript("CREATE TABLE books(id INTEGER,title TEXT,author TEXT,language TEXT,source TEXT); CREATE TABLE files(id INTEGER,book_id INTEGER,format TEXT,path TEXT,bytes INTEGER);")
                    con.execute("INSERT INTO books VALUES(1,'Cloud Systems','Test','en','Test')")
                    con.execute("INSERT INTO files VALUES(1,1,'PDF','sample.pdf',8)")
                else:
                    con.executescript("CREATE TABLE records(id INTEGER,title TEXT,author TEXT,category TEXT,language TEXT,source TEXT); CREATE TABLE files(id INTEGER,record_id INTEGER,format TEXT,local_path TEXT,available INTEGER,bytes INTEGER);")
                    con.execute("INSERT INTO records VALUES(1,'Cloud Systems','Test','General','ar','Test')")
                    con.execute("INSERT INTO files VALUES(1,1,'PDF','sample.pdf',1,8)")
            (root / sub / "sample.pdf").write_bytes(b"%PDF-1.4")
        cat = Catalogue(root)
        assert all(item["indexed_files"] == 1 for item in cat.status())
        for key in SPECS:
            assert len(cat.search(key, "CLOUD", 10, 0)["items"]) == 1
            f, _, size = cat.document(key, "1")
            with f:
                assert f.read() == b"%PDF-1.4" and size == 8
        try:
            cat.document("knowledge", "2")
            raise AssertionError("quarantine should be inaccessible")
        except FileNotFoundError:
            pass
        server = make_server(root, "test-token", 0)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        endpoint = "http://127.0.0.1:" + str(server.server_port)
        try:
            try:
                urllib.request.urlopen(endpoint + "/api/library/collections", timeout=3)
                raise AssertionError("anonymous catalog exposed")
            except urllib.error.HTTPError as e:
                assert e.code == 401
            req = urllib.request.Request(endpoint + "/api/library/search?q=cloud", headers={"Authorization": "Bearer test-token"})
            with urllib.request.urlopen(req, timeout=3) as r:
                assert len(json.load(r)["groups"]) == 3
            req = urllib.request.Request(endpoint + "/api/library/document/knowledge/1", headers={"Authorization": "Bearer test-token"})
            with urllib.request.urlopen(req, timeout=3) as r:
                assert r.read() == b"%PDF-1.4"
                assert r.headers["Content-Disposition"].startswith("attachment;")
            req = urllib.request.Request(endpoint + "/api/library/document/knowledge/2", headers={"Authorization": "Bearer test-token"})
            try:
                urllib.request.urlopen(req, timeout=3)
                raise AssertionError("quarantine document exposed")
            except urllib.error.HTTPError as e:
                assert e.code == 404
        finally:
            server.shutdown()
            server.server_close()
            thread.join()
        print("PASS: catalog schemas, search, protected downloads, quarantine exclusion, authentication and HTTP fixture")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", nargs="?", choices=["install"], default="install")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--serve", action="store_true")
    modes.add_argument("--probe", action="store_true")
    modes.add_argument("--self-test", action="store_true")
    args = parser.parse_args()
    if args.self_test:
        self_test()
    elif args.probe:
        probe()
    elif args.serve:
        guard()
        with make_server(ROOT, token_value()) as server:
            server.serve_forever()
    else:
        self_test()
        install()
