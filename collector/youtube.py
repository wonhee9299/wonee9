"""유튜브 공식 API로 영상 주소와 제목을 모음 (영상 파일은 받지 않음). 열쇠 YOUTUBE_API_KEY 가 있을 때만 동작.

하루 무료 10,000점: 검색 1회 100점(영상 50개), 채널 목록 1쪽 1점(영상 50개).
검색으로 좋은 채널을 찾고, 남은 점수로 그 채널의 영상을 끝까지 훑음."""
import os

API = "https://www.googleapis.com/youtube/v3/"
SEARCHES, PAGES = 80, 1500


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
                row = cat.c.execute("SELECT id,field,term,page FROM channels WHERE done=0 AND hits>=3 "
                                    "ORDER BY hits DESC LIMIT 1").fetchone()
            if not row:
                break
            pages -= 1
            cid, field, term, page = row
            try:
                d = call("playlistItems", playlistId="UU" + cid[2:], **({"pageToken": page} if page else {}))
            except Exception as e:
                if "HTTP 404" not in str(e):
                    raise
                d = {}
            save(field, term, [(x["snippet"]["resourceId"]["videoId"], x["snippet"]) for x in d.get("items", [])])
            nxt = d.get("nextPageToken", "")
            with cat.lock:
                cat.c.execute("UPDATE channels SET page=?, done=? WHERE id=?", (nxt, not nxt, cid))
                cat.c.commit()
        log["youtube"] = "오늘 몫 완료"
    except Exception as e:
        log["youtube"] = f"멈춤: {type(e).__name__}: {str(e)[:80]}"
