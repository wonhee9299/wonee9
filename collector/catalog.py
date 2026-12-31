"""네이버 말고 다른 출처의 책·제작기 목록을 모음. 결과는 catalog.db (본문은 나중에 받음)."""
import csv
import io
import os
import re
import sqlite3
import sys
import tempfile
import threading
import time
import urllib.parse as up

import collector as c
import youtube

SOURCES = ("archive", "gutenberg", "instructables")     # loc 는 엉뚱한 시집이 많고 자주 막혀 뺌


class Catalog:
    def __init__(self, data, fields):
        self.lock = threading.RLock()
        self.c = sqlite3.connect(os.path.join(data, "catalog.db"), check_same_thread=False, timeout=60)
        self.c.executescript("""
        CREATE TABLE IF NOT EXISTS entries(url TEXT PRIMARY KEY, field TEXT, term TEXT, source TEXT, title TEXT,
          lang TEXT, date TEXT, license TEXT, done INT DEFAULT 0);
        CREATE TABLE IF NOT EXISTS finished(job TEXT PRIMARY KEY, at TEXT);
        """)
        self.c.execute("DELETE FROM entries WHERE source='loc'")
        self.c.commit()
        self.terms = [(n, t) for n, f in fields.items() for t in f["terms"]]
        self.match = [(n, t["ko"], [re.compile(r"\b" + re.escape(stem(w)) + r"(ing|ings|er|ers|ed|e|s|es)?\b") for w in t["en"].lower().split()])
                      for n, t in self.terms]
        self.net = c.Net(c.DB(os.path.join(tempfile.mkdtemp(), "net.db")), 1.0)

    def add(self, rows):
        with self.lock:
            self.c.executemany("INSERT OR IGNORE INTO entries(url,field,term,source,title,lang,date,license) "
                               "VALUES(?,?,?,?,?,?,?,?)", rows)
            self.c.commit()

    def is_done(self, job):
        with self.lock:
            return self.c.execute("SELECT 1 FROM finished WHERE job=?", (job,)).fetchone()

    def finish(self, job):
        with self.lock:
            self.c.execute("INSERT OR REPLACE INTO finished VALUES(?,?)", (job, time.strftime("%Y-%m-%d")))
            self.c.commit()

    def classify(self, text):
        text = text.lower()
        return next(((n, ko) for n, ko, ws in self.match if all(w.search(text) for w in ws)), None)

    # 각 출처: (일 이름, 실행할 함수) 목록
    def jobs(self, source):
        if source in ("archive", "loc"):
            langs = ("en", "ja") if source == "archive" else ("en",)
            fn = getattr(self, source)
            jobs = [(f"{source}/{n}/{t[l]}", lambda n=n, t=t, l=l: fn(n, t, l)) for l in langs for n, t in self.terms]
            if source == "archive":
                jobs += [(f"archive/{n}/{w}", lambda n=n, w=w: fn(n, {"ko": w, "x": w}, "x"))
                         for n, ws in world_terms() for w in ws]
            return jobs
        if source == "gutenberg":
            return [("gutenberg", self.gutenberg)]
        xml = self.net.get("https://www.instructables.com/sitemap.xml")[0].decode()
        maps = re.findall(r"<loc>([^<]+/projects-[^<]+)", xml)
        return [("instructables/" + m.rsplit("/", 1)[1], lambda m=m: self.instructables(m)) for m in reversed(maps)]

    def archive(self, n, t, lang):
        words = t[lang].split()
        both = lambda w: f'(title:"{w}" OR subject:"{w}")'
        for q in dict.fromkeys([both(t[lang]), " AND ".join(both(w) for w in words)]):
            page, total = 1, 0
            while page <= 5:
                d = self.net.json("https://archive.org/advancedsearch.php", {
                    "q": q + " AND mediatype:texts AND NOT access-restricted-item:true AND NOT collection:usfederalcourts"
                             " AND (date:[* TO 1930-12-31] OR licenseurl:*)",
                    "fl[]": ["identifier", "title", "licenseurl", "date", "language"], "rows": 100, "page": page,
                    "output": "json"})
                r = d.get("response") or {}
                docs, total = r.get("docs", []), r.get("numFound", 0)
                one = lambda v: v[0] if isinstance(v, list) else str(v or "")
                self.add([("https://archive.org/details/" + x["identifier"], n, t["ko"], "archive", one(x.get("title")),
                           one(x.get("language")), one(x.get("date"))[:10], one(x.get("licenseurl"))) for x in docs])
                if page * 100 >= total or not docs:
                    break
                page += 1
            if total:
                break

    def loc(self, n, t, lang):
        d = self.net.json("https://www.loc.gov/books/", {"q": t[lang], "fa": "online-format:pdf", "fo": "json", "c": 100},
                          delay=6)                  # 이 도서관은 분당 요청 수가 적음
        words = [stem(w) for w in t[lang].lower().split()]
        rows = []
        for x in d.get("results", []):
            text = (x.get("title", "") + " " + " ".join(x.get("subject") or [])).lower()
            if any(w in text for w in words):       # 본문에 낱말만 스친 책은 뺌
                rows.append((x["id"].replace("http:", "https:"), n, t["ko"], "loc", x["title"], "en",
                             str(x.get("date", "")), ""))
        self.add(rows)

    def gutenberg(self):
        body = self.net.get("https://www.gutenberg.org/cache/epub/feeds/pg_catalog.csv", limit=100 * 1024 ** 2)[0]
        rows = []
        for x in csv.DictReader(io.StringIO(body.decode("utf-8", "replace"))):
            if x["Type"] != "Text" or re.search(r"\bfiction\b", x["Subjects"], re.I):
                continue
            hit = self.classify(x["Title"] + " ; " + x["Subjects"])
            if hit:
                rows.append((f"https://www.gutenberg.org/ebooks/{x['Text#']}", *hit, "gutenberg",
                             " ".join(x["Title"].split()), x["Language"], x["Issued"], "public domain (US)"))
        self.add(rows)

    def instructables(self, url):
        xml = self.net.get(url, limit=100 * 1024 ** 2)[0].decode("utf-8", "replace")
        rows = []
        for u in re.findall(r"<loc>([^<]+)", xml):
            title = up.unquote(up.urlsplit(u).path.strip("/")).replace("-", " ")
            hit = self.classify(title) or ("05", "생활 DIY")
            rows.append((u, *hit, "instructables", title, "", url[-11:-4], ""))
        self.add(rows)

    def run(self, source, end, log):
        fails = 0
        try:
            jobs = self.jobs(source)
        except Exception as e:
            log[source] = f"시작 못 함: {e}"
            return
        for job, fn in jobs:
            if self.is_done(job):
                continue
            if time.time() > end or fails >= 5:
                log[source] = "시간이 되어 다음에 이어서" if fails < 5 else f"계속 실패해 멈춤: {log.get(source)}"
                return
            try:
                fn()
                self.finish(job)
                fails = 0
            except Exception as e:
                fails += 1
                log[source] = f"{job}: {type(e).__name__}: {e}"
                time.sleep(3)
        log[source] = "끝까지 확인"


