"""실제 인터넷 없이 핵심 규칙을 확인. 실행: python -m unittest test_collector"""
import datetime
import http.server
import os
import shutil
import tempfile
import threading
import time
import unittest
import unittest.mock

import bodies
import catalog
import collector as c
import learn
import naver
import youtube

WORDS = " ".join(f"단어{i}" for i in range(400))
HITS = []
PAGES = {
    "/robots.txt": ("text/plain", "User-agent: *\nDisallow: /secret"),
    "/": ("text/html", '<title>첫 화면</title><a href="/a?utm_source=x">a</a><a href="/a">a</a><a href="/near">n</a>'
          '<a href="/secret/x">s</a><a href="/f1.pdf">1</a><a href="/f2.pdf">2</a><a href="http://other.invalid/">o</a>'),
    "/a": ("text/html", f'<title>글: A/B?</title><script>x()</script><img src="/i.png"><p>{WORDS}</p>'),
    "/near": ("text/html", f"<title>베낀 글</title><p>{WORDS}</p><p>끝</p>"),
    "/i.png": ("image/png", "PNG"),
    "/f1.pdf": ("application/pdf", "%PDF" + "x" * 500),
    "/f2.pdf": ("application/pdf", "%PDF" + "x" * 500),
}


class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        HITS.append(self.path)
        ctype, body = PAGES.get(self.path, (None, ""))
        code = 500 if self.path == "/boom" else 200 if ctype else 404
        body = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", (ctype or "text/plain") + "; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


class Fake:
    """검색 결과를 흉내내는 출처."""
    name, langs, fields = "fake", ("ko",), None
    fresh = staticmethod(lambda n: True)
    pages = 100

    def __init__(self, net, cfg, db):
        self.n = 0

    def find(self, t):
        i = t["offset"]
        return ([{"key": f"http://x/{t['field']}/{t['query']}/{i + k}" if self.fresh(i + k) else "http://x/same",
                  "title": "t", "license": ""} for k in range(10)], i + 10 if i + 10 < self.pages * 10 else None)

    def fetch(self, cand, f):
        f.write((cand["key"] * 50).encode())
        return ".pdf", None


