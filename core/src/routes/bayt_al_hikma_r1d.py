"""JARVIS Bayt al-Hikma -- local-only Zephyrus workspace/proxy."""
import json
import re
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse

router = APIRouter(prefix="/bayt-al-hikma", tags=["Bayt al-Hikma"])
UPSTREAM = "http://127.0.0.1:18766"
TOKEN_FILE = Path.home() / ".config/jarvis-bayt-al-hikma/token"
PAGE = Path(__file__).resolve().parents[1] / "static/mission_control/bayt_al_hikma_r1d.html"
COLLECTIONS = {"islamic", "literature", "knowledge"}
HEADERS = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
           "Referrer-Policy": "no-referrer"}


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())


def local_only(request: Request):
    peer = request.client.host if request.client else ""
    host = request.url.hostname
    if (peer not in {"127.0.0.1", "::1", "::ffff:127.0.0.1"} or
            host not in {"127.0.0.1", "localhost", "::1"} or
            request.headers.get("sec-fetch-site") == "cross-site"):
        raise HTTPException(403, "Bayt al-Hikma is available on the local Zephyrus console only")


def upstream(path, auth=True):
    headers = {}
    if auth:
        try:
            token = TOKEN_FILE.read_text(encoding="ascii").strip()
            if not re.fullmatch(r"[A-Za-z0-9_-]{64}", token):
                raise ValueError
        except (OSError, ValueError):
            raise HTTPException(503, "Library credential unavailable; run R1C.1") from None
        headers["Authorization"] = "Bearer " + token
    try:
        return OPENER.open(urllib.request.Request(UPSTREAM + path, headers=headers), timeout=30)
    except urllib.error.HTTPError as error:
        status = error.code
        error.close()
        if status == 404:
            raise HTTPException(404, "Document not available") from None
        if status == 401:
            raise HTTPException(503, "Library authentication failed; run R1C.1") from None
        raise HTTPException(502, "Xperion library returned an error") from None
    except (OSError, urllib.error.URLError):
        raise HTTPException(503, "Xperion library tunnel unavailable; run R1C.1") from None


def get_json(path, auth=True):
    with upstream(path, auth) as response:
        data = response.read(2_000_001)
    if len(data) > 2_000_000:
        raise HTTPException(502, "Library response too large")
    try:
        result = json.loads(data)
    except (ValueError, UnicodeError):
        raise HTTPException(502, "Invalid library response") from None
    return JSONResponse(result, headers=HEADERS)


@router.get("/", response_class=HTMLResponse)
def library_page(request: Request):
    local_only(request)
    return HTMLResponse(PAGE.read_text(encoding="utf-8"), headers={
        **HEADERS,
        "Content-Security-Policy": "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; connect-src 'self'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'",
        "X-Frame-Options": "DENY",
    })


@router.get("/health")
def health(request: Request):
    local_only(request)
    return get_json("/health", False)


@router.get("/collections")
def collections(request: Request):
    local_only(request)
    return get_json("/api/library/collections")


@router.get("/search")
def search(request: Request, collection: str = "all", q: str = "", limit: int = 20, offset: int = 0):
    local_only(request)
    if collection not in COLLECTIONS | {"all"} or len(q) > 200 or not 1 <= limit <= 100 or not 0 <= offset <= 100000:
        raise HTTPException(400, "Invalid search parameters")
    return get_json("/api/library/search?" + urllib.parse.urlencode({
        "collection": collection, "q": q, "limit": limit, "offset": offset}))


@router.get("/document/{collection}/{ident}")
def document(request: Request, collection: str, ident: str):
    local_only(request)
    if collection not in COLLECTIONS or not 1 <= len(ident) <= 200 or "/" in ident or "\\" in ident:
        raise HTTPException(400, "Invalid document identifier")
    source = upstream("/api/library/document/" + collection + "/" + urllib.parse.quote(ident, safe=""))
    headers = dict(HEADERS)
    cd = source.headers.get("Content-Disposition", "")
    if cd.startswith("attachment;") and re.fullmatch(r"[\x20-\x7e]{1,2048}", cd):
        headers["Content-Disposition"] = cd
    else:
        headers["Content-Disposition"] = 'attachment; filename="document"'
    size = source.headers.get("Content-Length", "")
    if size.isdecimal():
        headers["Content-Length"] = size

    def stream():
        try:
            while True:
                chunk = source.read(256 * 1024)
                if not chunk:
                    break
                yield chunk
        finally:
            source.close()

    return StreamingResponse(stream(), media_type="application/octet-stream", headers=headers)

