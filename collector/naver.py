"""네이버 검색 API가 줄어들기 전에 자료 주소를 최대한 확보하고(Harvester), 본문은 뒤따라 받음(Naver)."""
import datetime
import html
import os
import re
import sqlite3
import threading
import time

KST = datetime.timezone(datetime.timedelta(hours=9))
CUT = datetime.datetime(2027, 1, 25, 16, tzinfo=KST)    # 이때부터 하루 5,000회, 20개씩, 시작 위치 181까지로 축소
KINDS = ["webkr", "blog", "kin", "doc", "cafearticle"]
WIDEN = ["", "방법", "교재", "도면", "초보", "기초", "순서", "실패", "주의사항", "자격증", "실기", "장인", "도구", "재료",
         "수리", "제작 과정", "독학", "강의", "노하우", "원리", "하자"]


def limits(now=None):
    """(하루 호출 수, 한 번에 받을 수, 마지막 시작 위치). 다른 프로젝트 몫으로 20%를 남김."""
    if (now or datetime.datetime.now(KST)) < CUT:
        return 20000, 100, 901
    return 4000, 20, 181


def clean(s):
    return html.unescape(re.sub(r"<.*?>", "", s or ""))


class Links:
    def __init__(self, path):
        self.lock = threading.RLock()
        self.c = sqlite3.connect(path, check_same_thread=False)
        self.c.executescript("""
        CREATE TABLE IF NOT EXISTS links(url TEXT PRIMARY KEY, field TEXT, term TEXT, kind TEXT, title TEXT,
          about TEXT, date TEXT, done INT DEFAULT 0);
        CREATE INDEX IF NOT EXISTS i_links ON links(field, term, done);
        CREATE TABLE IF NOT EXISTS queries(id INTEGER PRIMARY KEY, field TEXT, term TEXT, kind TEXT, query TEXT,
          level INT, start INT DEFAULT 1, rank INT, done INT DEFAULT 0, UNIQUE(field, kind, query));
        CREATE INDEX IF NOT EXISTS i_rank ON queries(done, rank, id);
        CREATE TABLE IF NOT EXISTS calls(day TEXT PRIMARY KEY, n INT);
        """)

    def run(self, sql, *a):
        with self.lock:
            n = self.c.execute(sql, a).rowcount
            self.c.commit()
            return n

    def all(self, sql, *a):
        with self.lock:
            return self.c.execute(sql, a).fetchall()

    def add(self, rows):
        with self.lock:
            before = self.c.total_changes
            self.c.executemany("INSERT OR IGNORE INTO links(url,field,term,kind,title,about,date) "
                               "VALUES(?,?,?,?,?,?,?)", rows)
            self.c.commit()
            return self.c.total_changes - before