def world_terms():
    for line in c.read_lines(os.path.join(c.HERE, "terms_world.txt")):
        if line.startswith("["):
            yield line[1:3], [w.strip() for part in line[5:].split("|") for w in part.split(":", 1)[1].split(",")]


def stem(w):
    """sewing, dyeing 처럼 활용형도 함께 찾도록 끝을 조금 뗌."""
    return re.sub(r"(ing|s)$", "", w) if len(w) > 5 and w != "lettering" else w      # letter = 편지


def links_file():
    """읽기용 주소 파일. 네이버 작업이 원본을 쓰는 동안에는 시작 전에 떠 둔 사본을 읽음."""
    data = os.environ.get("DATA_DIR", c.HERE)
    copy = os.path.join(data, "links_copy.db")
    return copy if os.path.exists(copy) else os.path.join(data, "naver_links.db")


def video_words():
    """유튜브 검색어: 세부 기술 이름, 분야 기본 말, 네이버 수집에서 스스로 배운 말."""
    words = {f: list(ws) for f, ws in c.load_details(os.path.join(c.HERE, "details.txt")).items()}
    for f, v in c.load_fields(os.path.join(c.HERE, "fields.txt")).items():
        words.setdefault(f, []).extend(t["ko"] for t in v["terms"])
    path = links_file()
    if os.path.exists(path):
        db = sqlite3.connect(path, timeout=60)
        try:
            for phrase, f in db.execute("SELECT phrase, field FROM learned"):
                words.setdefault(f, []).append(phrase)
        except sqlite3.OperationalError as e:
            if "no such table" not in str(e):   # 아직 배운 말이 없을 때만 넘어감
                raise
        db.close()
    return words


def main(minutes, limit=0):
    data = os.environ.get("DATA_DIR", c.HERE)
    cat = Catalog(data, c.load_fields(os.path.join(c.HERE, "fields.txt")))
    if limit:
        cat.terms = cat.terms[::max(1, len(cat.terms) // limit)]
        real = cat.jobs
        cat.jobs = lambda s: real(s)[:limit]
    log, end = {}, time.time() + minutes * 60
    ts = [threading.Thread(target=cat.run, args=(s, end, log)) for s in SOURCES]
    ts.append(threading.Thread(target=youtube.run, args=(
        cat, video_words(), end, log, time.time)))
    [t.start() for t in ts]
    [t.join() for t in ts]
    for s in (*SOURCES, "youtube"):
        n = cat.c.execute("SELECT COUNT(*) FROM entries WHERE source=? AND done<>2", (s,)).fetchone()[0]
        print(f"{s}: {n:,}개, {log[s]}")
    cat.c.close()


if __name__ == "__main__":
    main(float(sys.argv[1]), int(sys.argv[2]) if len(sys.argv) > 2 else 0)