# JARVIS BAYT AL-HIKMA R1E.1 — safe inline document reader
@router.get("/read/{collection}/{ident}")
def read_document(request: Request, collection: str, ident: str):
    local_only(request)
    if collection not in COLLECTIONS or not 1 <= len(ident) <= 200 or "/" in ident or "\\" in ident:
        raise HTTPException(400, "Invalid document identifier")
    source = upstream("/api/library/document/" + collection + "/" + urllib.parse.quote(ident, safe=""))
    try:
        cd = source.headers.get("Content-Disposition", "")
        # R1B sends a UTF-8 RFC 5987 attachment filename.
        match = re.search(r"filename\*=UTF-8''([^;]+)", cd, flags=re.I)
        name = urllib.parse.unquote(match.group(1)) if match else ""
        suffix = Path(name).suffix.lower()
        head = source.read(1024)
        # BAH R1E.1A OpenITI
        if collection == "islamic" and not head.startswith(b"%PDF-") and b"OpenITI" in head and b"\x00" not in head:
            return openiti_reader_response(source, head, request)
        if suffix == ".pdf" and head.startswith(b"%PDF-"):
            media = "application/pdf"
        elif suffix in {".txt", ".md"} and b"\x00" not in head:
            media = "text/plain; charset=utf-8"
        else:
            raise HTTPException(415, "Inline reader not available for this file. Use Download instead.")
        headers = {**HEADERS, "Content-Disposition": "inline; filename*=UTF-8''" + urllib.parse.quote(name, safe=""),
                   "X-Frame-Options": "DENY", "Referrer-Policy": "no-referrer"}
        size = source.headers.get("Content-Length", "")
        if size.isdecimal():
            headers["Content-Length"] = size
    except BaseException:
        source.close()
        raise

    def stream():
        try:
            yield head
            while True:
                chunk = source.read(256 * 1024)
                if not chunk:
                    break
                yield chunk
        finally:
            source.close()

    return StreamingResponse(stream(), media_type=media, headers=headers)

