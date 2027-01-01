"""36개 분야 기술 자료 수집기. 파이썬 기본 기능만 사용하므로 추가 설치가 필요 없습니다.

  python collector.py            계속 수집 (Ctrl+C 로 멈추고, 다시 켜면 이어서 진행)
  python collector.py --trial    분야마다 10개씩만 시험 수집
  python collector.py --status   지금까지 모은 양 보기
"""
import argparse
import base64
import csv
import gzip
import hashlib
import html
import json
import os
import re
import shutil
import socket
import sqlite3
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse as up
import urllib.request
import urllib.robotparser
from html.parser import HTMLParser

import naver

HERE = os.path.dirname(os.path.abspath(__file__))
UA = "skill-archive-collector/1.0"
FOLDER = "기술자료"
GB = 1024 ** 3
WINDOW, MIN_NEW = 50, 5        # 최근 50개 중 새 자료가 5개 미만이면 그 검색어 종료
FAIL_LIMIT, STRIKES = 5, 3     # 연속 5번 실패하면 24시간 휴식, 3번 반복되면 제외
REST = 24 * 3600
DRY_LIMIT = 3                  # 넓힌 검색어 3개가 연달아 빈손이면 그 항목은 포화
MAX_FILE = 500 * 1024 ** 2
SITE_PAGES = 5000              # 사이트 하나에서 둘러볼 최대 페이지
DOC_EXT = {".pdf", ".zip", ".epub", ".djvu", ".svg", ".dxf", ".stl", ".doc", ".docx", ".hwp", ".hwpx"}
WIDEN = {                      # 기본 검색어가 끝나면 이 말들을 붙여 범위를 넓힘
    "ko": ["교재", "방법", "도면", "초보", "실패", "자격증", "장인"],
    "en": ["manual", "handbook", "technique", "patterns", "beginner", "repair", "history"],
    "ja": ["技法", "入門", "図面", "教科書", "職人", "修理", "失敗"],
}


class Resting(Exception):
    """쉬는 중이거나 제외된 사이트."""


class Offline(Exception):
    """인터넷이 끊긴 것으로 보임."""


class Skip(Exception):
    """이 자료 하나만 건너뜀 (없음, 너무 큼, 수집 금지 등)."""


class NoStorage(Exception):
    """저장할 곳이 없음. full=True 면 가득 참, 아니면 연결 끊김."""

    def __init__(self, full):
        super().__init__("저장 공간 부족" if full else "저장 위치에 연결할 수 없음")
        self.full = full


# ---------------------------------------------------------------- 설정과 분야

def read_lines(path):
    with open(path, encoding="utf-8-sig") as f:
        return f.read().splitlines()


def load_fields(path):
    fields, cur = {}, None
    for line in read_lines(path):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("["):
            num, name = line.strip("[]").split(" ", 1)
            cur = fields[num] = {"name": name, "terms": []}
        else:
            ko, en, ja = [x.strip() for x in line.split("|")]
            cur["terms"].append({"ko": ko, "en": en, "ja": ja})
    return fields


def load_details(path):
    """{분야번호: [세부 기술 이름]}"""
    out = {}
    for line in read_lines(path):
        m = re.match(r"\[(\d\d)\] (.+)", line)
        if m:
            out[m[1]] = list(dict.fromkeys(x.strip() for x in m[2].split(",") if x.strip()))
    return out


def load_communities(path):
    """[(붙일 이름, 분야 모음 또는 None)]"""
    out = []
    for line in read_lines(path):
        if "|" in line and not line.startswith("#"):
            name, nums = [x.strip() for x in line.split("|")]
            out.append((name, None if nums == "*" else set(nums.split())))
    return out


def load_sources(path):
    rows = []
    for line in read_lines(path):
        parts = line.split()
        if len(parts) >= 2 and not line.startswith("#"):
            rows.append((parts[0].zfill(2), parts[1]))
    return rows


def setup_config(path):
    if os.path.exists(path):
        with open(path, encoding="utf-8-sig") as f:
            return json.load(f)
    print("\n처음 실행입니다. 자료를 저장할 폴더를 입력하세요.")
    print(r"  예: \\나스주소\폴더이름   또는   D:\자료")
    print("  여러 곳이면 한 줄에 하나씩 넣고, 끝나면 빈 줄에서 Enter.\n")
    roots = []
    while True:
        p = input("저장 폴더: ").strip().strip('"')
        if not p:
            if roots:
                break
            continue
        if not os.path.isdir(p):
            print("  -> 그 폴더를 열 수 없습니다. 주소와 NAS 연결을 확인하세요.")
            continue
        print(f"  -> 확인. 남은 공간 {shutil.disk_usage(p).free / GB:,.0f}GB")
        roots.append(p)
    cfg = {"roots": roots, "min_free_gb": 500, "naver_id": "", "naver_secret": ""}
    if max(shutil.disk_usage(r).free for r in roots) < 600 * GB:
        cfg["min_free_gb"] = 50
        print("  공간이 넉넉하지 않아, 50GB가 남으면 멈추도록 했습니다.")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
    return cfg


# ---------------------------------------------------------------- 기록 (SQLite)

