"""PC 없이 GitHub 서버에서 네이버 자료 주소만 확보. 하루 몫을 다 쓰거나 시간이 되면 끝남."""
import os
import sqlite3
import sys
import tempfile
import threading
import time

import collector as c
import naver


def main(minutes):
    if naver.limits()[0] > 20000:                   # 휴일에는 더 오래
        minutes = max(minutes, 75)
    cfg = {"naver_id": os.environ.get("NAVER_CLIENT_ID", ""), "naver_secret": os.environ.get("NAVER_CLIENT_SECRET", ""),
           "data": os.environ.get("DATA_DIR", c.HERE),
           "details": c.load_details(os.path.join(c.HERE, "details.txt")),
           "communities": c.load_communities(os.path.join(c.HERE, "communities.txt"))}
    if not (cfg["naver_id"] and cfg["naver_secret"]):
        sys.exit("NAVER_CLIENT_ID, NAVER_CLIENT_SECRET 이 필요합니다.")
    net = c.Net(c.DB(os.path.join(tempfile.mkdtemp(), "net.db")))
    h = naver.Harvester(net, cfg, c.load_fields(os.path.join(c.HERE, "fields.txt")), c.clean_url,
                        trial=int(os.environ.get("MAX_CALLS") or 0))
    before, end, bad = h.counts()[0], time.time() + minutes * 60, []

    def work():
        while time.time() < end and len(bad) < 10:
            try:
                wait = h.step()
                if wait is None or wait > 60:
                    return
                time.sleep(wait)
            except Exception as e:
                if isinstance(e, c.Resting) and h.slow_down():
                    continue
                bad.append(f"{type(e).__name__}: {e}")
                if "401" in str(e) or isinstance(e, c.Resting):
                    return
                time.sleep(5)

    ts = [threading.Thread(target=work) for _ in range(8)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    total = h.counts()[0]
    print(f"검색 {h.used:,}회, 새 주소 {total - before:,}개, 전체 {total:,}개")
    for num, n in h.db.all("SELECT field, COUNT(*) FROM links GROUP BY field"):
        print(f"  {num}: {n:,}")
    if bad:
        print("오류:", bad[-3:])
    videos = []
    try:
        cat = sqlite3.connect(os.path.join(cfg["data"], "catalog.db"), timeout=60)
        videos = cat.execute("SELECT field,term,title,license FROM entries WHERE source='youtube' AND done=0").fetchall()
        cat.close()
    except sqlite3.Error:
        pass
    found = h.learn(videos)
    print("새로 배운 검색어:", ", ".join(w for ws in found.values() for w in ws) or "없음")
    h.db.c.execute("PRAGMA journal_mode=DELETE")
    h.db.c.close()
    net.db.c.close()
    print(f"마지막 간격 {h.delay:.2f}초")
    if bad and not h.finished:                      # 저장한 뒤에 실패로 표시하기 위한 쪽지
        with open(os.path.join(cfg["data"], "incomplete"), "w", encoding="utf-8") as f:
            f.write("중간에 멈춤: " + bad[-1])


if __name__ == "__main__":
    main(float(sys.argv[1]) if len(sys.argv) > 1 else 75)
