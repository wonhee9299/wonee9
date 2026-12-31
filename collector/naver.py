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
FULL_DAYS = {"2027-01-01", "2027-01-02", "2027-01-03"}   # 뉴스 메일이 쉬는 날은 한도를 거의 다 씀
KINDS = ["blog", "cafearticle", "kin", "webkr", "doc"]
WIDEN = ["방법", "교재", "도면", "초보", "기초", "순서", "실패", "주의사항", "자격증", "실기", "장인", "도구", "재료",
         "수리", "제작 과정", "독학", "강의", "노하우", "원리", "하자", "매뉴얼", "시방서", "NCS 학습모듈", "pdf", ""]     # 아무 말도 안 붙이면 광고가 많아 맨 뒤에 둠
# 제목에 이런 말이 있으면 광고로 보고 주소만 남김
DETAIL_WIDEN = ["", "방법", "실패 원인", "순서", "초보", "노하우", "주의사항", "도구", "강좌", "pdf"]
DETAILS = set()         # 세부 기술 이름. 이름 자체가 기술이라 제목에 있기만 해도 배우는 글로 봄
ADS = re.compile("시세|매매|전세|월세|실거래|분양|고수의|출동|최저가|쇼핑몰|채용|구인|렌탈|견적|가격비교|매입|업체|홈페이지 제작|"
                 "추천업체|상담|섭외|대여|창업|할인|이벤트|품절|판매|공고|입찰|모집|설명회|학원|레슨|원데이|체험|후기|응시자격|연봉|"
                 "구합니다|구해요|일배|지원금|보조금|내일배움|국비지원|국비교육|국민취업|기초수급|실업급여|예약 방법|신청 ?방법|중고샵|"
                 "비용|가격|전시|축제|공연|여행|맛집")
GRADE_VERSION = 3       # 분류 기준을 고치면 1 올릴 것. 이미 모은 주소도 다시 분류함
# 배우는 글에 흔한 말
LEARN = re.compile("방법|하는 ?법|는 ?법|만들기|만드는|순서|과정|기초|초보|입문|강좌|강의|교재|교본|매뉴얼|설명서|도면|도안|패턴|"
                   "원리|이유|원인|실패|실수|주의|요령|노하우|팁|비법|배우|독학|셀프|직접|따라|정리|종류|차이|도구|재료|공구|준비물|"
                   "수리|교체|고치|연습|기술|기법|기능사|실기|가이드|레시피|단계|작업|제작|시공법|관리법|how|diy|pdf", re.I)


def grade(term, title, about):
    """0 = 배우는 글(본문 받음), 3 = 애매함(나중에), 2 = 광고(주소만)."""
    if ADS.search(title):
        return 2
    words = [w for w in term.split() if w not in ("만들기", "방법", "배우기", "기술")]
    flat, wide = title.replace(" ", "").lower(), (title + about).replace(" ", "").lower()
    if term in DETAILS and all(w.lower() in flat for w in words):
        return 0
    if words[0].lower() in flat and all(w.lower() in wide for w in words) and LEARN.search(title):
        return 0
    return 3


def limits(now=None):
    """(하루 호출 수, 한 번에 받을 수, 마지막 시작 위치). 다른 프로젝트 몫으로 20%를 남김."""
    now = now or datetime.datetime.now(KST)
    if now < CUT:
        return 24500 if now.strftime("%Y-%m-%d") in FULL_DAYS else 20000, 100, 901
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
        CREATE INDEX IF NOT EXISTS i_kind ON queries(kind, done, rank, id);
        CREATE TABLE IF NOT EXISTS learned(phrase TEXT PRIMARY KEY, field TEXT, day TEXT);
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
            self.c.executemany("INSERT OR IGNORE INTO links(url,field,term,kind,title,about,date,done) "
                               "VALUES(?,?,?,?,?,?,?,?)", [(*r, grade(r[2], r[4], r[5])) for r in rows])
            self.c.commit()
            return self.c.total_changes - before