class DB:
    def __init__(self, path):
        self.lock = threading.RLock()
        self.c = sqlite3.connect(path, check_same_thread=False)
        self.c.executescript("""
        CREATE TABLE IF NOT EXISTS items(
          key TEXT PRIMARY KEY, field TEXT, term TEXT, title TEXT, source TEXT, lang TEXT,
          license TEXT, page TEXT, path TEXT, bytes INT, sha TEXT, status TEXT, tries INT DEFAULT 0,
          simhash TEXT, similar_to TEXT, saved TEXT);
        CREATE INDEX IF NOT EXISTS i_sha ON items(sha);
        CREATE INDEX IF NOT EXISTS i_field ON items(status, field);
        CREATE TABLE IF NOT EXISTS tags(key TEXT, field TEXT, term TEXT, PRIMARY KEY(key, field, term));
        CREATE TABLE IF NOT EXISTS tasks(
          id INTEGER PRIMARY KEY, field TEXT, adapter TEXT, lang TEXT, term TEXT, query TEXT,
          level INT, offset INT DEFAULT 0, state TEXT DEFAULT 'open',
          seen INT DEFAULT 0, new INT DEFAULT 0, total INT DEFAULT 0,
          UNIQUE(adapter, field, lang, query));
        CREATE TABLE IF NOT EXISTS hosts(host TEXT PRIMARY KEY, fails INT, strikes INT, until REAL);
        CREATE TABLE IF NOT EXISTS pages(
          url TEXT PRIMARY KEY, task INT, depth INT, done INT DEFAULT 0);
        CREATE INDEX IF NOT EXISTS i_pages ON pages(task, done);
        """)

    def run(self, sql, *a):
        with self.lock:
            cur = self.c.execute(sql, a)
            self.c.commit()
            return cur.rowcount

    def all(self, sql, *a):
        with self.lock:
            return self.c.execute(sql, a).fetchall()

    def one(self, sql, *a):
        with self.lock:
            return self.c.execute(sql, a).fetchone()

    def counts(self):
        return dict(self.all("SELECT field, COUNT(*) FROM items WHERE status='saved' GROUP BY field"))


# ---------------------------------------------------------------- 인터넷 접속

def refuses_ai(rules, rp, url):
    """AI 용도 수집을 거부한 사이트. 모으는 목적이 개인 AI 선생님이라, 우리 이름이 적혀 있지 않아도 따름."""
    if re.search(r"(?i)#[^\n]*\bAI\b[^\n]*(prohibit|not permitted|not allowed|forbidden|금지)", rules):
        return True
    return any(re.search(rf"(?im)^\s*user-agent:\s*{bot}\s*(#.*)?$", rules) and not rp.can_fetch(bot, url)
               for bot in ("GPTBot", "ClaudeBot", "CCBot", "Google-Extended", "anthropic-ai"))


class Net:
    def __init__(self, db, delay=2.0):
        self.db, self.delay = db, delay
        self.guard = threading.Lock()
        self.locks, self.last, self.robots = {}, {}, {}
        self.unreachable, self.timeout, self.rest = set(), 60, REST

    def _lock(self, host):
        with self.guard:
            return self.locks.setdefault(host, (threading.Lock(), threading.Semaphore(8 if host == "openapi.naver.com" else 2)))

    def check(self, host):
        row = self.db.one("SELECT strikes, until FROM hosts WHERE host=?", host)
        if row and (row[0] >= STRIKES or row[1] > time.time()):
            raise Resting(host)

    def _ok(self, host):
        self.unreachable.clear()
        self.db.run("UPDATE hosts SET fails=0, strikes=0 WHERE host=? AND (fails>0 OR strikes>0)", host)

    def _fail(self, host, wait=None):
        self.db.run("INSERT OR IGNORE INTO hosts VALUES(?,0,0,0)", host)
        if wait:
            self.db.run("UPDATE hosts SET until=? WHERE host=?", time.time() + wait, host)
            raise Resting(host)
        self.db.run("UPDATE hosts SET fails=fails+1 WHERE host=?", host)
        if self.db.one("SELECT fails FROM hosts WHERE host=?", host)[0] >= FAIL_LIMIT:
            self.db.run("UPDATE hosts SET fails=0, strikes=strikes+1, until=? WHERE host=?",
                        time.time() + self.rest, host)
            raise Resting(host)

    def get(self, url, headers=None, limit=20 * 1024 ** 2, to=None, delay=None):
        """주소를 받아 (내용, 형식, 최종주소)를 돌려줌. to 가 있으면 그 파일에 저장."""
        host = up.urlsplit(url).netloc.lower()
        self.check(host)
        safe = up.quote(url, safe="%/:=&?~#+!$,;'@()*[]")
        req = urllib.request.Request(safe, headers={"User-Agent": UA, **(headers or {})})
        pace, slots = self._lock(host)
        with slots:                                 # 한 사이트에 동시에 최대 2개 (공식 네이버 API만 8개)
            with pace:
                wait = self.last.get(host, 0) + (self.delay if delay is None else delay) - time.time()
                if wait > 0:
                    time.sleep(wait)
                self.last[host] = time.time()
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as r:
                    size = 0
                    chunks = []
                    while True:
                        block = r.read(1 << 18)
                        if not block:
                            break
                        size += len(block)
                        if size > limit:
                            raise Skip("파일이 너무 큼")
                        to.write(block) if to else chunks.append(block)
                    expected = r.headers.get("Content-Length")
                    if expected and expected.isdigit() and size < int(expected):
                        raise ConnectionError("받다가 끊김")
                    body, packed = b"".join(chunks), (r.headers.get("Content-Encoding") or "").lower()
                    if packed in ("gzip", "x-gzip") and body[:2] == b"\x1f\x8b":
                        body = gzip.decompress(body)
                    elif packed not in ("", "identity", "gzip", "x-gzip"):      # 부탁하지 않은 압축은 글자가 깨짐
                        raise Skip("읽을 수 없는 압축")
                    result = body, r.headers.get("Content-Type", ""), r.geturl()
                self._ok(host)
                return result
            except urllib.error.HTTPError as e:
                self.unreachable.clear()
                if e.code in (429, 503):
                    ra = e.headers.get("Retry-After", "")
                    self._fail(host, min(max(int(ra) if ra.isdigit() else 600, 60), REST))
                if e.code == 403 or e.code >= 500:
                    self._fail(host)
                if e.code >= 500:                   # 잠깐의 오류일 수 있으니 나중에 다시 시도
                    raise ConnectionError(f"HTTP {e.code}")
                raise Skip(f"HTTP {e.code}")
            except Skip:
                raise
            except (OSError, ValueError, urllib.error.URLError) as e:
                self.unreachable.add(host)
                if len(self.unreachable) >= 3:
                    raise Offline(str(e))
                self._fail(host)
                raise ConnectionError(str(e))
            except Exception as e:          # http.client 의 여러 오류
                self._fail(host)
                raise ConnectionError(str(e))

    def json(self, url, params=None, headers=None, delay=None):
        if params:
            url += ("&" if "?" in url else "?") + up.urlencode(params, doseq=True)
        body = self.get(url, headers, delay=delay)[0]
        try:
            return json.loads(body)
        except ValueError:
            raise Skip("알 수 없는 응답")

    def allowed(self, url):
        p = up.urlsplit(url)
        base = f"{p.scheme}://{p.netloc}"
        if base not in self.robots:
            rp = urllib.robotparser.RobotFileParser()
            try:
                body = self.get(base + "/robots.txt", limit=2 * 1024 ** 2)[0]
                rules = body.decode("utf-8", "replace")
                rp.parse(rules.splitlines())
                if refuses_ai(rules, rp, url):
                    rp = urllib.robotparser.RobotFileParser()
                    rp.parse(["User-agent: *", "Disallow: /"])
            except Skip as e:
                if "HTTP 4" not in str(e):
                    raise
                rp.parse([])                # 규칙 파일이 없으면 허용
            self.robots[base] = rp
        return self.robots[base].can_fetch(UA, url)