class Test(unittest.TestCase):
    def setUp(self):
        HITS.clear()
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir)
        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)
        self.base = f"http://127.0.0.1:{self.srv.server_port}"
        self.fields = {n: {"name": "분야" + n, "terms": [{"ko": "말" + n, "en": "w", "ja": "j"}]} for n in ("01", "02")}
        self.cfg = {"roots": [self.dir], "min_free_gb": 0}

    def make(self, adapters, sources=(), **k):
        db = c.DB(os.path.join(self.dir, "p.db"))
        self.addCleanup(db.c.close)
        return c.Collector(self.cfg, self.fields, sources, db, delay=0, adapters=adapters, **k)

    def status(self, col):
        return {k.replace(self.base, ""): s for k, s in col.db.all("SELECT key, status FROM items")}

    def test_site_dedup_robots_and_resume(self):
        col = self.make([c.Site], [("01", self.base + "/")])
        col.run(quiet=True)
        s = self.status(col)
        self.assertEqual(s["/a"], "saved")
        self.assertEqual(s["/secret/x"], "skipped")
        self.assertNotIn("/secret/x", HITS)
        self.assertEqual(sorted([s["/f1.pdf"], s["/f2.pdf"]]), ["duplicate", "saved"])
        self.assertEqual(sorted(s.values()).count("similar") + sorted(s.values()).count("saved"), 3)
        path = col.db.one("SELECT path FROM items WHERE key LIKE '%/a'")[0]
        with open(path, encoding="utf-8") as f:
            doc = f.read()
        self.assertIn("data:image/png;base64", doc)
        self.assertNotIn("<script", doc)
        self.assertTrue(os.path.exists(os.path.join(self.dir, c.FOLDER, "자료목록.csv")))
        n = len(HITS)
        self.make([c.Site], [("01", self.base + "/")]).run(quiet=True)
        self.assertEqual(len(HITS), n, "다시 켜도 같은 주소를 다시 열지 않음")

    def test_saturated_query_stops_then_widens(self):
        class Dry(Fake):
            fresh = staticmethod(lambda n: n < 3)
        col = self.make([Dry])
        a, t = col.adapters[0], None
        t, _ = col.next_task("fake")
        for _ in range(5):
            col.step(a, t)
            row = col.db.one("SELECT offset, state FROM tasks WHERE id=?", t["id"])
            t["offset"] = row[0]
        self.assertEqual(row, (50, "done"))
        self.assertEqual(col.db.one("SELECT query FROM tasks WHERE level=1")[0], t["query"] + "+교재")

    def test_dry_widening_ends(self):
        class Empty(Fake):
            def find(self, t):
                return [], None
        col = self.make([Empty])
        col.run(quiet=True)
        self.assertEqual(col.db.one("SELECT MAX(level) FROM tasks")[0], c.DRY_LIMIT)

    def test_fields_balanced(self):
        class Short(Fake):
            pages = 4
        col = self.make([Short], per_field=10)
        col.run(quiet=True)
        self.assertEqual(col.db.counts(), {"01": 10, "02": 10})

    def test_host_rests_then_excluded(self):
        col = self.make([Fake])
        host = self.base[7:]
        for strike in range(1, c.STRIKES + 1):
            for _ in range(c.FAIL_LIMIT - 1):
                with self.assertRaises(ConnectionError):
                    col.net.get(self.base + "/boom")
            with self.assertRaises(c.Resting):
                col.net.get(self.base + "/boom")
            self.assertEqual(col.db.one("SELECT strikes FROM hosts WHERE host=?", host)[0], strike)
            col.db.run("UPDATE hosts SET until=0")
        with self.assertRaises(c.Resting):
            col.net.get(self.base + "/a")

    def test_storage_moves_on_and_never_writes_to_missing_nas(self):
        self.cfg["roots"] = [os.path.join(self.dir, "없는나스"), self.dir]
        col = self.make([Fake])
        self.assertEqual(col.storage(), self.dir)
        self.cfg["roots"].pop()
        with self.assertRaises(c.NoStorage) as e:
            col.storage()
        self.assertFalse(e.exception.full)
        self.cfg.update(roots=[self.dir], min_free_gb=10 ** 9)
        with self.assertRaises(c.NoStorage) as e:
            col.storage()
        self.assertTrue(e.exception.full)

    def test_naver_harvest(self):
        calls = []

        class Net:
            def json(self, url, params, head, delay):
                calls.append((url.rsplit("/", 1)[1], dict(params)))
                s = params["start"]
                return {"total": 250, "items": [
                    {"link": f"https://blog.naver.com/a/{params['query'].encode().hex()}{s + k}", "title": "<b>제</b>목 &amp;",
                     "description": "요약"} for k in range(min(params["display"], 251 - s))]}
        self.cfg.update(naver_id="i", naver_secret="s", data=self.dir)
        h = naver.Harvester(Net(), self.cfg, self.fields, c.clean_url)
        self.addCleanup(h.db.c.close)
        for _ in range(len(naver.KINDS) * 2):
            self.assertEqual(h.step(), 0)
        self.assertEqual(sum(k == "webkr.json" for k, _ in calls), 8, "본문을 받을 수 있는 웹 문서를 먼저")
        web = [(p["query"], p["start"]) for k, p in calls if k == "webkr.json"]
        self.assertEqual(web[:2], [("말01 방법", 1), ("말02 방법", 1)], "모든 분야의 첫 결과부터")
        self.assertEqual(h.db.all("SELECT DISTINCT title FROM links"), [("제목 &",)])
        h.db.add([(f"u{i}", "01", "미장 시공", "blog", x, "", "") for i, x in enumerate(
            ("미장동 아파트 시세", "미장 시공 순서", "우리 동네 이야기"))])
        self.assertEqual(h.db.all("SELECT url, done FROM links WHERE url LIKE 'u%' ORDER BY url"),
                         [("u0", 2), ("u1", 0), ("u2", 3)])
        used = h.db.all("SELECT n FROM calls")[0][0]
        self.assertEqual(used, 10)
        h.db.run("UPDATE calls SET n=?", naver.limits()[0])
        self.assertGreater(h.step(), 0, "하루 몫을 다 쓰면 기다림")
        self.assertEqual(len(calls), 10)
        day = datetime.timedelta(seconds=1)
        self.assertEqual(naver.limits(naver.CUT - day), (20000, 100, 901))
        self.assertEqual(naver.limits(naver.CUT), (4000, 20, 181))
        self.assertEqual(naver.limits(datetime.datetime(2027, 1, 2, tzinfo=naver.KST))[0], 24500)
        self.assertEqual(naver.limits(datetime.datetime(2027, 1, 4, tzinfo=naver.KST))[0], 20000)

    def test_two_workers_never_repeat_a_search(self):
        calls = []

        class Net:
            def json(self, url, params, head, delay):
                time.sleep(0.002)
                calls.append((url, params["query"], params["start"]))
                return {"total": 0, "items": []}
        self.cfg.update(naver_id="i", naver_secret="s", data=self.dir)
        h = naver.Harvester(Net(), self.cfg, self.fields, c.clean_url)
        self.addCleanup(h.db.c.close)

        def work():
            while h.step() is not None:
                pass
        ts = [threading.Thread(target=work) for _ in range(4)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        self.assertEqual(len(calls), len(set(calls)))
        self.assertEqual(len(calls), 2 * len(naver.KINDS) * len(naver.WIDEN))

    def test_removed_search_kind_is_skipped(self):
        class Net:
            def json(self, url, *a, **k):
                if "/doc." in url:
                    raise c.Skip("HTTP 404")
                return {"total": 0, "items": []}
        self.cfg.update(naver_id="i", naver_secret="s", data=self.dir)
        h = naver.Harvester(Net(), self.cfg, self.fields, c.clean_url)
        self.addCleanup(h.db.c.close)
        while h.step() is not None:
            pass
        self.assertEqual(h.used, 2 * len(naver.WIDEN) * (len(naver.KINDS) - 1) + 5)

    def test_naver_blog_body_and_bad_key(self):
        self.cfg.update(naver_id="i", naver_secret="s", data=self.dir)

        class Net:
            def json(self, *a, **k):
                raise c.Skip("HTTP 401")
        h = naver.Harvester(Net(), self.cfg, self.fields, c.clean_url)
        self.addCleanup(h.db.c.close)
        got = []
        a = naver.Naver(h, lambda net, x, f: (got.append(x["key"]) or ".html", "글", []))
        a.fetch({"key": "https://blog.naver.com/some_id/123?x=1", "title": "t", "license": ""}, None)
        self.assertEqual(got, ["https://m.blog.naver.com/some_id/123"])
        state = {}
        naver.harvest_loop(h, threading.Event(), state, (c.Resting, c.Offline, ConnectionError, c.Skip))
        self.assertTrue(h.finished)
        self.assertIn("키가 맞지 않음", state["네이버 한도"])

    def test_youtube_searches_then_walks_good_channels(self):
        log, asked = {}, []
        cat = catalog.Catalog(self.dir, self.fields)
        self.addCleanup(cat.c.close)
        self.addCleanup(cat.net.db.c.close)

        def fake(url, q, delay):
            asked.append((url.rsplit("/", 1)[1], q.get("q") or q.get("playlistId"), q.get("pageToken")))
            if url.endswith("search"):
                return {"items": [{"id": {"videoId": f"{q['q']}{i}"}, "snippet": {
                    "title": "t", "channelId": "UCgood" if i < 3 else "UCrare", "channelTitle": "c"}} for i in range(4)]}
            r = {"items": [{"snippet": {"title": "u", "resourceId": {"videoId": f"up{q.get('pageToken')}"}}}]}
            return r if q.get("pageToken") else {**r, "nextPageToken": "2"}
        cat.net.json = fake
        d = {"01": ["가"], "02": ["나", "다"]}
        youtube.run(cat, d, 1, log, lambda: 0)
        self.assertEqual((asked, log["youtube"]), ([], "열쇠가 없어 건너뜀"))
        os.environ["YOUTUBE_API_KEY"] = "k"
        self.addCleanup(os.environ.pop, "YOUTUBE_API_KEY")
        youtube.run(cat, d, 1, log, lambda: 0, searches=2)
        self.assertEqual(asked, [("search", "가", None), ("search", "나", None),
                                 ("playlistItems", "UUgood", None), ("playlistItems", "UUgood", "2")])
        youtube.run(cat, d, 1, log, lambda: 0, searches=2)
        self.assertEqual(asked[4], ("search", "다", None))
        self.assertEqual(cat.c.execute("SELECT COUNT(*) FROM entries WHERE source='youtube'").fetchone()[0], 14)

    def test_news_channel_is_set_aside(self):
        cat = catalog.Catalog(self.dir, self.fields)
        self.addCleanup(cat.c.close)
        self.addCleanup(cat.net.db.c.close)
        cat.add([(f"u{i}", "05", "주먹장", "youtube", "주먹장 뉴스" if i < 5 else "날씨", "", "", "뉴스") for i in range(100)])
        cat.add([(f"v{i}", "05", "주먹장", "youtube", "주먹장 맞춤" if i < 50 else "일상", "", "", "목수") for i in range(100)])
        self.assertFalse(youtube.judge(cat, {"05": ["주먹장 맞춤"]}, "05", "뉴스"))
        self.assertTrue(youtube.judge(cat, {"05": ["주먹장 맞춤"]}, "05", "목수"))
        self.assertEqual(cat.c.execute("SELECT COUNT(*) FROM entries WHERE done=2").fetchone()[0], 95)

    def test_ai_refusal_is_respected(self):
        def refused(rules):
            rp = c.urllib.robotparser.RobotFileParser()
            rp.parse(rules.splitlines())
            return c.refuses_ai(rules, rp, "https://x.kr/post/1")
        self.assertTrue(refused("User-agent: GPTBot\nDisallow: /\n\nUser-agent: *\nAllow: /"))
        self.assertTrue(refused("# BOT ACCESS FOR THE PURPOSES OF AI TRAINING IS STRICTLY PROHIBITED.\nUser-agent: *\nAllow: /"))
        self.assertFalse(refused("User-agent: GPTBot\nAllow: /\n\nUser-agent: *\nDisallow: /admin"))

    def test_body_text(self):
        title, text, links = bodies.extract("<title>주먹장 맞춤</title><nav>메뉴</nav><p>톱으로 <b>자릅니다</b></p>"
                                     "<ul><li><a href=x>다른 글 보기</a></li></ul><script>x()</script><p>톱으로 자릅니다</p>")
        self.assertEqual((title, text), ("주먹장 맞춤", "톱으로 자릅니다"))
        links = [("/a", "주먹장 맞춤 쉽게 하는 법"), ("https://other.kr/b", "주먹장 맞춤 기초"), ("/c", "회사 소개 페이지"), ("/d#x", "주먹장 맞춤 학원 모집")]
        self.assertEqual(bodies.related(links, "https://x.kr/p", {"주먹": [(["주먹장", "맞춤"], "05", "주먹장 맞춤")]}),
                         [("https://x.kr/a", "05", "주먹장 맞춤", "주먹장 맞춤 쉽게 하는 법")])
        body = "주먹장은 먼저 숫장부를 자르고 다음 순서로 암장부를 5mm 깊이로 파면 됩니다. 톱을 바르게 세워야 합니다.\n" * 12
        self.assertTrue(bodies.useful("주먹장 맞춤", "주먹장 맞춤 하는 법", body))
        self.assertFalse(bodies.useful("주먹장 맞춤", "주먹장 맞춤 강좌", body + "접수일시 수강료 신청자수"))
        self.assertFalse(bodies.useful("옻칠 순서", "옻칠", body))

    def test_whole_site_page(self):
        import sites
        page = ("<title>Box</title><nav><img src=/n.jpg></nav><h2>Cut</h2><p>" + "Cut the board slowly along the marked line with a sharp saw. " * 20 + "</p><img src=/logo.png>"
                "<img src='data:x' data-src=/step1.jpg><p>" + "Then glue both parts and clamp them until the next day. " * 5 + "</p><p>" + "Sand the edges with fine paper and add two coats of oil. " * 3 + "</p>"
                "<h3>Related posts</h3><p>Other things</p>")
        title, blocks, _ = sites.rich(page)
        self.assertEqual([b for b in blocks if b[0] == "\0"], ["\0/step1.jpg"])
        kept = sites.trim(blocks)
        self.assertTrue(sites.good(sites.plain(kept)) and "Related" not in sites.plain(kept) and kept[0] == "\1Cut")
        net = unittest.mock.Mock(get=lambda u, **k: (b"\xff\xd8" + b"x" * 5000, "image/jpeg", u))
        doc, n = sites.document(net, title, "출처: x", kept, "https://x.com/a/")
        self.assertEqual((n, doc.count(b"data:image/jpeg")), (1, 1))
        self.assertLess(doc.index(b"Cut the board"), doc.index(b"data:image"))
        only = sites.re.compile("^/howto")
        self.assertTrue(sites.wanted("https://www.x.com/howto/box", "x.com", only))
        for bad in ("https://y.com/howto/box", "https://x.com/howto/tag/box", "https://x.com/news/1", "https://x.com/howto/a.jpg"):
            self.assertFalse(sites.wanted(bad, "x.com", only), bad)
        rows = sites.load(os.path.join(c.HERE, "sites.txt"))
        self.assertGreater(len(rows), 200)
        self.assertEqual(len({x[1] for x in rows}), len(rows))
        self.assertTrue({x[0] for x in rows} <= set(c.load_fields(os.path.join(c.HERE, "fields.txt"))))

    def test_recipe_keeps_ingredient_names(self):
        import sites
        data = {"@context": "x", "@graph": [{"@type": ["Recipe"], "name": "된장국", "image": ["https://x.com/a.jpg"], "recipeYield": ["2인분"], "totalTime": "PT1H30M",
                "recipeIngredient": ["된장 2큰술", "두부 반 모", "물 500ml"],
                "recipeInstructions": [{"@type": "HowToSection", "name": "끓이기", "itemListElement": [
                    {"@type": "HowToStep", "text": "물에 된장을 &nbsp;풀고 <b>센 불</b>에 끓입니다."}]}, "두부를 넣고 5분 더 끓인 다음 파를 올려 냅니다."]}]}
        title, blocks = sites.recipe("<p>300g 구매</p><script type='application/ld+json'>" + sites.json.dumps(data) + "</script>")
        text = sites.plain(blocks)
        self.assertEqual((title, blocks[0]), ("된장국", "\0https://x.com/a.jpg"))
        for w in ("된장 2큰술", "분량: 2인분", "시간: 1시간 30분", "끓이기", "물에 된장을 풀고 센 불 에 끓입니다.", "파를 올려"):
            self.assertIn(w, text)
        self.assertIsNone(sites.recipe("<script type='application/ld+json'>{broken</script><p>글</p>"))
        self.assertIsNone(sites.recipe("<script type='application/ld+json'>{\"@type\": \"Article\"}</script>"))

    def test_text_inside_forms_and_tables(self):
        import sites
        words = "이 나무는 물이 잘 빠지는 흙에서 자라며 봄에 가지를 잘라 모래에 꽂으면 뿌리가 내립니다. " * 8
        page = f"<title>나무</title><form id=all><div>검색</div><p>{words}</p><table><tr><th>재질</th><th>경도</th></tr><tr><td>S45C</td><td>HB 201</td></tr></table></form>"
        title, blocks, _ = sites.rich(page)
        self.assertIn("S45C | HB 201", blocks)
        self.assertIn(words.strip(), blocks)
        _, blocks, _ = sites.rich(f"<p>{words}</p><p>{words[:60]} 둘째 문단입니다.</p><form><p>댓글을 남겨 주세요</p></form>" + "<p>셋째 문단도 충분히 길게 적어 둔 글입니다.</p>" * 60)
        self.assertNotIn("댓글을 남겨 주세요", sites.plain(blocks))      # 본문이 밖에 있으면 양식은 버림

    def test_addresses_that_go_in_circles(self):
        import sites
        x = "https://a.com/"
        for bad in ("article/community/community/community", "knot/attachment/pic", "wiki/index.php?title=Special:WhatLinksHere/Opal", "list/?C=M;O=D", "pbk15-copy-550-jpg/"):
            self.assertFalse(sites.wanted(x + bad, "a.com", None), bad)
        for fine in ("raw-vs-jpeg", "tools/tools/saw", "wiki/index.php?title=Opal", "2011/1/1/glue"):
            self.assertTrue(sites.wanted(x + fine, "a.com", None), fine)
        sid = "0123456789abcdef0123456789abcdef"
        self.assertEqual(sites.clean(f"{x}index.php?PHPSESSID={sid}&topic=3"), x + "index.php?topic=3")
        self.assertEqual(sites.clean(f"{x}viewtopic.php?t=5&sid={sid}"), x + "viewtopic.php?t=5")

    def test_rejected_pages_are_read_once_more(self):
        import sites
        db = sites.sqlite3.connect(":memory:")
        db.execute("CREATE TABLE pages(url TEXT PRIMARY KEY, site TEXT, rank REAL, status TEXT, sha TEXT) WITHOUT ROWID")
        sid = "?PHPSESSID=0123456789abcdef0123456789abcdef&t="
        rows = [("https://a.com/1", "a.com", "내용 부족", None), ("https://a.com/2", "a.com", "저장", "s"), ("https://langorigami.com/3", "langorigami.com", "내용 부족", None),
                (f"https://b.com/{sid}4", "b.com", None, None), (f"https://b.com/{sid[:-4]}0&t=4", "b.com", None, None), ("https://b.com/x/x/x/", "b.com", None, None)]
        db.executemany("INSERT INTO pages VALUES(?,?,1,?,?)", rows)
        sites.again(db)
        self.assertEqual(sorted(db.execute("SELECT url,status FROM pages").fetchall(), key=str), sorted([
            ("https://a.com/1", None), ("https://a.com/2", "저장"), ("https://langorigami.com/3", "내용 부족"), ("https://b.com/?t=4", None)], key=str))

    def test_numbered_addresses_and_exams(self):
        import sites
        path = os.path.join(self.dir, "s.txt")
        with open(path, "w", encoding="utf-8") as f:
            f.write("21 x.com/v.ps?no={8-10}\n")
        field, site, images, only = sites.load(path)[0]
        urls = sites.numbered(site)
        self.assertEqual(urls, {f"https://x.com/v.ps?no={i}" for i in (8, 9, 10)})
        self.assertTrue(all(sites.wanted(u, site, only) for u in urls))
        self.assertFalse(sites.wanted("https://x.com/v.ps?no=9&clip=2", site, only))
        self.assertEqual([sites.exam(t) for t in ("전기기능사 필기", "한식조리기능사", "9급 공무원 건축기사", "ERP 인사 2급")], ["03", "18", None, None])

    def test_one_site_cannot_fill_the_web_archive(self):
        links = os.path.join(self.dir, "links.db")
        db = bodies.sqlite3.connect(links)
        db.execute("CREATE TABLE links(url TEXT, field TEXT, term TEXT, title TEXT, kind TEXT, done INT)")
        db.executemany("INSERT INTO links VALUES(?,?,?,?,'webkr',0)", [(u, "01", "누수 탐지", "누수 탐지 방법") for u in (
            "https://ads.kr/new", "https://good.kr/1", "https://newbiely.kr/x", "https://www.nongsaro.go.kr/other")])
        db.commit()
        state = bodies.sqlite3.connect(":memory:")
        state.execute("CREATE TABLE pages(url TEXT PRIMARY KEY, field TEXT, term TEXT, status TEXT, size INT, sha TEXT)")
        state.execute("CREATE TABLE found(url TEXT PRIMARY KEY, field TEXT, term TEXT, title TEXT)")
        state.executemany("INSERT INTO pages VALUES(?,'01','x','저장',1,'s')", [(f"https://ads.kr/{i}",) for i in range(bodies.HOST_MAX)])
        with unittest.mock.patch.object(catalog, "links_file", lambda: links):
            self.assertEqual(set(bodies.plan(self.dir, state)), {"good.kr", "www.nongsaro.go.kr"})

    def test_harvest_runs_to_the_end(self):
        import harvest
        env = {"NAVER_CLIENT_ID": "x", "NAVER_CLIENT_SECRET": "x", "DATA_DIR": self.dir}
        with unittest.mock.patch.dict(os.environ, env), unittest.mock.patch.object(naver.Harvester, "step", lambda s: None):
            harvest.main(0.01)
        self.assertFalse(os.path.exists(os.path.join(self.dir, "incomplete")))

    def books(self, rest, broken=0):
        """archive.org 이 첫 요청에 rest 초 쉬라고 하거나 처음 broken 번 접속이 안 될 때의 결과: (저장된 책 수, 끝난 책 수, 걸린 시간)"""
        import texts
        import zipfile
        db = catalog.Catalog(self.dir, c.load_fields(os.path.join(c.HERE, "fields.txt"))).c
        for i in range(4):
            db.execute("INSERT INTO entries(url,field,term,source,title,done) VALUES(?,?,?,?,?,0)",
                       (f"https://archive.org/details/b{i}", "05", "목공", "archive", f"Practical joinery {i}"))
        db.commit()
        asked = []

        def get(net, url, **_):
            asked.append(url)
            if len(asked) == 1 and rest:
                net._fail("archive.org", rest)
            net.check("archive.org")
            if len(asked) <= broken:
                net._fail("archive.org")
                raise ConnectionError("HTTP 500")
            return b"x" * 4000, "", url

        began = time.time()
        with unittest.mock.patch.dict(os.environ, {"DATA_DIR": self.dir}), unittest.mock.patch.object(c.Net, "get", get):
            texts.main(0.1)
        saved = sum(len(zipfile.ZipFile(os.path.join(self.dir, f)).namelist()) for f in os.listdir(self.dir) if f.startswith("books_"))
        return saved, db.execute("SELECT COUNT(*) FROM entries WHERE done=1").fetchone()[0], time.time() - began

    def test_books_wait_for_a_short_rest(self):
        saved, done, _ = self.books(1)
        self.assertEqual((saved, done), (4, 4))

    def test_books_go_on_after_repeated_failures(self):
        import texts
        with unittest.mock.patch.object(texts, "PAUSE", 1), unittest.mock.patch.object(c, "FAIL_LIMIT", 2):
            saved, done, _ = self.books(0, broken=2)
        self.assertEqual(saved, done)
        self.assertGreaterEqual(saved, 3)           # 실패한 책은 다음 날 다시 받음

    def test_books_stop_when_the_rest_is_longer_than_the_run(self):
        saved, done, took = self.books(3600)
        self.assertEqual((saved, done), (0, 0))
        self.assertLess(took, 5)

    def test_learns_only_repeated_on_topic_phrases(self):
        t = [("05", f"항목{i % 3}", f"등대기톱 사용 {i} 도브테일 지그 활용", f"채널{i}") for i in range(8)]
        t += [("30", f"항목{i % 3}", f"육아휴직 급여 {i}", f"채널{i}") for i in range(8)]
        t += [("05", "항목0", f"한쪽 이야기만 {i}", f"채널{i}") for i in range(8)]
        self.assertEqual(learn.learn(t, []), {"05": ["도브테일 지그"]})
        self.assertEqual(learn.learn(t, ["도브테일 지그"]), {})

    def test_field_file(self):
        f = c.load_fields(os.path.join(c.HERE, "fields.txt"))
        self.assertEqual(len(f), 36)
        self.assertTrue(all(len(x["terms"]) >= 6 for x in f.values()))
        d = c.load_details(os.path.join(c.HERE, "details.txt"))
        self.assertEqual(set(d), set(f))
        self.assertGreater(sum(map(len, d.values())), 2000)
        self.assertEqual({n for n, _ in catalog.world_terms()}, set(f))
        self.assertTrue(all(n in f for n, _ in c.load_sources(os.path.join(c.HERE, "sources.txt"))))


if __name__ == "__main__":
    unittest.main()
