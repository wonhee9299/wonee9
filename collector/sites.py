"""분야별 전문 사이트를 통째로 모음 (sites.txt). 사이트가 공개한 주소 목록(sitemap)을 쓰고, 없으면 첫 화면부터 링크를 따라감."""
import base64
import collections
import gzip
import html
import os
import random
import re
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
import urllib.parse as up
import zipfile

import bodies
import catalog
import collector as c

CAP = 20000                         # 한 사이트에서 최대 주소 수
MAX_ZIP, MAX_ALL = 1500 * 1000 ** 2, 6 * 1000 ** 3      # 묶음 하나와 한 번 실행의 최대 크기
IMAGES, IMAGE_SIZE = 12, 600 * 1024
ICON = re.compile(r"(?<![a-z])(logos?|icons?|avatar|sprite|pixel|badge|spacer|blank|arrow)(?![a-z])|gravatar|emoji|placeholder|favicon|\.svg|/ads?/|doubleclick|facebook|pinterest|twitter|paypal", re.I)
SKIP = re.compile(r"/(products?|shop|store|cart|checkout|tags?|authors?|category|categories|events?|press|careers?|jobs|login|register|account|wp-json|feed|search|"
                  r"privacy[\w-]*|terms[\w-]*|cookie[\w-]*|contact[\w-]*|about[\w-]*|newsletters?|subscribe|podcasts?|sweepstakes|coupons?|giveaway[\w-]*|web-stories|"
                  r"members?|users|directory|donate|sponsor[\w-]*|advertis\w*|videos?|es|fr|de|it|pl|cs|pt|pt-br|ru|zh|zh-cn|zh-tw|nl|vi|tr|ar|id)(/|$)|/page/\d|replytocom|"
                  r"[?&](share|sort|filter|print|add-to-cart|action|do)=|\.(jpe?g|png|gif|webp|svg|mp4|mp3|zip|xml|css|js|ico|rss)$", re.I)
TEACH = re.compile(r"how-?to|make|making|made|build|diy|tutorial|guide|step|techni|repair|fix|instal|pattern|lesson|instruct|tip|basic|beginner|learn|diagram|"
                   r"recipe|method|project|plan|draw|sew|knit|weld|cast|restor|care|grow|train|adjust|clean|tool|fold|knot|troubleshoot|manual", re.I)
STALE = re.compile(r"news|review|gift|deal|sale|winner|contest|award|announce|interview|holiday|roundup|link|best-|top-\d", re.I)


class Rich(bodies.Text):
    """본문 글에 소제목(\\1)과 그림 자리(\\0)를 표시."""
    def handle_starttag(self, tag, attrs):
        super().handle_starttag(tag, attrs)
        if tag == "img" and not self.drop:
            u = picture({k: v or "" for k, v in attrs})
            if u:
                self.cut()
                self.blocks.append("\0" + u)

    def handle_endtag(self, tag):
        n = len(self.blocks)
        super().handle_endtag(tag)
        if tag in ("h1", "h2", "h3", "h4") and len(self.blocks) > n:
            self.blocks[-1] = "\1" + self.blocks[-1]


def picture(a):
    """그림 태그에서 설명 사진의 주소. 나중에 불러오는 그림은 data- 칸에 진짜 주소가 있음."""
    if (a.get("width") or "999").rstrip("px").isdigit() and int((a.get("width") or "999").rstrip("px")) < 80:
        return None
    sizes = [(int(w), u) for u, w in re.findall(r"(\S+)\s+(\d+)w", a.get("data-srcset") or a.get("data-lazy-srcset") or a.get("srcset") or "")]
    fit = [x for x in sizes if x[0] <= 1000]
    u = max(fit)[1] if fit else min(sizes)[1] if sizes else next((a[k] for k in ("data-src", "data-lazy-src", "data-original", "src") if a.get(k)), "")
    return None if not u or u.startswith("data:") or ICON.search(u) or ICON.search(a.get("class", "")) else u


def rich(page):
    t = Rich()
    t.feed(page)
    t.cut()
    return " ".join(t.title.split()), list(dict.fromkeys(t.blocks)), t.links


TAIL = re.compile(r"\W*(related|you (may|might) also|recommended|more (from|like|in)|recent (posts|comments)|popular posts|comments?\b|\d+ comments|leave a (reply|comment)|"
                  r"share this|sign up|newsletter|about the author|関連記事|おすすめ|관련 ?글|댓글)", re.I)