# ---------------------------------------------------------------- 글 처리

class Page(HTMLParser):
    def __init__(self, base):
        super().__init__(convert_charrefs=True)
        self.base, self.links, self.text, self.title = base, [], [], ""
        self.hide, self.in_title = 0, False

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "noscript"):
            self.hide += 1
        elif tag == "title":
            self.in_title = True
        elif tag == "a":
            href = dict(attrs).get("href")
            if href:
                try:
                    self.links.append(up.urljoin(self.base, href.strip()))
                except ValueError:
                    pass

    def handle_endtag(self, tag):
        if tag in ("script", "style", "noscript"):
            self.hide = max(0, self.hide - 1)
        elif tag == "title":
            self.in_title = False

    def handle_data(self, data):
        if self.in_title:
            self.title += data
        elif not self.hide and data.strip():
            self.text.append(data.strip())


def clean_url(url):
    p = up.urlsplit(url)
    q = [(k, v) for k, v in up.parse_qsl(p.query, keep_blank_values=True)
         if not re.match(r"utm_|fbclid$|gclid$|ref$|replytocom$|sessionid$|phpsessid$", k.lower())]
    return up.urlunsplit((p.scheme.lower(), p.netloc.lower(), p.path or "/", up.urlencode(q), ""))


def decode(body, ctype):
    m = re.search(r"charset=[\"']?([\w-]+)", ctype) or \
        re.search(r"charset=[\"']?([\w-]+)", body[:3000].decode("ascii", "ignore"))
    for enc in (m and m.group(1), "utf-8", "cp949"):
        try:
            return body.decode(enc)
        except (LookupError, UnicodeDecodeError, TypeError):
            pass
    return body.decode("utf-8", "replace")


def simhash(text):
    words = re.findall(r"\w+", text.lower())
    if len(words) < 80:
        return None
    v = [0] * 64
    for i in range(len(words) - 2):
        h = int.from_bytes(hashlib.blake2b(" ".join(words[i:i + 3]).encode(), digest_size=8).digest(), "big")
        for b in range(64):
            v[b] += 1 if h >> b & 1 else -1
    return sum(1 << b for b in range(64) if v[b] > 0)


def safe_name(title, key, ext):
    t = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', " ", html.unescape(title or "제목없음"))
    t = re.sub(r"\s+", " ", t).strip(" .")[:70].strip(" .") or "제목없음"
    return f"{t}_{hashlib.sha1(key.encode()).hexdigest()[:8]}{ext}"


