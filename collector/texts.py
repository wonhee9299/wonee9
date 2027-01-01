"""저작권이 끝났거나 공개 라이선스인 옛 책의 글자 본문을 받아 books_날짜.zip 에 모음."""
import os
import re
import sqlite3
import sys
import tempfile
import threading
import time
import zipfile

import collector as c

QUERY = """SELECT url,field,term,title,source FROM (
  SELECT *, ROW_NUMBER() OVER (PARTITION BY field ORDER BY later(title), rowid) n FROM entries WHERE source=? AND done=0)
  ORDER BY n, field LIMIT 200"""        # 분야를 번갈아 가며

# 기술 이름이 우연히 들어갔을 뿐인 책(여행기, 전쟁사, 소설, 연차보고서). 버리지 않고 맨 나중에 받음
OFF = re.compile(r"\b(narrative|voyages?|travels|journey|journal of (a|my|the)|adventures?|cannibals|expedition|explorations?|poems?|poetry|stories|tales|"
                 r"folk-?lore|sermons?|theology|gospel|bible|church history|memoirs?|biography|autobiography|letters of|recollections|reminiscences|"
                 r"history of the (war|world|nineteenth|united|city|county|town)|the war|civil war|world war|congress|annual report|report of the|proceedings|"
                 r"eugenics|comedia|golfe|survey of the|geological|coasts?|dances? of death|laws of|amtliche mitteilungen|voa radio script|dx listening digest|boundary monuments|census|directory|"
                 r"roman|voyage|histoire|geschichte|reise|gedichte)\b", re.I)
SKILL = re.compile(r"\b(practical|manual|how to|guide|hand-?book|instructions?|instructor|treatise|lessons?|course|textbook|text-book|making|made easy|self-taught|"
                   r"beginners?|cook(ery|ing|book)?|recipes?|receipts|patterns?|projects|workshop|repair\w*|construction|technique|methods?|principles|"
                   r"art of|elements of|elementary|students?|apprentices?|craft\w*|encyclop\w+|cyclop\w+|dictionary|drill)\b", re.I)


def later(title):
    return int(bool(OFF.search(title or "")) and not SKILL.search(title or ""))


PAUSE = 600         # 접속이 연달아 실패하면 하루가 아니라 10분만 쉬고 다시 해 봄 (한 번 도는 시간이 짧으므로)


def main(minutes):
    data = os.environ.get("DATA_DIR", c.HERE)
    db = sqlite3.connect(os.path.join(data, "catalog.db"), check_same_thread=False, timeout=60)
    db.create_function("later", 1, later, deterministic=True)
    net = c.Net(c.DB(os.path.join(tempfile.mkdtemp(), "net.db")), 0.7)
    net.rest = PAUSE                                # 사이트가 직접 정해 준 휴식 시간은 그대로 지킴
    end, lock, count = time.time() + minutes * 60, threading.Lock(), {"saved": 0, "none": 0}
    path = os.path.join(data, time.strftime("books_%Y%m%d%H%M%S.zip"))
    fields = c.load_fields(os.path.join(c.HERE, "fields.txt"))
    out = zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED, compresslevel=9)
    queue, busy, resumed = {"archive": [], "gutenberg": []}, set(), {}

    def next_book(source):
        with lock:
            if not queue[source]:
                queue[source] = [r for r in db.execute(QUERY, (source,)).fetchall() if r[0] not in busy]
            if queue[source]:
                r = queue[source].pop(0)
                busy.add(r[0])
                return r

    def text(url, source):
        ident = url.rsplit("/", 1)[1]
        if source == "gutenberg":
            return net.get(f"https://gutenberg.pglaf.org/cache/epub/{ident}/pg{ident}.txt", limit=30 * 1024 ** 2)[0]
        base = f"https://archive.org/download/{ident}/"
        try:
            return net.get(f"{base}{ident}_djvu.txt", limit=30 * 1024 ** 2)[0]
        except c.Skip as e:
            if "404" not in str(e):
                raise
        files = net.json("https://archive.org/metadata/" + ident + "/files").get("result", [])
        name = next((x["name"] for x in files if x["name"].endswith("_djvu.txt")), None)
        if not name:
            raise c.Skip("글자 본문 없음")
        return net.get(base + c.up.quote(name), limit=30 * 1024 ** 2)[0]

    def rest(source, book):
        """사이트가 잠시 쉬라고 하면 그만큼 기다렸다가 더 천천히 이어 받음. 끝날 때까지 쉬어야 하면 False."""
        with lock:
            busy.discard(book[0])
            queue[source].insert(0, book)           # 이 책부터 다시
        host = "gutenberg.pglaf.org" if source == "gutenberg" else "archive.org"
        strikes, until = net.db.one("SELECT strikes, until FROM hosts WHERE host=?", host) or (0, 0)
        if strikes >= c.STRIKES or until >= end:
            return False
        with lock:
            if resumed.get(host) != until:          # 같은 휴식에 여러 일꾼이 걸려도 한 번만 늦춤
                resumed[host] = until
                net.delay = min(net.delay * 2, 5)
                count["쉬었다 이어 받음"] = count.get("쉬었다 이어 받음", 0) + 1
        time.sleep(max(0, until - time.time()) + 1)
        return True

    def work(source):
        fails = 0
        while time.time() < end and fails < 8:
            r = next_book(source)
            if not r:
                return
            url, field, term, title, _ = r
            done = 1
            try:
                body = text(url, source)
                if len(body) < 3000 or b"<html" in body[:500].lower():
                    raise c.Skip("본문이 너무 짧음")
                name = f"{field}_{fields[field]['name']}/{term}/{c.safe_name(title, url, '.txt')}"
                with lock:
                    out.writestr(name, f"제목: {title}\n출처: {url}\n\n".encode() + body)
                    count["saved"] += 1
                fails = 0
            except c.Resting as e:
                if rest(source, r):
                    fails = 0
                    continue
                strikes, until = net.db.one("SELECT strikes, until FROM hosts WHERE host=?", str(e)) or (0, 0)
                count["오류"] = f"Resting: {e} {max(0, until - time.time()) / 60:.0f}분, 연달아 실패 {strikes}번, 앞 오류 {count.get('오류', '없음')}"
                return
            except c.Skip:
                done, fails = 3, 0
                count["none"] += 1
            except Exception as e:
                fails += 1
                count["오류"] = f"{type(e).__name__}: {str(e)[:60]}"
                time.sleep(5)
                continue
            with lock:
                db.execute("UPDATE entries SET done=? WHERE url=?", (done, url))
                db.commit()

    ts = [threading.Thread(target=work, args=(s,)) for s in ("archive", "archive", "gutenberg")]
    [t.start() for t in ts]
    [t.join() for t in ts]
    out.close()
    left = db.execute("SELECT COUNT(*) FROM entries WHERE done=0 AND source IN ('archive','gutenberg')").fetchone()[0]
    db.close()
    print(f"옛 책 본문: {count['saved']:,}권 저장, 본문 없는 책 {count['none']:,}, 남은 책 {left:,}, "
          f"{os.path.getsize(path) / 1e6:.0f}MB "
          f"{'쉬었다 이어 받음 %d번 ' % count['쉬었다 이어 받음'] if '쉬었다 이어 받음' in count else ''}{count.get('오류', '')}")
    if not count["saved"]:
        os.unlink(path)


if __name__ == "__main__":
    main(float(sys.argv[1]))