# BAH R1E.1B — OpenITI reading presentation
def openiti_reader_response(source, head, request):
    import codecs
    import html
    raw = request.query_params.get("raw") == "1"
    decoder = codecs.getincrementaldecoder("utf-8-sig")(errors="replace")
    def lines():
        pending = ""
        chunk = head
        while chunk:
            pending += decoder.decode(chunk, final=False)
            parts = pending.split("\n")
            pending = parts.pop()
            for line in parts:
                yield line.rstrip("\r")
            # Bound memory even for malformed files with enormous lines.
            if len(pending) > 262144:
                yield pending
                pending = ""
            chunk = source.read(65536)
        pending += decoder.decode(b"", final=True)
        if pending:
            yield pending.rstrip("\r")

    def escaped(value):
        return html.escape(value, quote=True)

    def annotate(value):
        # Preserve scholarly pagination markers, but distinguish them visually.
        return re.sub(r"\bPageV\d+P\d+[a-z]?\b",
                      lambda m: '<span class="page-marker">' + m[0] + "</span>",
                      escaped(value))

    def stream():
        try:
            mode_label = "Raw source" if raw else "Reading view"
            switch = '<a href="?raw=1">Raw source</a>' if not raw else '<a href="?raw=0">Reading view</a>'
            yield ("""<!doctype html><html lang="ar" dir="rtl" translate="no" class="notranslate"><meta charset="utf-8">
<meta name="google" content="notranslate"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Bayt al-Hikma | OpenITI</title>
<style>
:root{color-scheme:dark}body{margin:0;background:#101b17;color:#e8e7dc;font:22px/2.05 serif}
main{max-width:940px;margin:auto;padding:24px clamp(16px,5vw,48px)}
header{border-bottom:1px solid #506050;margin-bottom:24px;padding:10px 0;display:flex;gap:18px;flex-wrap:wrap;align-items:center;font:14px system-ui}
a{color:#d6b779}small{color:#a6b6ab}p{margin:0 0 1em;unicode-bidi:plaintext}
h2,h3,h4{color:#d6b779;line-height:1.7;margin:1.4em 0 .6em;unicode-bidi:plaintext}
pre{white-space:pre-wrap;overflow-wrap:anywhere;font:inherit;unicode-bidi:plaintext}
details{border:1px solid #506050;border-radius:8px;padding:12px;margin-bottom:24px;font:15px/1.8 system-ui}
summary{cursor:pointer;color:#d6b779}.page-marker{font:12px system-ui;direction:ltr;unicode-bidi:isolate;color:#a7b9ac;border:1px solid #506050;border-radius:4px;padding:2px 5px;white-space:nowrap}
article{overflow-wrap:anywhere} @media print{body{background:white;color:black}a,h2,h3,h4{color:#333}.page-marker{color:#555}}
</style><main><header dir="ltr"><a href="/api/knowledge/bayt-al-hikma/">← Library</a><strong>OpenITI</strong><small>""" + mode_label + "</small>" + switch + "</header>").encode("utf-8")
            if raw:
                yield b"<pre>"
                for line in lines():
                    yield (escaped(line) + "\n").encode("utf-8")
                yield b"</pre></main></html>"
                return
            yield b'<details><summary>Manuscript metadata / \xd8\xa8\xd9\x8a\xd8\xa7\xd9\x86\xd8\xa7\xd8\xaa \xd8\xa7\xd9\x84\xd9\x86\xd8\xb5</summary><pre dir="auto">'
            in_header = True
            header_count = 0
            paragraph = False
            for line in lines():
                if in_header:
                    header_count += len(line)+1
                    if line.strip() == "#META#Header#End#":
                        yield b"</pre></details><article>"
                        in_header = False
                        continue
                    if header_count <= 262144:
                        yield (escaped(line)+"\n").encode("utf-8")
                        continue
                    yield b"</pre></details><article>"
                    in_header = False
                value = line.strip()
                if not value:
                    if paragraph:
                        yield b"</p>"
                        paragraph = False
                    continue
                match = re.match(r"^###\s*(\|+)\s*(.*)$", value)
                if match:
                    if paragraph:
                        yield b"</p>"
                        paragraph = False
                    level = min(4, len(match[1])+1)
                    heading = re.sub(r"^AUTO\s+", "", match[2], count=1)
                    yield (f"<h{level}>" + annotate(heading) + f"</h{level}>").encode("utf-8")
                    continue
                if value.startswith("# "):
                    if paragraph:
                        yield b"</p>"
                    yield b"<p>"
                    paragraph = True
                    value = value[2:]
                elif value.startswith("~~"):
                    value = value[2:].lstrip()
                    if not paragraph:
                        yield b"<p>"
                        paragraph = True
                    else:
                        yield b" "
                else:
                    if not paragraph:
                        yield b"<p>"
                        paragraph = True
                    else:
                        yield b" "
                yield annotate(value).encode("utf-8")
            if in_header:
                yield b"</pre></details><p>Header boundary not found. Use Raw source to view the complete manuscript.</p>"
            else:
                if paragraph:
                    yield b"</p>"
                yield b"</article>"
            yield b"</main></html>"
        finally:
            source.close()
    return StreamingResponse(stream(), media_type="text/html", headers={
        **HEADERS, "X-Frame-Options": "DENY",
        "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; frame-ancestors 'none'",
    })