def trim(blocks):
    """본문이 충분히 나온 뒤의 '관련 글', 댓글, 가입 안내부터는 버림."""
    for i, b in enumerate(blocks):
        if b[0] == "\1" and TAIL.match(b[1:]) and good(plain(blocks[:i])):
            return blocks[:i]
    return blocks


def plain(blocks):
    return "\n".join(b.lstrip("\1") for b in blocks if b[0] != "\0")


def document(net, title, head, blocks, base, limit=IMAGES):
    """글과 그림을 순서대로 담은, 인터넷 없이 열리는 문서."""
    out, n = [], 0
    for b in blocks:
        if b[0] == "\0":
            if n >= limit:
                continue
            try:
                body, ctype, _ = net.get(up.urljoin(base, html.unescape(b[1:])), limit=IMAGE_SIZE, delay=0.3)
            except (c.Skip, c.Resting, c.Offline, ConnectionError, ValueError):
                continue
            if ctype.startswith("image/") and "svg" not in ctype and len(body) > 4000:
                n += 1
                out.append(f'<img src="data:{ctype.split(";")[0]};base64,{base64.b64encode(body).decode()}">')
        else:
            out.append(f"<h2>{html.escape(b[1:])}</h2>" if b[0] == "\1" else f"<p>{html.escape(b)}</p>")
    return (f'<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width"><title>{html.escape(title)}</title>'
            "<style>body{max-width:760px;margin:auto;padding:16px;font:17px/1.6 sans-serif}img{max-width:100%;display:block;margin:12px 0}</style>"
            f"<p><small>{html.escape(head.strip()).replace(chr(10), '<br>')}</small></p>\n" + "\n".join(out)).encode("utf-8", "replace"), n


def instructable(net, url):
    """만들기 글 한 편: 사이트가 공개한 자료 창구에서 단계별 글과 사진을 받음. (제목, 글과 그림, 라이선스)"""
    d = net.json("https://www.instructables.com/json-api/showInstructableModel", {"urlString": up.urlsplit(url).path.strip("/")})
    blocks = []
    for s in d.get("steps") or []:
        blocks.append("\1" + (s.get("title") or "소개"))
        pics = ["\0" + f["downloadUrl"].replace(".jpg", ".jpg?auto=webp&frame=1&width=800") for f in s.get("files") or [] if f.get("image") and f.get("downloadUrl")]
        body = rich(s.get("body") or "")[1]
        blocks += pics[:3] + [b for b in body if b[0] != "\0"]
    return d.get("title") or "", blocks, (d.get("license") or {}).get("shortName") or ""


def load(path):
    """[(분야, 주소, 그림 저장 여부, 주소 조건)]"""
    out = []
    for line in c.read_lines(path):
        p = line.split(None, 2)
        if len(p) >= 2 and not line.startswith("#"):
            out.append((p[0][:2], p[1].rstrip("/"), p[0].endswith("*"), re.compile(p[2].strip()) if len(p) > 2 else None))
    return out


def bare(host):
    return host.lower().removeprefix("www.")


def wanted(url, site, only):
    p = up.urlsplit(url)
    path = p.path + ("?" + p.query if p.query else "")
    return p.scheme in ("http", "https") and bare(p.netloc) == bare(site.split("/")[0]) and not SKIP.search(path) and (not only or bool(only.search(path)))


def score(url):
    """배우는 글일 것 같은 주소가 먼저."""
    path = up.urlsplit(url).path
    return 2 * bool(TEACH.search(path)) - bool(STALE.search(path)) + random.random()


def sitemap(net, site, only, limit=90):
    """사이트가 공개한 주소 목록."""
    base = "https://" + site.split("/")[0]
    try:
        rules = net.get(base + "/robots.txt")[0].decode("utf-8", "replace")
    except c.Skip:
        rules = ""
    todo = re.findall(r"(?im)^\s*sitemap:\s*(\S+)", rules) or [base + p for p in ("/sitemap.xml", "/sitemap_index.xml", "/wp-sitemap.xml")]
    seen, found, end = set(), set(), time.time() + limit
    while todo and time.time() < end and len(found) < CAP * 5:
        u = up.urljoin(base, todo.pop(0))
        if u in seen:
            continue
        seen.add(u)
        try:
            body = net.get(u, limit=60 * 1024 ** 2, delay=0.5)[0]
            text = (gzip.decompress(body) if body[:2] == b"\x1f\x8b" else body).decode("utf-8", "replace")
        except (c.Skip, ConnectionError, OSError, EOFError):
            continue
        locs = [up.urljoin(base, html.unescape(x)) for x in re.findall(r"<loc>\s*(?:<!\[CDATA\[)?\s*(.*?)\s*(?:\]\]>)?\s*</loc>", text, re.S)]
        if "<sitemapindex" in text[:3000]:
            todo += locs
        else:
            found.update(x for x in locs if wanted(x, site, only))
    return found