class Harvester:
    def __init__(self, net, cfg, fields, clean_url, trial=0):
        self.net, self.clean_url, self.trial, self.used = net, clean_url, trial, 0
        self.head = {"X-Naver-Client-Id": cfg["naver_id"], "X-Naver-Client-Secret": cfg["naver_secret"]}
        self.db = Links(os.path.join(cfg["data"], "naver_links.db"))
        rows = [(num, t["ko"], kind, f"{t['ko']} {w}".strip(), level, level)
                for level, w in enumerate(WIDEN) for kind in KINDS for num, f in fields.items() for t in f["terms"]]
        # 세부 기술의 첫 결과를 가장 먼저(rank -1) 받음
        details = {f: list(ws) for f, ws in cfg.get("details", {}).items()}
        for phrase, field in self.db.all("SELECT phrase, field FROM learned"):     # 스스로 배운 검색어
            details.setdefault(field, []).append(phrase)
        self.known = [w for ws in details.values() for w in ws] + [t["ko"] for f in fields.values() for t in f["terms"]]
        DETAILS.update(w for ws in details.values() for w in ws)
        rows += [(num, w, kind, f"{w} {x}".strip(), level, level or -1) for level, x in enumerate(DETAIL_WIDEN)
                 for kind in KINDS for num, ws in details.items() for w in ws]
        # 유튜브와 커뮤니티: 사이트 이름을 붙이면 그 사이트 글이 주로 나옴
        words = [(num, t["ko"]) for num, f in fields.items() for t in f["terms"]] + \
                [(num, w) for num, ws in details.items() for w in ws]
        rows += [(num, w, "webkr", f"{w} {name}", 1, 0) for name, nums in cfg.get("communities", [])
                 for num, w in words if nums is None or num in nums]
        with self.db.lock:
            self.db.c.executemany("INSERT OR IGNORE INTO queries(field,term,kind,query,level,rank) "
                                  "VALUES(?,?,?,?,?,?)", rows)
            # 검색어 목록이나 순서를 고치면 예전 기록에도 반영
            self.db.c.execute("CREATE TEMP TABLE now(field,term,kind,query,level,rank,PRIMARY KEY(field,kind,query))")
            self.db.c.executemany("INSERT OR IGNORE INTO now VALUES(?,?,?,?,?,?)", rows)
            self.db.c.execute("UPDATE queries SET level=n.level, rank=CASE WHEN start=1 THEN n.rank ELSE n.level+(start-1)/100 END FROM now n "
                              "WHERE n.field=queries.field AND n.kind=queries.kind AND n.query=queries.query")
            self.db.c.execute("UPDATE queries SET done=1 WHERE NOT EXISTS (SELECT 1 FROM now n WHERE "
                              "n.field=queries.field AND n.kind=queries.kind AND n.query=queries.query)")
            if self.db.c.execute("PRAGMA user_version").fetchone()[0] != GRADE_VERSION:
                self.db.c.create_function("grade", 3, grade)
                self.db.c.execute("UPDATE links SET done=grade(term, title, about) WHERE done!=1")
                self.db.c.execute(f"PRAGMA user_version={GRADE_VERSION}")
            self.db.c.commit()
        self.finished = False
        self.lock, self.busy = threading.Lock(), set()
        self.delay, self.slowed, self.missing = 0.15, 0, {}

    def slow_down(self):
        """네이버가 너무 빠르다고 하면 간격을 늘리고 30초 쉼. 계속 막히면 False."""
        with self.lock:
            if time.time() - self.slowed > 30:      # 여러 일꾼이 함께 막혀도 한 번으로 셈
                self.slowed, self.delay = time.time(), self.delay * 1.5
        if self.delay > 2:
            return False
        time.sleep(max(0, self.slowed + 30 - time.time()))
        self.net.db.run("UPDATE hosts SET until=0 WHERE host='openapi.naver.com'")
        return True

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
            # 다섯 번 중 네 번은 본문을 받을 수 있는 웹 문서(webkr) 검색
            q, web = None, "AND kind='webkr' " if self.used % 5 else ""
            for only in dict.fromkeys((web, "")):
                rows = self.db.all("SELECT id,field,term,kind,query,level,start FROM queries WHERE done=0 AND start<=? "
                                   + only + "ORDER BY rank, id LIMIT ?", last, len(self.busy) + 1)
                q = q or next((x for x in rows if x[0] not in self.busy), None)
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
                              {"query": query, "display": display, "start": start}, self.head, delay=self.delay)
            items = d.get("items", [])
            new = self.db.add([(self.clean_url(x["link"]), field, term, kind, clean(x["title"]),
                                clean(x.get("description")), x.get("postdate", "")) for x in items if x.get("link")])
            nxt = start + display
            done = len(items) < display or nxt > min(d.get("total", 0), last) or new < len(items) * 0.05
            self.db.run("UPDATE queries SET start=?, rank=?, done=? WHERE id=?",
                        nxt, level + (nxt - 1) // 100, done, qid)
        except Exception as e:
            if "HTTP 404" not in str(e):
                raise
            self.missing[kind] = self.missing.get(kind, 0) + 1
            if self.missing[kind] == 5:             # 네이버가 없앤 검색 종류는 건너뜀
                self.db.run("UPDATE queries SET done=1 WHERE kind=?", kind)
                print(f"네이버에 '{kind}' 검색이 없어 제외함")
        finally:
            with self.lock:
                self.busy.discard(qid)
        return 0

    def learn(self, more=()):
        """오늘까지 모은 제목에서 새 기술 이름을 배워 둠. 다음 실행부터 검색에 쓰임."""
        import learn
        titles = [(f, t, title, learn.place(u)) for f, t, title, u in
                  self.db.all("SELECT field,term,title,url FROM links WHERE done=0") if t in DETAILS]
        found = learn.learn(titles + list(more), self.known)
        day = datetime.datetime.now(KST).strftime("%Y-%m-%d")
        for f, ws in found.items():
            for w in ws:
                self.db.run("INSERT OR IGNORE INTO learned VALUES(?,?,?)", w, f, day)
        return found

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