def embed_images(net, doc, base, limit=40):
    """그림을 문서 안에 넣어, 원본 사이트가 사라져도 보이게 함."""
    cache = {}

    def data(src):
        url = up.urljoin(base, html.unescape(src))
        if url not in cache and url.startswith("http"):
            if len(cache) >= limit:
                return None
            cache[url] = None
            try:
                body, ctype, _ = net.get(url, limit=8 * 1024 ** 2, delay=min(net.delay, 0.4))
                if ctype.startswith("image/"):
                    cache[url] = f"data:{ctype.split(';')[0]};base64,{base64.b64encode(body).decode()}"
            except (Skip, Resting, ConnectionError):
                pass
        return cache.get(url)

    def tag(m):
        t = re.sub(r"\ssrcset=(\"[^\"]*\"|'[^']*')", "", m.group(0), flags=re.I)
        lazy = re.search(r"\sdata-(?:lazy-)?src=[\"']([^\"']+)", t, re.I)
        src = re.search(r"\ssrc=(\"([^\"]*)\"|'([^']*)')", t, re.I)
        found = lazy.group(1) if lazy else src and (src.group(2) or src.group(3))
        d = found and data(found)
        if not d:
            return t
        if src:
            return t[:src.start()] + f' src="{d}"' + t[src.end():]
        return t[:4] + f' src="{d}"' + t[4:]

    doc = re.sub(r"<script\b.*?</script>", "", doc, flags=re.I | re.S)
    return re.sub(r"<img\b[^>]*>", tag, doc, flags=re.I)


# ---------------------------------------------------------------- 자료 출처
# find(task)      -> (후보 목록, 다음 위치 또는 None)
# fetch(cand, f)  -> 파일 f 에 저장하고 (확장자, 본문글 또는 None)

