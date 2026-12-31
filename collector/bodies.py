"""찾아 둔 주소 가운데 수집을 허용하는 사이트의 본문 글자와 PDF 를 받아 pages_날짜.zip 에 모음."""
import collections
import html.parser
import os
import random
import re
import sqlite3
import sys
import tempfile
import threading
import time
import urllib.parse as up
import zipfile

import collector as c
import naver

MAX_ZIP = 1500 * 1024 ** 2          # 릴리스 파일 하나는 2GB 까지
MAX_PDF = 15 * 1024 ** 2
# 가게, 서점, 영상, 논문 결제, 구인 사이트는 본문을 받아도 배울 내용이 없음
SHOPS = re.compile(r"coupang|11st|gmarket|auction|aliexpress|ssg\.com|lotte|hyundai|yes24|aladin|kyobo|ridibooks|millie|tiktok|youtube|instagram|"
                   r"facebook|pinterest|danawa|idus|bookprice|work24|saramin|jobkorea|albamon|naver\.|naver$|shop|store|mall|market|happycampus|"
                   r"reportworld|patents|made-in-china|kmong|soomgo|class101|albam|wikihow|amazon|ebay|temu|booking|agoda|pngwing|pngtree|yeyak|reserv|1365|open\.go|news", re.I)
BLOCK = set("p div li td th h1 h2 h3 h4 h5 h6 br tr dd dt pre blockquote article section figcaption ul ol table".split())
DROP = set("script style noscript nav header footer aside form button select svg iframe template".split())


class Text(html.parser.HTMLParser):
    """메뉴와 링크 뭉치를 뺀 본문 글자."""
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.drop, self.link, self.in_title, self.title = [], 0, False, ""
        self.blocks, self.now, self.linked = [], [], 0

    def cut(self):
        t = " ".join("".join(self.now).split())
        if t and self.linked < len(t) * 0.5:
            self.blocks.append(t)
        self.now, self.linked = [], 0

    def handle_starttag(self, tag, attrs):
        if tag in DROP:
            self.drop.append(tag)
        elif tag == "title":
            self.in_title = not self.title
        elif tag == "a":
            self.link += 1
        elif tag in BLOCK:
            self.cut()

    def handle_endtag(self, tag):
        if tag in self.drop:
            while self.drop.pop() != tag:
                pass
        elif tag == "title":
            self.in_title = False
        elif tag == "a":
            self.link = max(0, self.link - 1)
        elif tag in BLOCK:
            self.cut()

    def handle_data(self, data):
        if self.in_title:
            self.title += data
        elif not self.drop:
            self.now.append(data)
            if self.link:
                self.linked += len(data.strip())


def extract(page):
    t = Text()
    t.feed(page)
    t.cut()
    out, seen = [], set()
    for b in t.blocks:
        if b not in seen:
            seen.add(b)
            out.append(b)
    return " ".join(t.title.split()), "\n".join(out)


TEACH = re.compile("하세요|합니다|해줍니다|줍니다|해 ?주세요|해야|하면 됩|때문|단계|순서|방법|먼저|다음|주의|원리|재료|도구|공구|부품|길이|두께|온도|분간|[0-9] ?(mm|cm|℃|도|분|g|ml)")
NOTICE = re.compile("접수일시|수강료|신청자수|모집인원|접수기간|입찰|낙찰|결재문서|장바구니|배송비|무이자|환불")


def useful(term, title, text):
    """본문이 충분히 길고, 찾던 기술 이야기를 실제로 하고 있는가."""
    if len(TEACH.findall(text)) < 8 or len(NOTICE.findall(text)) >= 3 or naver.ADS.search(title):
        return False
    long = sum(len(b) for b in text.split("\n") if len(b) >= 30)
    words = [w for w in term.split() if w not in ("만들기", "방법", "배우기", "기술")]
    flat = (title + text).replace(" ", "").lower()
    return long >= 500 and flat.count(words[0].lower()) >= 2 and all(w.lower() in flat for w in words)


def plan(data, state):
    """사이트별로 나눈 할 일. 배우는 글을 먼저, 분야는 고르게."""
    done = {u for (u,) in state.execute("SELECT url FROM pages")}
    db = sqlite3.connect(os.path.join(data, "naver_links.db"))
    rows = db.execute("SELECT url,field,term,title,done FROM links WHERE kind='webkr' AND done IN (0,3)").fetchall()
    db.close()
    random.shuffle(rows)
    rows.sort(key=lambda r: r[4])
    hosts = collections.defaultdict(collections.deque)
    for u, f, t, title, _ in rows:
        host = up.urlsplit(u).netloc.lower()
        if u not in done and host and not SHOPS.search(host) and not naver.ADS.search(title):
            hosts[host].append((u, f, t, title))
    return hosts