class Harvester:
    def __init__(self, net, cfg, fields, clean_url, trial=0):
        self.net, self.clean_url, self.trial, self.used = net, clean_url, trial, 0
        self.head = {"X-Naver-Client-Id": cfg["naver_id"], "X-Naver-Client-Secret": cfg["naver_secret"]}
        self.db = Links(os.path.join(cfg["data"], "naver_links.db"))
        rows = [(num, t["ko"], kind, f"{t['ko']} {w}".strip(), level, level)
                for level, w in enumerate(WIDEN) for kind in KINDS for num, f in fields.items() for t in f["terms"]]
        with self.db.lock:
            self.db.c.executemany("INSERT OR IGNORE INTO queries(field,term,kind,query,level,rank) "
                                  "VALUES(?,?,?,?,?,?)", rows)
            self.db.c.commit()
        self.finished = False
        self.lock, self.busy = threading.Lock(), set()

    def step(self):
        """검색 한 번. 기다려야 하면 그 초를, 아니면 0을, 다 끝났으면 None 을 돌려줌."""
        quota, display, last = limits()
        now = datetime.datetime.now(KST)
        day = now.strftime("%Y-%m-%d")
        with self.lock:                             # 여러 일꾼이 같은 검색을 집지 않게 함
            n = self.db.all("SELECT n FROM calls WHERE day=?", day)
            if n and n[0][0] >= quota:
                tomorrow = (now + datetime.timedelta(days=1)).replace(hour=0, minute=1, second=0)
                return (tomorrow - now).total_seconds()
            if self.trial and self.used >= self.trial:
                self.finished = True
                return None
            # 모든 분야의 앞쪽 결과부터 받고, 점점 뒤쪽과 넓힌 검색어로 이동
            rows = self.db.all("SELECT id,field,term,kind,query,level,start FROM queries WHERE done=0 AND start<=? "
                               "ORDER BY rank, id LIMIT ?", last, len(self.busy) + 1)
            q = next((x for x in rows if x[0] not in self.busy), None)
            if q is None:
                if self.busy:
                    return 1
                self.finished = True
                return None
            self.busy.add(q[0])
            self.used += 1
            self.db.run("INSERT INTO calls VALUES(?,1) ON CONFLICT(day) DO UPDATE SET n=n+1", day)
        qid, field, term, kind, query, level, start = q
        try:
            d = self.net.json(f"https://openapi.naver.com/v1/search/{kind}.json",
                              {"query": query, "display": display, "start": start}, self.head, delay=0.12)
            items = d.get("items", [])
            new = self.db.add([(self.clean_url(x["link"]), field, term, kind, clean(x["title"]),
                                clean(x.get("description")), x.get("postdate", "")) for x in items if x.get("link")])
            nxt = start + display
            done = len(items) < display or nxt > min(d.get("total", 0), last) or new < len(items) * 0.05
            self.db.run("UPDATE queries SET start=?, rank=?, done=? WHERE id=?",
                        nxt, level + (nxt - 1) // 100, done, qid)
        finally:
            with self.lock:
                self.busy.discard(qid)
        return 0

    def counts(self):
        total, left = self.db.all("SELECT COUNT(*), COALESCE(SUM(done=0 AND kind!='cafearticle'),0) FROM links")[0]
        return total, left


class Naver:
    """확보해 둔 주소의 본문을 받음. 카페 글은 로그인이 필요해 제목과 요약만 남김."""
    name, langs, fields = "naver", ("ko",), None

    def __init__(self, harvester, fetch_page):
        self.h, self.net, self.fetch_page = harvester, harvester.net, fetch_page

    def find(self, t):
        rows = self.h.db.all("SELECT url,title FROM links WHERE field=? AND term=? AND done=0 "
                             "AND kind!='cafearticle' LIMIT 10", t["field"], t["term"])
        if not rows and not self.h.finished:
            raise ConnectionError("주소를 기다리는 중")
        return [{"key": u, "title": x, "license": ""} for u, x in rows], t["offset"] + 10 if rows else None

    def fetch(self, c, f):
        m = re.fullmatch(r"https?://blog\.naver\.com/(\w[\w-]*)/(\d+)", c["key"].split("?")[0])
        page = {**c, "key": f"https://m.blog.naver.com/{m[1]}/{m[2]}"} if m else c
        ext, text, _ = self.fetch_page(self.net, page, f)
        c["title"] = page["title"]
        return ext, text

    def finished(self, c):
        self.h.db.run("UPDATE links SET done=1 WHERE url=?", c["key"])


def harvest_loop(h, stop, state, errors):
    """errors = (쉬는 중, 끊김, 연결 오류, 건너뜀) 예외 종류."""
    resting, offline, broken, skip = errors
    while not stop.is_set():
        try:
            wait = h.step()
            total, left = h.counts() if h.used % 20 == 0 or wait else (None, None)
            if total is not None:
                state["네이버 주소 확보"] = f"{total:,}개 (본문 대기 {left:,}개)"
            if wait is None:
                return
            if wait:
                state["네이버 한도"] = "오늘 몫을 다 써서 자정 이후 다시 시작"
                stop.wait(min(wait, 600))
            else:
                state.pop("네이버 한도", None)
        except skip as e:
            if "401" in str(e):
                state["네이버 한도"] = "키가 맞지 않음. config.json 의 naver_id, naver_secret 확인"
                h.finished = True
                return
            stop.wait(5)
        except (resting, offline, broken) as e:
            state["네이버 한도"] = f"잠시 쉬는 중 ({e})"
            stop.wait(60)
