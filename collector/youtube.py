"""유튜브 공식 API로 영상 주소와 제목을 모음 (영상 파일은 받지 않음). 열쇠 YOUTUBE_API_KEY 가 있을 때만 동작.

하루 무료 10,000점: 검색 1회 100점(영상 50개), 채널 목록 1쪽 1점(영상 50개).
검색으로 좋은 채널을 찾고, 남은 점수로 그 채널의 영상을 끝까지 훑음."""
import os
import re

API = "https://www.googleapis.com/youtube/v3/"
SEARCHES, PAGES = 80, 1500
MIN_ON_TOPIC = 0.2      # 제목 가운데 그 분야 말이 든 비율. 뉴스 채널은 0.08, 전문 채널은 0.4~0.99 였음
COMMON = set("방법 기본 순서 자세 연습 사용 만들기 제작 교체 설치 수리 관리 종류 기초 기술 작업 세트 과정 안됨 배우기 정리".split())


def judge(cat, details, field, name):
    """영상 100개 이상 모인 채널이 그 분야 채널인지 봄. 아니면 상관없는 영상에 제외 표시(done=2)를 하고 False."""
    words = {w for t in details.get(field, []) for w in re.findall("[가-힣A-Za-z]+", t) if len(w) > 1} - COMMON
    rows = cat.c.execute("SELECT url,title FROM entries WHERE source='youtube' AND field=? AND license=?", (field, name)).fetchall()
    off = [(u,) for u, t in rows if not any(w in t for w in words)]
    if len(rows) < 100 or not words or len(rows) - len(off) >= len(rows) * MIN_ON_TOPIC:
        return True
    cat.c.executemany("UPDATE entries SET done=2 WHERE url=?", off)
    cat.c.commit()
    return False


def run(cat, details, end, log, clock, searches=SEARCHES, pages=PAGES):
    key = os.environ.get("YOUTUBE_API_KEY", "")
    if not key:
        log["youtube"] = "열쇠가 없어 건너뜀"
        return
    cat.c.execute("CREATE TABLE IF NOT EXISTS channels(id TEXT PRIMARY KEY, field TEXT, term TEXT, name TEXT, "
                  "hits INT DEFAULT 1, page TEXT DEFAULT '', done INT DEFAULT 0)")

    def call(path, **q):
        return cat.net.json(API + path, {**q, "key": key, "maxResults": 50, "part": "snippet"}, delay=0.2)

    def save(field, term, videos):
        cat.add([(f"https://www.youtube.com/watch?v={v}", field, term, "youtube", s["title"], "",
                  s.get("publishedAt", "")[:10], s.get("channelTitle", "")) for v, s in videos])

    with cat.lock:
        for cid, field, name in cat.c.execute("SELECT id,field,name FROM channels WHERE hits>=3 AND done<2").fetchall():
            if not judge(cat, details, field, name):
                cat.c.execute("UPDATE channels SET done=2 WHERE id=?", (cid,))
        cat.c.commit()

    # 분야를 번갈아 가며 세부 기술을 하나씩 검색
    longest = max(map(len, details.values()), default=0)
    order = [(f, ws[i]) for i in range(longest) for f, ws in details.items() if i < len(ws)]
    try:
        for field, term in order:
            if searches <= 0 or clock() > end:
                break
            job = f"youtube/{field}/{term}"
            if cat.is_done(job):
                continue
            searches -= 1
            items = call("search", q=term, type="video", relevanceLanguage="ko", regionCode="KR").get("items", [])
            save(field, term, [(x["id"]["videoId"], x["snippet"]) for x in items])
            with cat.lock:
                cat.c.executemany("INSERT INTO channels(id,field,term,name) VALUES(?,?,?,?) "
                                  "ON CONFLICT(id) DO UPDATE SET hits=hits+1",
                                  [(x["snippet"]["channelId"], field, term, x["snippet"]["channelTitle"]) for x in items])
            cat.finish(job)
        while pages > 0 and clock() < end:
            with cat.lock:                          # 여러 번 나온 채널일수록 기술 전문 채널
                row = cat.c.execute("SELECT id,field,term,page,name FROM channels WHERE done=0 AND hits>=3 "
                                    "ORDER BY hits DESC LIMIT 1").fetchone()
            if not row:
                break
            pages -= 1
            cid, field, term, page, name = row
            try:
                d = call("playlistItems", playlistId="UU" + cid[2:], **({"pageToken": page} if page else {}))
            except Exception as e:
                if "HTTP 404" not in str(e):
                    raise
                d = {}
            save(field, term, [(x["snippet"]["resourceId"]["videoId"], x["snippet"]) for x in d.get("items", [])])
            nxt = d.get("nextPageToken", "")
            with cat.lock:
                cat.c.execute("UPDATE channels SET page=?, done=? WHERE id=?", (nxt, 1 if not nxt else 0 if judge(cat, details, field, name) else 2, cid))
                cat.c.commit()
        log["youtube"] = "오늘 몫 완료"
    except Exception as e:
        log["youtube"] = f"멈춤: {type(e).__name__}: {str(e)[:80]}"