# BAH R1E.2 — dependency-free EPUB reading
@router.get("/epub/{collection}/{ident}", response_class=HTMLResponse)
def epub_reader(request: Request, collection: str, ident: str, chapter: int = 0):
    import html
    import io
    import posixpath
    import zipfile
    import xml.etree.ElementTree as ET
    from html.parser import HTMLParser

    local_only(request)
    if collection not in COLLECTIONS or not 1 <= len(ident) <= 200 or "/" in ident or "\\" in ident:
        raise HTTPException(400, "Invalid document identifier")
    if chapter < 0:
        raise HTTPException(400, "Invalid chapter")
    source = upstream("/api/library/document/" + collection + "/" + urllib.parse.quote(ident, safe=""))
    max_archive = 48 * 1024 * 1024
    try:
        cd = source.headers.get("Content-Disposition", "")
        m = re.search(r"filename\*=UTF-8''([^;]+)", cd, flags=re.I)
        filename = urllib.parse.unquote(m.group(1)) if m else ""
        if Path(filename).suffix.lower() != ".epub":
            raise HTTPException(415, "This document is not an EPUB")
        declared = source.headers.get("Content-Length", "")
        if declared.isdecimal() and int(declared) > max_archive:
            raise HTTPException(413, "EPUB exceeds 48 MiB; use Download for the original")
        data = source.read(max_archive+1)
        if len(data) > max_archive:
            raise HTTPException(413, "EPUB exceeds 48 MiB; use Download for the original")
    finally:
        source.close()

    def esc(s):
        return html.escape(str(s or ""), quote=True)

    def member(base, href):
        url = urllib.parse.urlsplit(href)
        if url.scheme or url.netloc or url.query:
            raise ValueError("external archive reference")
        value = urllib.parse.unquote(url.path)
        if not value or value.startswith("/") or "\\" in value or "\x00" in value:
            raise ValueError("unsafe archive reference")
        result = posixpath.normpath(posixpath.join(base, value))
        if result == ".." or result.startswith("../") or result.startswith("/"):
            raise ValueError("archive reference outside root")
        return result

    def read_member(z, name, limit):
        info = z.getinfo(name)
        if info.file_size > limit or info.is_dir():
            raise ValueError("oversized or invalid archive member")
        with z.open(info) as f:
            content = f.read(limit+1)
        if len(content) > limit:
            raise ValueError("oversized archive member")
        return content

    def xml(z, name):
        value = read_member(z, name, 4*1024*1024)
        text = value.decode("utf-8-sig")
        if re.search(r"<!(?:DOCTYPE|ENTITY)", text, flags=re.I):
            raise ValueError("DTD not accepted")
        return ET.fromstring(text)

    def local(tag):
        return tag.rsplit("}",1)[-1]

    class SafeChapter(HTMLParser):
        allowed = {"p","div","section","article","h1","h2","h3","h4","h5","h6",
                   "blockquote","em","strong","i","b","u","s","sup","sub","ol","ul","li",
                   "dl","dt","dd","pre","code","span","br","hr","table","tbody","thead",
                   "tfoot","tr","td","th","caption"}
        forbidden = {"head","script","style","iframe","object","embed","svg","math","form",
                     "template","noscript","audio","video","canvas"}
        void = {"br","hr","img","meta","link","input","source","area","wbr","col","base","embed"}
        def __init__(self):
            super().__init__(convert_charrefs=True)
            self.parts = []
            self.blocked = None
            self.stack = []
        def handle_starttag(self, tag, attrs):
            if self.blocked:
                return
            if tag in self.forbidden:
                if tag not in self.void:
                    self.blocked = tag
                return
            if tag == "img":
                alt = dict(attrs).get("alt","")
                if alt:
                    self.parts.append("<span class='illustration'>["+esc(alt)+"]</span>")
                return
            if tag in self.allowed:
                self.parts.append("<"+tag+">")
                if tag not in self.void:
                    self.stack.append(tag)
        def handle_startendtag(self, tag, attrs):
            self.handle_starttag(tag,attrs)
            if tag not in self.void:
                self.handle_endtag(tag)
        def handle_endtag(self, tag):
            if self.blocked:
                if tag == self.blocked:
                    self.blocked = None
                return
            if tag in self.stack:
                while self.stack:
                    last = self.stack.pop()
                    self.parts.append("</"+last+">")
                    if last == tag:
                        break
        def handle_data(self, value):
            if not self.blocked:
                self.parts.append(esc(value))
        def finish(self):
            while self.stack:
                self.parts.append("</"+self.stack.pop()+">")
            return "".join(self.parts)

    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            entries = z.infolist()
            if len(entries) > 12000 or len({x.filename for x in entries}) != len(entries):
                raise ValueError("invalid archive directory")
            if read_member(z, "mimetype", 256).strip() != b"application/epub+zip":
                raise ValueError("invalid EPUB mimetype")
            container = xml(z, "META-INF/container.xml")
            package = next((x.get("full-path") for x in container.iter()
                            if local(x.tag) == "rootfile" and x.get("full-path")), None)
            if not package:
                raise ValueError("EPUB package missing")
            package = member("", package)
            opf = xml(z, package)
            title = next((x.text for x in opf.iter() if local(x.tag)=="title" and x.text), filename)
            creator = next((x.text for x in opf.iter() if local(x.tag)=="creator" and x.text), "")
            manifest = {x.get("id"):x for x in opf.iter() if local(x.tag)=="item"}
            spine = []
            for ref in opf.iter():
                if local(ref.tag)!="itemref":
                    continue
                item = manifest.get(ref.get("idref"))
                if item is not None and item.get("media-type") in {"application/xhtml+xml","text/html"}:
                    spine.append(member(posixpath.dirname(package), item.get("href","")))
            if not spine:
                raise ValueError("no readable spine chapters")
            if chapter >= len(spine):
                raise HTTPException(404, "Chapter not found")
            content = read_member(z, spine[chapter], 8*1024*1024)
            parser = SafeChapter()
            parser.feed(content.decode("utf-8-sig", errors="replace"))
            parser.close()
            body = parser.finish()
    except HTTPException:
        raise
    except (ValueError, KeyError, RuntimeError, OSError, zipfile.BadZipFile, ET.ParseError,
            NotImplementedError):
        raise HTTPException(422, "EPUB cannot be opened by the lightweight reader; use Download for a dedicated EPUB application") from None

    count = len(spine)
    nav = []
    if chapter > 0:
        nav.append('<a href="?chapter='+str(chapter-1)+'">← Previous section</a>')
    nav.append('<span>Section '+str(chapter+1)+' / '+str(count)+'</span>')
    if chapter+1 < count:
        nav.append('<a href="?chapter='+str(chapter+1)+'">Next section →</a>')
    navigation = '<nav aria-label="Reading navigation">'+"".join(nav)+'</nav>'
    options = "".join('<li><a href="?chapter='+str(i)+'"'+
                      (' aria-current="page"' if i==chapter else '')+'>Section '+str(i+1)+'</a></li>'
                      for i in range(count))
    download = "/api/knowledge/bayt-al-hikma/document/"+collection+"/"+urllib.parse.quote(ident,safe="")
    page = """<!doctype html><html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>"""+esc(title)+""" | Bayt al-Hikma</title>
<style>
:root{color-scheme:dark}body{margin:0;background:#101b17;color:#e8e7dc;font:20px/1.85 Georgia,serif}
main{max-width:920px;margin:auto;padding:24px clamp(14px,5vw,48px)}header{border-bottom:1px solid #506050;padding-bottom:20px}
h1,h2,h3,h4{color:#d6b779;line-height:1.4}h1{font-size:clamp(23px,3vw,34px);margin:.5em 0}a{color:#d6b779}
header div,nav,details,footer{font:14px/1.6 system-ui}header small{color:#a6b6ab}
nav{display:flex;justify-content:space-between;gap:15px;flex-wrap:wrap;border:1px solid #506050;border-radius:7px;padding:12px;margin:20px 0}
details{border:1px solid #506050;border-radius:7px;padding:12px}summary{cursor:pointer;color:#d6b779}
details ol{columns:2;padding-left:24px}details a[aria-current]{font-weight:bold;color:#a1e8bd}
article{overflow-wrap:anywhere}article pre{white-space:pre-wrap}article table{max-width:100%;border-collapse:collapse}td,th{padding:6px;border:1px solid #506050}
.illustration{color:#a6b6ab;font-style:italic}footer{color:#a6b6ab;border-top:1px solid #506050;padding-top:12px}
@media(max-width:450px){details ol{columns:1}}
</style><main><header><div><a href="/api/knowledge/bayt-al-hikma/">← Library</a> · <a href=""""+esc(download)+"""">Download original</a></div>
<small>JARVIS BAYT AL-HIKMA · EPUB</small><h1 dir="auto">"""+esc(title)+"""</h1><div dir="auto">"""+esc(creator)+"""</div></header>"""+navigation+"""<details><summary>Section navigation</summary><ol>"""+options+"""</ol></details><article dir="auto">"""+body+"""</article>"""+navigation+"""<footer>Lightweight EPUB reader · text and basic formatting · original EPUB unchanged</footer></main></html>"""
    return HTMLResponse(page, headers={
        **HEADERS, "X-Frame-Options":"DENY",
        "Content-Security-Policy":"default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; frame-ancestors 'none'",
    })