def good(text, images=0):
    """배울 만큼 글이 있는가: 문장이 든 문단이 넉넉한 글. 그림이 많은 설명(종이접기 등)은 글이 짧아도 됨."""
    if images >= 4 and len(text) >= 150:
        return True
    long = [b for b in text.split("\n") if len(b) >= 40]
    asian = len(re.findall("[가-힣ぁ-んァ-ン一-龥]", text)) > len(text) * 0.2
    return sum(map(len, long)) >= (350 if asian else 900) and len(long) >= 3


def main(minutes, threads=72):
    data = os.environ.get("DATA_DIR", c.HERE)
    db = sqlite3.connect(os.path.join(data, "sites.db"), check_same_thread=False, timeout=60)
    db.executescript("CREATE TABLE IF NOT EXISTS pages(url TEXT PRIMARY KEY, site TEXT, rank REAL, status TEXT, sha TEXT) WITHOUT ROWID;"
                     "CREATE TABLE IF NOT EXISTS sites(site TEXT PRIMARY KEY, listed REAL, note TEXT);")
    shas, seen, queue = set(), collections.defaultdict(set), collections.defaultdict(list)      # queue: 사이트별 남은 주소, 뒤쪽이 먼저
    for url, site, rank, status, sha in db.execute("SELECT url,site,rank,status,sha FROM pages ORDER BY rank"):
        seen[site].add(url)
        if status is None:
            queue[site].append((rank, url))
        elif sha:
            shas.add(sha)
    fields = c.load_fields(os.path.join(c.HERE, "fields.txt"))
    net = c.Net(c.DB(os.path.join(tempfile.mkdtemp(), "net.db")), 1.5)
    net.timeout = 20
    end, lock, count = time.time() + minutes * 60, threading.Lock(), collections.Counter()
    saved, base, zips, sizes = collections.Counter(), os.path.join(data, time.strftime("sites_%Y%m%d%H%M%S")), [], [0]
    guess = catalog.Catalog(tempfile.mkdtemp(), fields)     # 제목으로 분야 알아보기
    ready, common = collections.deque(load(os.path.join(c.HERE, "sites.txt"))), collections.defaultdict(set)
    random.shuffle(ready)

    def full(images):
        """이번 실행에서 받을 만큼 받았는가. 그림 있는 사이트가 먼저 멈추고, 서버 디스크를 4GB 남김."""
        return sizes[0] >= MAX_ALL * (1 if images else 1.2) or shutil.disk_usage(data).free < 4 * 1000 ** 3

    def add(site, urls):
        """새 주소만, 한 사이트 CAP 개까지."""
        rows = sorted(((round(score(u), 3), u) for u in urls if u not in seen[site]), reverse=True)[:max(CAP - len(seen[site]), 0)]
        if rows:
            seen[site].update(u for _, u in rows)
            queue[site] += rows
            queue[site].sort()
            db.executemany("INSERT OR IGNORE INTO pages(url,site,rank) VALUES(?,?,?)", [(u, site, r) for r, u in rows])

    def write(name, blob, packed):
        if not zips or zips[-1].fp.tell() >= MAX_ZIP:
            if zips:
                zips[-1].close()
            zips.append(zipfile.ZipFile(f"{base}_{len(zips) + 1}.zip", "w", zipfile.ZIP_DEFLATED, compresslevel=6))
        before = zips[-1].fp.tell()
        zips[-1].writestr(name, blob, zipfile.ZIP_STORED if packed else None)
        sizes[0] += zips[-1].fp.tell() - before

    def one(url, field, site, images, only):
        if not net.allowed(url):
            return "거부", None
        if site == "www.instructables.com":
            title, blocks, right = instructable(net, url)
            if not good(plain(blocks), len(blocks)):
                return "내용 부족", None
            field = guess.classify(title or "") or field
            return store(url, field[0] if isinstance(field, tuple) else field, site, title, blocks, url, True, right)
        body, ctype, final = net.get(url, limit=bodies.MAX_PDF)
        if bare(up.urlsplit(final).netloc) != bare(up.urlsplit(url).netloc) or final != url and not net.allowed(final):
            return "다른 곳으로 이동", None
        if b"%PDF-" in body[:1024]:
            title = up.unquote(up.urlsplit(url).path.rsplit("/", 1)[-1]).removesuffix(".pdf")
            return keep(url, field, site, title, body, ".pdf", c.hashlib.sha256(body).hexdigest()[:20])
        if "html" not in ctype:
            return "문서 아님", None
        title, blocks, links = rich(c.decode(body, ctype))
        more = set()
        for href, _ in links:
            try:
                u = up.urldefrag(up.urljoin(final, href.strip()))[0]
                if wanted(u, site, only):
                    more.add(u)
            except ValueError:
                pass
        with lock:
            known = common[site]
            fresh = trim([b for b in blocks if b not in known])     # 쪽마다 되풀이되는 메뉴와 그림을 뺌
            if len(known) < 20000:
                known.update(blocks)
            if more:
                add(site, more)
        if not good(plain(fresh), sum(b[0] == "\0" for b in fresh) if images else 0):
            return "내용 부족", None
        return store(url, field, site, title, fresh, final, images)

    def store(url, field, site, title, blocks, final, images, right=""):
        text = plain(blocks)
        sha = c.hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:20]
        if sha in shas:
            return "중복", None
        head = f"제목: {title}\n출처: {url}\n받은 날: {time.strftime('%Y-%m-%d')}" + (f"\n라이선스: {right}" if right else "") + "\n\n"
        if images:
            blob, n = document(net, title, head, blocks, final)
            count["그림"] += n
            if n:
                return keep(url, field, site, title, blob, ".html", sha)
        return keep(url, field, site, title, (head + text).encode("utf-8", "replace"), ".txt", sha)

    def keep(url, field, site, title, blob, ext, sha):
        with lock:
            if sha in shas:
                return "중복", None
            shas.add(sha)
            write(f"{field}_{fields[field]['name']}/{bare(site.split('/')[0])}/{c.safe_name(title, url, ext)}", blob, ext != ".txt")
            saved[field] += 1
        return "저장", sha

    def work():
        while time.time() < end:
            with lock:
                if not ready:
                    return
                job = ready.popleft()
                field, site, images, only = job
                if full(images):
                    continue
                listed = db.execute("SELECT 1 FROM sites WHERE site=? AND listed>?", (site, time.time() - 30 * 86400)).fetchone()  # 한 달마다 새 글 확인
            try:
                if not listed:
                    home = f"https://{site}/"
                    if not net.allowed(home):
                        count["거부 사이트"] += 1
                        continue
                    found = sitemap(net, site, only, min(90, end - time.time()))
                    with lock:
                        add(site, found | {home})
                        db.execute("INSERT OR REPLACE INTO sites VALUES(?,?,?)", (site, time.time(), str(len(found))))
                        db.commit()
                with lock:
                    rows = [queue[site].pop()[1] for _ in range(min(5, len(queue[site])))]
                if not rows:
                    count["다 모은 사이트"] += 1
                    continue
                for url in rows:
                    if time.time() > end:
                        return
                    try:
                        status, sha = one(url, field, site, images, only)
                    except c.Skip as e:
                        status, sha = str(e)[:40], None
                    except ConnectionError:
                        count["연결 실패"] += 1          # 기록하지 않아 다음 실행에서 다시
                        continue
                    with lock:
                        count[status] += 1
                        db.execute("UPDATE pages SET status=?, sha=? WHERE url=?", (status, sha, url))
                        if sum(count.values()) % 50 == 0:
                            db.commit()
            except (c.Resting, c.Offline):
                count["쉬는 사이트"] += 1
                continue                        # 다음 실행에서 다시
            except Exception as e:
                count["오류 " + type(e).__name__] += 1
                continue
            with lock:
                ready.append(job)

    ts = [threading.Thread(target=work) for _ in range(threads)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    if zips:
        zips[-1].close()
    db.commit()
    total = db.execute("SELECT COUNT(*) FROM pages WHERE status='저장'").fetchone()[0]
    left = db.execute("SELECT COUNT(*) FROM pages WHERE status IS NULL").fetchone()[0]
    db.close()
    print(f"전문 사이트: {count['저장']:,}개 저장, 누적 {total:,}개, {sizes[0] / 1e6:.0f}MB({len(zips)}묶음), 남은 주소 {left:,}개, {dict(count.most_common(12))}")
    print("전문 사이트 분야별:", dict(sorted(saved.items())))


if __name__ == "__main__":
    main(float(sys.argv[1]))