class Archive:
    """Internet Archive: 저작권이 끝났거나 공개 라이선스가 표시된 책."""
    name, langs, fields = "archive", ("en", "ja", "ko"), None

    def __init__(self, net, cfg, db):
        self.net = net

    def find(self, t):
        q = " AND ".join(f'(title:"{w}" OR subject:"{w}")' for w in t["query"].split("+"))
        q += (" AND mediatype:texts AND NOT access-restricted-item:true AND NOT collection:usfederalcourts"
              " AND (date:[* TO 1930-12-31] OR licenseurl:*)")
        d = self.net.json("https://archive.org/advancedsearch.php", {
            "q": q, "fl[]": ["identifier", "title", "licenseurl", "date"], "rows": 10,
            "page": t["offset"] // 10 + 1, "output": "json"})
        r = d.get("response") or {}
        out = []
        for x in r.get("docs", []):
            title = x.get("title", x["identifier"])
            out.append({"key": "https://archive.org/details/" + x["identifier"], "id": x["identifier"],
                        "title": title[0] if isinstance(title, list) else str(title),
                        "license": x.get("licenseurl") or f"date {str(x.get('date', ''))[:4]}"})
        nxt = t["offset"] + 10
        return out, nxt if out and nxt < min(r.get("numFound", 0), 10000) else None

    def fetch(self, c, f):
        files = self.net.json("https://archive.org/metadata/" + c["id"]).get("files", [])
        good = [x for x in files if x["name"].lower().endswith((".pdf", ".epub", ".djvu"))
                and x.get("private") != "true" and 0 < int(x.get("size", 0) or 0) < MAX_FILE]
        if not good:
            raise Skip("받을 파일 없음")
        best = min(good, key=lambda x: (not x["name"].lower().endswith(".pdf"),
                                        x["name"].lower().endswith("_text.pdf"), -int(x["size"])))
        self.net.get(f"https://archive.org/download/{c['id']}/{up.quote(best['name'])}", limit=MAX_FILE, to=f)
        return os.path.splitext(best["name"])[1].lower(), None


class IFixit:
    name, langs, fields = "ifixit", ("en",), {"03", "07", "08"}

    def __init__(self, net, cfg, db):
        self.net = net

    def find(self, t):
        d = self.net.json("https://www.ifixit.com/api/2.0/search/" + up.quote(t["query"].replace("+", " "), safe=""),
                          {"filter": "guide", "limit": 10, "offset": t["offset"]})
        out = [{"key": x["url"], "id": x["guideid"], "title": x["title"], "license": "CC BY-NC-SA 3.0"}
               for x in d.get("results", []) if x.get("dataType") == "guide"]
        return out, t["offset"] + 10 if d.get("moreResults") else None

    def fetch(self, c, f):
        g = self.net.json(f"https://www.ifixit.com/api/2.0/guides/{c['id']}")
        parts = [f"<h1>{html.escape(g['title'])}</h1><p>난이도: {html.escape(str(g.get('difficulty') or ''))}</p>",
                 g.get("introduction_rendered") or ""]
        tools = ", ".join(x.get("text", "") for x in g.get("tools") or [])
        if tools:
            parts.append(f"<p>도구: {html.escape(tools)}</p>")
        for i, s in enumerate(g.get("steps") or [], 1):
            parts.append(f"<h2>{i}. {html.escape(s.get('title') or '')}</h2>")
            parts += [f"<p>{l.get('text_rendered') or ''}</p>" for l in s.get("lines") or []]
            media = s.get("media") or {}
            if media.get("type") == "image":
                parts += [f'<img src="{m.get("standard") or m.get("medium")}">' for m in media.get("data") or []
                          if m.get("standard") or m.get("medium")]
        parts.append(g.get("conclusion_rendered") or "")
        return write_html(self.net, f, c, "\n".join(parts), g["url"], 150)


class Wikibooks:
    name, langs, fields = "wikibooks", ("en", "ko", "ja"), None

    def __init__(self, net, cfg, db):
        self.net = net

    def find(self, t):
        api = f"https://{t['lang']}.wikibooks.org"
        d = self.net.json(api + "/w/api.php", {
            "action": "query", "list": "search", "srsearch": t["query"].replace("+", " "), "srlimit": 10,
            "sroffset": t["offset"], "format": "json"})
        out = [{"key": api + "/wiki/" + up.quote(x["title"].replace(" ", "_")), "api": api, "id": x["pageid"],
                "title": x["title"], "license": "CC BY-SA 4.0"}
               for x in d.get("query", {}).get("search", []) if x.get("wordcount", 0) >= 100]
        return out, d.get("continue", {}).get("sroffset")

    def fetch(self, c, f):
        d = self.net.json(c["api"] + "/w/api.php", {
            "action": "parse", "pageid": c["id"], "prop": "text", "format": "json", "formatversion": 2})
        if "parse" not in d:
            raise Skip("문서 없음")
        return write_html(self.net, f, c, d["parse"]["text"], c["key"])


class Site:
    """sources.txt 에 적은 사이트를 안에서만 돌아다니며 수집."""
    name, langs, fields = "site", (), None

    def __init__(self, net, cfg, db):
        self.net, self.db = net, db

    def find(self, t):
        if not self.db.one("SELECT 1 FROM pages WHERE task=?", t["id"]):
            self.db.run("INSERT OR IGNORE INTO pages(url,task,depth) VALUES(?,?,0)", clean_url(t["query"]), t["id"])
        rows = self.db.all("SELECT url, depth FROM pages WHERE task=? AND done=0 ORDER BY depth, rowid LIMIT 10",
                           t["id"])
        out = [{"key": u, "title": up.unquote(u.rstrip("/").rsplit("/", 1)[-1]), "license": "",
                "task": t["id"], "depth": d} for u, d in rows]
        return out, t["offset"] + len(rows) if rows else None

    def fetch(self, c, f):
        ext, text, links = fetch_page(self.net, c, f)
        host = up.urlsplit(c["key"]).netloc.removeprefix("www.")
        n = self.db.one("SELECT COUNT(*) FROM pages WHERE task=?", c["task"])[0]
        for link in links:
            if n >= SITE_PAGES or c["depth"] >= 6:
                break
            p = up.urlsplit(link)
            if p.scheme not in ("http", "https") or p.netloc.lower().removeprefix("www.") != host:
                continue
            e = os.path.splitext(p.path)[1].lower()
            if e in DOC_EXT or e in ("", ".html", ".htm", ".php", ".asp", ".aspx", ".jsp"):
                n += self.db.run("INSERT OR IGNORE INTO pages(url,task,depth) VALUES(?,?,?)",
                                 clean_url(link), c["task"], c["depth"] + 1)
        return ext, text

    def finished(self, c):
        self.db.run("UPDATE pages SET done=1 WHERE url=?", c["key"])


def write_html(net, f, c, body, base, images=40):
    page = Page(base)
    page.feed(body)
    doc = embed_images(net, body, base, images)
    f.write((f'<!doctype html><meta charset="utf-8"><title>{html.escape(c["title"])}</title>'
             f'<p>출처: {html.escape(c["key"])} / {html.escape(c["license"])}</p>\n{doc}').encode("utf-8", "replace"))
    return ".html", " ".join(page.text)


def fetch_page(net, c, f):
    """웹 문서나 파일 하나를 저장. (확장자, 본문, 링크들)"""
    if not net.allowed(c["key"]):
        raise Skip("사이트가 수집을 금지함")
    ext = os.path.splitext(up.urlsplit(c["key"]).path)[1].lower()
    if ext in DOC_EXT:
        ctype = net.get(c["key"], limit=MAX_FILE, to=f)[1]
        if "text/html" in ctype:
            raise Skip("파일이 아니라 안내 페이지")
        return ext, None, []
    body, ctype, final = net.get(c["key"])
    if "application/pdf" in ctype:
        f.write(body)
        return ".pdf", None, []
    if "html" not in ctype:
        raise Skip("문서가 아님")
    text = decode(body, ctype)
    page = Page(final)
    page.feed(text)
    c["title"] = page.title.strip() or c["title"]
    plain = " ".join(page.text)
    if len(plain) < 300:
        return None, plain, page.links          # 목록 페이지: 링크만 이용
    write_html(net, f, c, text, final)
    return ".html", plain, page.links


# ---------------------------------------------------------------- 수집기 본체

class Collector:
    def __init__(self, cfg, fields, sources, db, delay=2.0, per_field=0, adapters=None):
        self.cfg, self.fields, self.db, self.per_field = cfg, fields, db, per_field
        self.net = Net(db, delay)
        self.stop, self.busy, self.pick, self.save_lock = threading.Event(), set(), threading.Lock(), threading.Lock()
        self.defer, self.state = {}, {}
        classes = adapters or [Archive, IFixit, Wikibooks, Site]
        self.adapters = [a(self.net, cfg, db) for a in classes]
        self.harvester = None
        if cfg.get("naver_id") and not adapters:
            self.harvester = naver.Harvester(self.net, cfg, fields, clean_url, trial=80 if per_field else 0)
            self.adapters.append(naver.Naver(self.harvester, fetch_page))
            for num, words in cfg.get("details", {}).items():
                for w in words:
                    self.add_task(num, "naver", "ko", w, w, 0)
        for a in self.adapters:
            for num, fd in fields.items():
                if a.fields and num not in a.fields:
                    continue
                for term in fd["terms"]:
                    for lang in a.langs:
                        self.add_task(num, a.name, lang, term["ko"], term[lang], 0)
        for num, url in sources:
            self.add_task(num, "site", "", "사이트", url, 0)
        self.bands = [{} for _ in range(4)]
        for key, sh in db.all("SELECT key, simhash FROM items WHERE simhash IS NOT NULL AND status='saved'"):
            self._index(int(sh), key)

    def add_task(self, field, adapter, lang, term, query, level):
        self.db.run("INSERT OR IGNORE INTO tasks(field,adapter,lang,term,query,level) VALUES(?,?,?,?,?,?)",
                    field, adapter, lang, term, query, level)

    # 비슷한 글 찾기
    def _index(self, sh, key):
        for i in range(4):
            self.bands[i].setdefault(sh >> (16 * i) & 0xFFFF, []).append((sh, key))

    def _similar(self, sh):
        for i in range(4):
            for other, key in self.bands[i].get(sh >> (16 * i) & 0xFFFF, ()):
                if (sh ^ other).bit_count() <= 3:
                    return key
        return None

    def storage(self):
        full = False
        for root in self.cfg["roots"]:
            try:
                if os.path.isdir(root):
                    if shutil.disk_usage(root).free > self.cfg["min_free_gb"] * GB:
                        return root
                    full = True
            except OSError:
                pass
        raise NoStorage(full)

    def next_task(self, adapter):
        """자료가 가장 적은 분야의 일을 먼저 고름."""
        with self.pick:
            counts = self.db.counts()
            rows = self.db.all("SELECT id,field,lang,term,query,level,offset,seen,new,total FROM tasks "
                               "WHERE adapter=? AND state='open' ORDER BY level, offset, id", adapter)
            best, waiting = None, False
            for r in rows:
                if self.per_field and counts.get(r[1], 0) >= self.per_field:
                    continue
                if r[0] in self.busy or self.defer.get(r[0], 0) > time.time():
                    waiting = True
                    continue
                if best is None or counts.get(r[1], 0) < counts.get(best[1], 0):
                    best = r
            if best is None:
                return None, waiting
            self.busy.add(best[0])
            return dict(zip(("id", "field", "lang", "term", "query", "level", "offset", "seen", "new", "total"),
                            best)), True

    def take(self, adapter, t, c):
        """후보 하나를 처리. 새로 저장했으면 True."""
        key = c["key"]
        old = self.db.one("SELECT status, tries FROM items WHERE key=?", key)
        if old and old[0] != "retry":
            self.db.run("INSERT OR IGNORE INTO tags VALUES(?,?,?)", key, t["field"], t["term"])
            return False
        self.storage()
        self.db.run("INSERT OR IGNORE INTO items(key,field,term,title,source,lang,license,page,status) "
                    "VALUES(?,?,?,?,?,?,?,?,'retry')", key, t["field"], t["term"], c["title"], adapter.name,
                    t["lang"], c["license"], key)
        self.db.run("INSERT OR IGNORE INTO tags VALUES(?,?,?)", key, t["field"], t["term"])
        fd, tmp = tempfile.mkstemp(prefix="skill_")
        try:
            with os.fdopen(fd, "wb") as f:
                ext, text = adapter.fetch(c, f)
            if ext is None:
                return self.mark(key, "list")
            size = os.path.getsize(tmp)
            if size < 200:
                return self.mark(key, "empty")
            with open(tmp, "rb") as f:
                sha = hashlib.file_digest(f, "sha256").hexdigest()
            sh = simhash(text) if text else None
            with self.save_lock:                    # 중복 확인과 저장을 한 묶음으로
                same = self.db.one("SELECT key FROM items WHERE sha=? AND status='saved'", sha)
                if same:
                    return self.mark(key, "duplicate", same[0])
                near = self._similar(sh) if sh is not None else None
                if near:
                    return self.mark(key, "similar", near)
                root = self.storage()
                fdname = f"{t['field']}_{self.fields[t['field']]['name']}"
                folder = os.path.join(root, FOLDER, fdname, safe_name(t["term"], "", "")[:-9])
                try:
                    os.makedirs(folder, exist_ok=True)
                    path = os.path.join(folder, safe_name(c["title"], key, ext))
                    shutil.copyfile(tmp, path + ".part")
                    os.replace(path + ".part", path)
                except OSError as e:
                    self.state["저장 오류"] = str(e)
                    raise NoStorage(False)
                self.db.run("UPDATE items SET title=?, path=?, bytes=?, sha=?, simhash=?, status='saved', saved=? "
                            "WHERE key=?", c["title"], path, size, sha, None if sh is None else str(sh),
                            time.strftime("%Y-%m-%d %H:%M:%S"), key)
                if sh is not None:
                    self._index(sh, key)
            return True
        except Skip as e:
            return self.mark(key, "skipped", str(e))
        except ConnectionError as e:
            self.db.run("UPDATE items SET tries=tries+1 WHERE key=?", key)
            if self.db.one("SELECT tries FROM items WHERE key=?", key)[0] >= 3:
                return self.mark(key, "failed", str(e))
            raise
        finally:
            os.unlink(tmp)

    def mark(self, key, status, note=""):
        self.db.run("UPDATE items SET status=?, similar_to=? WHERE key=?", status, note, key)
        return False

    def step(self, adapter, t):
        """검색 한 쪽을 처리하고, 계속할지 넓힐지 끝낼지 정함."""
        cands, nxt = adapter.find(t)
        for c in cands:
            if self.stop.is_set():
                return
            if self.per_field and self.db.counts().get(t["field"], 0) >= self.per_field:
                return
            new = self.take(adapter, t, c)
            if hasattr(adapter, "finished"):
                adapter.finished(c)
            t["seen"] += 1
            t["new"] += new
            t["total"] += new
        done = nxt is None
        if t["seen"] >= WINDOW and adapter.name not in ("site", "naver"):
            done = done or t["new"] < MIN_NEW
            t["seen"] = t["new"] = 0
        self.db.run("UPDATE tasks SET offset=?, seen=?, new=?, total=?, state=? WHERE id=?",
                    nxt or t["offset"], t["seen"], t["new"], t["total"], "done" if done else "open", t["id"])
        if done and adapter.name not in ("site", "naver"):
            self.widen(adapter, t)

    def widen(self, adapter, t):
        """검색어가 바닥나면 멈추지 않고 말을 덧붙여 하나씩 넓힘."""
        words = WIDEN[t["lang"]]
        if t["level"] >= len(words):
            return
        tail = self.db.all("SELECT total FROM tasks WHERE adapter=? AND field=? AND lang=? AND term=? AND level>0 "
                           "AND state='done' ORDER BY level DESC LIMIT ?",
                           adapter.name, t["field"], t["lang"], t["term"], DRY_LIMIT)
        if len(tail) == DRY_LIMIT and not any(x[0] for x in tail):
            return
        base = t["query"].split("+")[0]
        self.add_task(t["field"], adapter.name, t["lang"], t["term"], f"{base}+{words[t['level']]}", t["level"] + 1)

    def worker(self, adapter, label):
        while not self.stop.is_set():
            t, more = self.next_task(adapter.name)
            if t is None:
                if not more:
                    self.state[label] = "이 출처는 끝까지 확인함"
                    return
                self.stop.wait(2)
                continue
            self.state[label] = f"{t['field']} {self.fields[t['field']]['name']} / {t['query'][:40]}"
            try:
                self.step(adapter, t)
            except Resting as e:
                self.state[label] = f"{e} 쉬는 중"
                row = self.db.one("SELECT strikes, until FROM hosts WHERE host=?", str(e))
                if row and row[0] >= STRIKES and self.is_home(adapter, t, str(e)):
                    self.db.run("UPDATE tasks SET state='blocked' WHERE id=?", t["id"])
                else:
                    self.defer[t["id"]] = min(row[1] if row else 0, time.time() + 600)
                    if self.is_home(adapter, t, str(e)) and adapter.name != "site":
                        self.stop.wait(max(1, min(60, (row[1] if row else 0) - time.time())))
            except Offline:
                self.state[label] = "인터넷 연결 기다리는 중"
                self.stop.wait(60)
                self.net.unreachable.clear()
            except NoStorage as e:
                self.state[label] = str(e)
                if e.full:
                    self.state["저장소"] = "공간이 부족해 멈춤. config.json 의 roots 에 다른 폴더를 추가하세요."
                    self.stop.set()
                else:
                    self.stop.wait(60)
            except ConnectionError:
                self.defer[t["id"]] = time.time() + 30
            except Skip:
                self.db.run("UPDATE tasks SET state='done' WHERE id=?", t["id"])
            except Exception as e:                  # 한 자료의 오류로 전체가 멈추지 않게 함
                self.state["최근 오류"] = f"{adapter.name}: {type(e).__name__}: {e}"
                self.defer[t["id"]] = time.time() + 3600
            finally:
                with self.pick:
                    self.busy.discard(t["id"])

    @staticmethod
    def is_home(adapter, t, host):
        """쉬는 곳이 그림 서버 등이 아니라 출처 자체인지."""
        if adapter.name == "site":
            return up.urlsplit(t["query"]).netloc.lower() == host
        return {"archive": "archive.org", "ifixit": "www.ifixit.com", "wikibooks": f"{t['lang']}.wikibooks.org"}.get(adapter.name) == host

    def run(self, minutes=0, quiet=False):
        self.storage()
        threads = []
        for a in self.adapters:
            for i in range({"site": 4, "archive": 2, "naver": 6}.get(a.name, 1)):
                label = f"{a.name}{i + 1 if a.name in ('site', 'archive', 'naver') else ''}"
                threads.append(threading.Thread(target=self.worker, args=(a, label), daemon=True))
        if self.harvester:
            threads.append(threading.Thread(target=naver.harvest_loop, daemon=True, args=(
                self.harvester, self.stop, self.state, (Resting, Offline, ConnectionError, Skip))))
        for th in threads:
            th.start()
        start = shown = exported = time.time()
        try:
            stopping = 0
            while any(th.is_alive() for th in threads):
                time.sleep(0.2)
                now = time.time()
                if self.stop.is_set():
                    stopping = stopping or now
                    if now - stopping > 20:         # 큰 파일은 다음 실행 때 다시 받음
                        break
                if minutes and now - start > minutes * 60:
                    self.stop.set()
                if not quiet and now - shown > 30:
                    shown = now
                    self.show()
                if now - exported > 1800:
                    exported = now
                    self.export()
        except KeyboardInterrupt:
            print("\n멈추는 중입니다. 받던 자료를 마무리합니다...")
            self.stop.set()
            for th in threads:
                th.join(5)
        self.export()

    def show(self):
        n, b = self.db.one("SELECT COUNT(*), COALESCE(SUM(bytes),0) FROM items WHERE status='saved'")
        dup = self.db.one("SELECT COUNT(*) FROM items WHERE status IN ('duplicate','similar')")[0]
        print(f"\n[{time.strftime('%m-%d %H:%M:%S')}] 저장 {n:,}개 ({b / GB:.2f}GB), 중복 제외 {dup:,}개")
        for k, v in sorted(self.state.items()):
            print(f"   {k}: {v}")

    def export(self):
        """자료목록.csv 와 진행 기록을 저장 위치에 남김."""
        try:
            base = os.path.join(self.storage(), FOLDER)
            os.makedirs(base, exist_ok=True)
            tags = {}
            for key, num in self.db.all("SELECT DISTINCT key, field FROM tags ORDER BY field"):
                tags.setdefault(key, []).append(self.fields.get(num, {}).get("name", num))
            tmp = os.path.join(base, "자료목록.tmp")
            with open(tmp, "w", newline="", encoding="utf-8-sig") as f:
                w = csv.writer(f)
                w.writerow(["제목", "분야", "세부 항목", "관련 분야", "언어", "출처", "주소", "이용 조건",
                            "크기(MB)", "저장일", "파일 위치"])
                for r in self.db.all("SELECT key,title,field,term,lang,source,license,bytes,saved,path FROM items "
                                     "WHERE status='saved' ORDER BY field, term, title"):
                    row = [r[1], self.fields.get(r[2], {}).get("name", r[2]), r[3], ", ".join(tags.get(r[0], [])),
                           r[4], r[5], r[0], r[6], round(r[7] / 1024 ** 2, 2), r[8], r[9]]
                    # 엑셀이 제목을 수식으로 실행하지 않게 함
                    w.writerow(["'" + x if isinstance(x, str) and x[:1] in ("=", "+", "-", "@") else x for x in row])
            os.replace(tmp, os.path.join(base, "자료목록.csv"))
            local = os.path.join(tempfile.gettempdir(), f"skill_state_{os.getpid()}.db")
            with self.db.lock:
                b = sqlite3.connect(local)
                self.db.c.backup(b)
                b.close()
            shutil.copyfile(local, os.path.join(base, "진행기록_백업.db"))
            os.unlink(local)
        except (OSError, NoStorage) as e:
            self.state["목록 저장"] = f"이번에는 못 함 ({e}). 엑셀로 열려 있으면 닫아 주세요."


def report(db, fields):
    c = db.counts()
    size = dict(db.all("SELECT field, SUM(bytes) FROM items WHERE status='saved' GROUP BY field"))
    print("\n분야별 저장 현황")
    for num, fd in fields.items():
        print(f"  {num} {fd['name']}: {c.get(num, 0):,}개, {(size.get(num) or 0) / GB:.2f}GB")
    print("\n처리 결과:", ", ".join(f"{s} {n:,}" for s, n in db.all("SELECT status, COUNT(*) FROM items GROUP BY status")))
    print("쉬거나 제외된 곳:", ", ".join(h for h, in db.all(
        "SELECT host FROM hosts WHERE until>? OR strikes>=?", time.time(), STRIKES)) or "없음")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--trial", action="store_true")
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--minutes", type=float, default=0)
    ap.add_argument("--data", default=HERE, help="설정과 진행 기록을 둘 폴더")
    a = ap.parse_args()
    if sys.version_info < (3, 11):
        sys.exit("파이썬 3.11 이상이 필요합니다. https://www.python.org/downloads/")
    fields = load_fields(os.path.join(HERE, "fields.txt"))
    dbpath = os.path.join(a.data, "progress.db")
    if a.status:
        return report(DB(dbpath), fields)
    one = socket.socket()
    try:
        one.bind(("127.0.0.1", 47391))
    except OSError:
        sys.exit("수집기가 이미 실행 중입니다.")
    cfg = setup_config(os.path.join(a.data, "config.json"))
    cfg["data"] = a.data
    cfg["details"] = load_details(os.path.join(HERE, "details.txt"))
    cfg["communities"] = load_communities(os.path.join(HERE, "communities.txt"))
    cfg["naver_id"] = cfg.get("naver_id") or os.environ.get("NAVER_CLIENT_ID", "")
    cfg["naver_secret"] = cfg.get("naver_secret") or os.environ.get("NAVER_CLIENT_SECRET", "")
    if not cfg["naver_id"]:
        print("네이버 검색 키가 없어 한국어 자료는 거의 모으지 못합니다. README 를 참고하세요.")
    if os.name == "nt":                             # 실행 중에는 PC가 저절로 잠들지 않게 함
        import ctypes
        ctypes.windll.kernel32.SetThreadExecutionState(0x80000001)
    db = DB(dbpath)
    c = Collector(cfg, fields, load_sources(os.path.join(HERE, "sources.txt")), db,
                  per_field=10 if a.trial else 0)
    print("수집을 시작합니다. 멈추려면 Ctrl+C. 다시 켜면 이어서 진행합니다.")
    try:
        c.run(a.minutes)
    except NoStorage as e:
        sys.exit(f"{e}. NAS 연결과 config.json 을 확인하세요.")
    c.show()
    report(db, fields)


if __name__ == "__main__":
    main()