def main(minutes, threads=64):
    data = os.environ.get("DATA_DIR", c.HERE)
    state = sqlite3.connect(os.path.join(data, "pages.db"), check_same_thread=False, timeout=60)
    state.execute("CREATE TABLE IF NOT EXISTS pages(url TEXT PRIMARY KEY, field TEXT, term TEXT, status TEXT, size INT, sha TEXT)")
    shas = {s for (s,) in state.execute("SELECT sha FROM pages WHERE sha<>''")}
    net = c.Net(c.DB(os.path.join(tempfile.mkdtemp(), "net.db")), 2.0)
    net.timeout = 15
    fields = c.load_fields(os.path.join(c.HERE, "fields.txt"))
    hosts = plan(data, state)
    ready, waiting = collections.deque(sorted(hosts, key=lambda h: -len(hosts[h]))), sum(map(len, hosts.values()))
    common = collections.defaultdict(set)       # 사이트마다 되풀이되는 메뉴와 안내 문구
    end, lock, count = time.time() + minutes * 60, threading.Lock(), collections.Counter()
    path = os.path.join(data, time.strftime("pages_%Y%m%d%H%M%S.zip"))
    out = zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED, compresslevel=9)

    def one(url, field, term, title):
        if not net.allowed(url):
            return "거부", 0, ""
        body, ctype, final = net.get(url, limit=MAX_PDF)
        if final != url and not net.allowed(final):
            return "거부", 0, ""
        pdf = "application/pdf" in ctype or body[:5] == b"%PDF-"
        if pdf:
            blob, ext = body, ".pdf"
        elif "html" in ctype:
            name, text = extract(c.decode(body, ctype))
            title, blocks, known = name or title, text.split("\n"), common[up.urlsplit(url).netloc]
            text = "\n".join(b for b in blocks if b not in known)
            known.update(blocks)
            if not useful(term, title, text):
                return "내용 부족", 0, ""
            blob, ext = text.encode(), ".txt"
        else:
            return "문서 아님", 0, ""
        sha = c.hashlib.sha256(blob).hexdigest()
        with lock:
            if sha in shas:
                return "중복", 0, ""
            shas.add(sha)
            if ext == ".txt":
                blob = f"제목: {title}\n출처: {url}\n받은 날: {time.strftime('%Y-%m-%d')}\n\n".encode() + blob
            out.writestr(f"{field}_{fields[field]['name']}/{term}/{c.safe_name(title, url, ext)}", blob,
                         zipfile.ZIP_STORED if pdf else None)
        return "PDF" if pdf else "저장", len(blob), sha

    def closed(host):
        """사이트 전체가 거부인가."""
        try:
            return not net.allowed(f"https://{host}/skill")
        except Exception:
            return True

    def work():
        while time.time() < end and out.fp.tell() < MAX_ZIP:
            with lock:
                if not ready:
                    return
                host = ready.popleft()          # 사이트를 돌아가며 하나씩, 한 사이트에 동시에 하나
            for _ in range(5):
                if not hosts[host] or time.time() > end:
                    break
                job = hosts[host].popleft()
                try:
                    status, size, sha = one(*job)
                except c.Resting:
                    count["쉬는 사이트"] += 1
                    hosts[host].clear()
                    break
                except c.Skip as e:
                    status, size, sha = str(e)[:40], 0, ""
                except Exception as e:
                    count["연결 실패 " + type(e).__name__] += 1     # 기록하지 않아 다음에 다시 시도
                    continue
                if status == "거부" and closed(host):
                    count["거부 사이트"] += 1
                    count["거부 주소"] += len(hosts[host]) + 1
                    hosts[host].clear()         # 사이트 전체가 거부. 다음 날 규칙이 바뀌면 다시 봄
                    break
                with lock:
                    count[status] += 1
                    state.execute("INSERT OR REPLACE INTO pages VALUES(?,?,?,?,?,?)", (job[0], job[1], job[2], status, size, sha))
                    if sum(count.values()) % 50 == 0:
                        state.commit()
            if hosts[host]:
                with lock:
                    ready.append(host)

    ts = [threading.Thread(target=work) for _ in range(threads)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    out.close()
    state.commit()
    saved, total = count["저장"] + count["PDF"], state.execute("SELECT COUNT(*) FROM pages WHERE sha<>''").fetchone()[0]
    print(f"웹 본문: {saved:,}개 저장(PDF {count['PDF']:,}), 누적 {total:,}개, {os.path.getsize(path) / 1e6:.0f}MB, "
          f"대기 {waiting:,}개, {dict(count.most_common(12))}")
    state.close()
    if not saved:
        os.unlink(path)


if __name__ == "__main__":
    main(float(sys.argv[1]))
