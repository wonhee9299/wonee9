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

import catalog
import collector as c
import naver

MAX_ZIP = 1500 * 1024 ** 2          # 릴리스 파일 하나는 2GB 까지라 이만큼 차면 다음 묶음으로
MAX_ZIPS = 6                        # 한 번에 최대 9GB (서버 디스크 여유)
MAX_PDF = 15 * 1024 ** 2
# 가게, 서점, 영상, 논문 결제, 구인 사이트는 본문을 받아도 배울 내용이 없음
SHOPS = re.compile(r"coupang|11st|gmarket|auction|aliexpress|ssg\.com|lotte|hyundai|yes24|aladin|kyobo|ridibooks|millie|tiktok|youtube|instagram|"
                   r"facebook|pinterest|danawa|idus|bookprice|work24|saramin|jobkorea|albamon|naver\.|naver$|shop|store|mall|market|happycampus|"
                   r"reportworld|patents|made-in-china|kmong|soomgo|class101|albam|wikihow|amazon|ebay|temu|booking|agoda|pngwing|pngtree|yeyak|reserv|1365|open\.go|news|accio|gamebuff|coloso|ipsi|asamaru|bandinlunis|pacdora|istock|shutterstock|devicemart|icbanq", re.I)
BLOCK = set("p div li td th h1 h2 h3 h4 h5 h6 br tr dd dt pre blockquote article section figcaption ul ol table".split())
DROP = set("script style noscript nav header footer aside form button select svg iframe template".split())


class Text(html.parser.HTMLParser):
    """메뉴와 링크 뭉치를 뺀 본문 글자."""
    forms = False                       # True 면 입력 양식 안의 글도 읽음

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.drop, self.link, self.in_title, self.title = [], 0, False, ""
        self.blocks, self.now, self.linked = [], [], 0
        self.links, self.href = [], None

    def cut(self):
        t = " ".join("".join(self.now).split())
        if t and self.linked < len(t) * 0.5:
            self.blocks.append(t)
        self.now, self.linked = [], 0

    def handle_starttag(self, tag, attrs):
        if tag == "form" and self.forms:
            self.cut()
        elif tag in DROP:
            self.drop.append(tag)
        elif tag == "title":
            self.in_title = not self.title
        elif tag == "a":
            self.link += 1
            self.href = [dict(attrs).get("href") or "", ""]
            self.links.append(self.href)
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
        if self.link and self.href and not self.in_title:
            self.href[1] += data
        if not self.in_title and not self.drop:
            self.now.append(data)
            if self.link:
                self.linked += len(data.strip())


def read(kind, page):
    """본문이 입력 양식 밖에 거의 없고 안에 있으면 (관공서 사이트에 흔함) 양식 안의 글까지 읽음."""
    def go(forms):
        t = kind()
        t.forms = forms
        t.feed(page)
        t.cut()
        return t
    size = lambda t: sum(len(b) for b in t.blocks if b[0] != "\0")
    a = go(False)
    if re.search("<form", page, re.I) and size(a) < 1500:
        b = go(True)
        if size(b) > max(300, 3 * size(a)):
            return b
    return a


def extract(page):
    t = read(Text, page)
    out, seen = [], set()
    for b in t.blocks:
        if b not in seen:
            seen.add(b)
            out.append(b)
    return " ".join(t.title.split()), "\n".join(out), t.links


TEACH = re.compile("하세요|합니다|해줍니다|줍니다|해 ?주세요|해야|하면 됩|때문|단계|순서|방법|먼저|다음|주의|원리|재료|도구|공구|부품|길이|두께|온도|분간|[0-9] ?(mm|cm|℃|도|분|g|ml)")
NOTICE = re.compile("접수일시|수강료|신청자수|모집인원|접수기간|입찰|낙찰|결재문서|장바구니|배송비|무이자|환불")

# 기술 이름만 같고 배울 내용이 아닌 글: 게임, 시험 일정, 직업 소개, 시장 보고서, 책과 강의 홍보, 앱 광고
OTHER = re.compile("치트|공략|GTA|게임|시뮬레이터|챕터|무기|App Store|시험일정|응시료|직업정보|직업백과|시장 규모|산업 전망|시장 전망|출간|서점|출판사|"
                   "연수과정|강의소개|입시|특허|PPT|템플릿|Shop|렌더링|곡당|인벤|워크래프트|판촉|서비스 및|앱 추천|카카오톡|색칠하기")
PROMO = re.compile("수강신청|수강평|커리큘럼|강의 ?소개|최소 ?주문|공급업체|ISBN|옮긴이|저자 ?소개|지은이|출판사|회원가입|무료 체험|구독|요금제|몬스터|인벤토리|경험치|미션|"
                   "아이템|플레이어|특허권|출원|등록료|응시|필기 ?시험|\\$[0-9]|[0-9],[0-9]{3} ?원")

# 기술 문서가 아닌 행정 PDF
OFFICE = re.compile("예산|결산|계약|입찰|공고|정비구역|정비계획|재개발|재건축|의견청취|회의록|규정|조례|교과과정|교육과정 ?편성|학과도감|모집|채용|심판등록|원산지|FTA|나라살림|"
                    "직무적성|면접|연차보고|사업보고|시범사업|커리큘럼|안내문|가정통신문|신청서|명단|내역서|과업|제안요청|보도자료|업무계획|행정사무|감사결과|통계연보|장비 ?목록|Q&A|"
                    "가계동향조사|사회조사|통계조사|학대|인권|한국어|다문화|비상교재|정답과|공통교재|교재 ?목록|교재 ?정보|교재 ?종합|전공 ?가이드|표준교재|보수교육|민원|보육|수능|연계교재|연구 ?보고|"
                    "대학요람|요람|투자제안|마감재 ?리스트|정오표|일자리정보|지원신청|운영위원회|설계공모|공모전|강의계획서|발간사|개정내용|서면결의|좌표|면허")
LESSON = re.compile("매뉴얼|메뉴얼|교재|교안|설명서|사용법|시방서|가이드|지침서|안내서|요령|길라잡이|실습|만들기|따라하기|핸드북|기술서|기술자료|도안|manual|guide|handbook", re.I)


def words_of(term):
    return [w.lower() for w in term.split() if w not in ("만들기", "방법", "배우기", "기술")] or [term.lower()]


COMMON = set("만들기 방법 배우기 기술 기초 기본 기본기 순서 사용법 제작 계산 관리 실기 원리 조절 연습 자세 초보 입문 종류 선택 읽기 쓰기 보기 하기 고르기 정리 설정 활용 교육 물리 화학 생물 역사 영어 문법 "
             "안전 서비스 데이터 시험 이론 훈련 측정 검사 분석 계획 작성 만드는 표현 구성 보관 준비 처리 도구 재료 구조 디자인 자연 생활 지도 문화 사회 "
             "pdf 사용 과정 산업 설명서 고서 표지 유인 창작 평가 위생 전통 전자 장비 레벨 일반 인쇄 화음 미디 tv 판소리 표준 운영 대회 기록 운동 학교 시스템 프로그램 도안 주택 청소".split())
SKILLS = {w.lower() for t in [t["ko"] for f in c.load_fields(os.path.join(c.HERE, "fields.txt")).values() for t in f["terms"]]
          + [t for v in c.load_details(os.path.join(c.HERE, "details.txt")).values() for t in v] for w in t.split() if len(w) > 1} - COMMON


def good_pdf(term, title):
    """PDF 는 용량이 커서(한 개가 글 200개만큼) 제목에 찾던 기술이 있거나, 다른 기술의 교재일 때만 받음."""
    flat = title.replace(" ", "").lower()
    return not OFFICE.search(title) and not OTHER.search(title) and (all(w in flat for w in words_of(term)) or bool(LESSON.search(title)) and any(w in flat for w in SKILLS))


def useful(term, title, text):
    """본문이 충분히 길고, 찾던 기술 이야기를 실제로 하고 있는가."""
    if len(TEACH.findall(text)) < 8 or len(NOTICE.findall(text)) >= 3 or OTHER.search(title) or len(PROMO.findall(text)) > 3 + len(text) / 1500 or naver.ADS.search(title):
        return False
    long = sum(len(b) for b in text.split("\n") if len(b) >= 30)
    words = words_of(term)
    flat = (title + text).replace(" ", "").lower()
    return long >= 500 and flat.count(words[0]) >= 2 and all(w in flat for w in words)


def vocabulary(data):
    """(띄어 쓴 낱말들, 분야, 기술 이름). 사이트 안의 다른 글 제목이 어느 기술 이야기인지 알아보는 데 씀."""
    words = [(w.lower().split(), f, w) for f, ws in catalog.video_words().items() for w in ws]
    table = collections.defaultdict(list)
    for x in sorted((x for x in words if len(x[2].replace(" ", "")) >= 4), key=lambda x: -len(x[2])):
        table[x[0][0][:2]].append(x)
    return table


GOODS = re.compile(r"/product|/goods|/shop|/cart|/order|/item|/sale|book_list|/category|stock-", re.I)


def related(links, base, vocab):
    """같은 사이트 안에서 기술 이름이 제목에 든 글: (주소, 분야, 기술, 제목)."""
    host, out = up.urlsplit(base).netloc, {}
    for href, name in links:
        name = " ".join(name.split())
        if not 6 <= len(name) <= 120 or naver.ADS.search(name) or "상품명" in name:
            continue
        flat = name.replace(" ", "").lower()
        hits = [v for two in {flat[i:i + 2] for i in range(len(flat) - 1)} for v in vocab.get(two, ()) if all(w in flat for w in v[0])]
        hit = max(hits, key=lambda v: len(v[2]), default=None)
        if hit:
            try:
                url = up.urldefrag(up.urljoin(base, href))[0]
            except ValueError:
                continue
            if url.startswith("http") and not GOODS.search(url) and up.urlsplit(url).netloc == host:
                out[url] = (url, hit[1], hit[2], name)
    return list(out.values())


HOST_MAX = 200                      # 한 사이트에서 최대. 동네 이름만 바꾼 업체 광고가 수백 개씩 쌓이는 것을 막음
KEEP = {"tips.clip-studio.com", "www.clipstudio.net"}       # 강좌만 모인 곳이라 제한하지 않음


def plan(data, state):
    """사이트별로 나눈 할 일. 배우는 글을 먼저, 분야는 고르게."""
    done = {u for (u,) in state.execute("SELECT url FROM pages")}
    db = sqlite3.connect(catalog.links_file(), timeout=60)
    rows = db.execute("SELECT url,field,term,title,done FROM links WHERE kind='webkr' AND done IN (0,3)").fetchall()
    db.close()
    random.shuffle(rows)
    rows += [(*r, 0) for r in state.execute("SELECT url,field,term,title FROM found")]     # 사이트 안에서 찾은 글
    rows.sort(key=lambda r: r[4])
    hosts = collections.defaultdict(collections.deque)
    enough = {h for h, n in saved_by_host(state).items() if n >= HOST_MAX and h not in KEEP}
    whole = {x.split()[1].split("/")[0].removeprefix("www.") for x in c.read_lines(os.path.join(c.HERE, "sites.txt"))
             if x.strip() and x[0] != "#" and "{" not in x}                 # sites.py 가 통째로 모음
    for u, f, t, title, _ in rows:
        host = up.urlsplit(u).netloc.lower()
        if host in enough or host.removeprefix("www.") in whole:
            continue
        if u not in done and host and not SHOPS.search(host) and not naver.ADS.search(title):
            if not up.urlsplit(u).path.lower().endswith('.pdf') or good_pdf(t, title):
                hosts[host].append((u, f, t, title))
    return hosts


def saved_by_host(state):
    return collections.Counter(up.urlsplit(u).netloc.lower() for (u,) in state.execute("SELECT url FROM pages WHERE sha<>''"))


def main(minutes, threads=64):
    data = os.environ.get("DATA_DIR", c.HERE)
    state = sqlite3.connect(os.path.join(data, "pages.db"), check_same_thread=False, timeout=60)
    state.execute("CREATE TABLE IF NOT EXISTS pages(url TEXT PRIMARY KEY, field TEXT, term TEXT, status TEXT, size INT, sha TEXT)")
    state.execute("CREATE TABLE IF NOT EXISTS found(url TEXT PRIMARY KEY, field TEXT, term TEXT, title TEXT)")
    vocab = vocabulary(data)
    shas = {s for (s,) in state.execute("SELECT sha FROM pages WHERE sha<>''")}
    net = c.Net(c.DB(os.path.join(tempfile.mkdtemp(), "net.db")), 2.0)
    net.timeout = 15
    fields = c.load_fields(os.path.join(c.HERE, "fields.txt"))
    hosts, seen = plan(data, state), set()      # 이번에 이미 읽은 주소
    got = saved_by_host(state)
    ready, waiting = collections.deque(sorted(hosts, key=lambda h: -len(hosts[h]))), sum(map(len, hosts.values()))
    common = collections.defaultdict(set)       # 사이트마다 되풀이되는 메뉴와 안내 문구
    end, lock, count = time.time() + minutes * 60, threading.Lock(), collections.Counter()
    base, zips = os.path.join(data, time.strftime("pages_%Y%m%d%H%M%S")), []

    def pack():
        """지금 담고 있는 묶음. 차면 새 묶음을 엶."""
        if not zips or zips[-1].fp.tell() >= MAX_ZIP:
            if zips:
                zips[-1].close()
            zips.append(zipfile.ZipFile(f"{base}_{len(zips) + 1}.zip", "w", zipfile.ZIP_DEFLATED, compresslevel=9))
        return zips[-1]

    def one(url, field, term, title):
        if not net.allowed(url):
            return "거부", 0, ""
        body, ctype, final = net.get(url, limit=MAX_PDF)
        if final != url and not net.allowed(final):
            return "거부", 0, ""
        pdf = b"%PDF-" in body[:1024]
        if pdf and not good_pdf(term, title):
            return "PDF 제외", 0, ""
        if pdf:
            blob, ext = body, ".pdf"
        elif "html" in ctype:
            name, text, links = extract(c.decode(body, ctype))
            title, blocks, known = name or title, text.split("\n"), common[up.urlsplit(url).netloc]
            text = "\n".join(b for b in blocks if b not in known)
            known.update(blocks)
            more = related(links, final, vocab) if hosts.get(up.urlsplit(url).netloc.lower()) is not None else []
            with lock:
                for m in more:
                    if state.execute("SELECT 1 FROM pages WHERE url=?", (m[0],)).fetchone() is None and state.execute(
                            "INSERT OR IGNORE INTO found VALUES(?,?,?,?)", m).rowcount:
                        hosts[up.urlsplit(url).netloc.lower()].appendleft(m)
                        count["사이트 안에서 찾은 글"] += 1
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
            pack().writestr(f"{field}_{fields[field]['name']}/{term}/{c.safe_name(title, url, ext)}", blob,
                         zipfile.ZIP_STORED if pdf else None)
        return "PDF" if pdf else "저장", len(blob), sha

    def closed(host):
        """사이트 전체가 거부인가."""
        try:
            return not net.allowed(f"https://{host}/skill")
        except Exception:
            return True

    def work():
        while time.time() < end and len(zips) <= MAX_ZIPS:
            with lock:
                if not ready:
                    return
                host = ready.popleft()          # 사이트를 돌아가며 하나씩, 한 사이트에 동시에 하나
            for _ in range(5):
                if not hosts[host] or time.time() > end:
                    break
                job = hosts[host].popleft()
                if job[0] in seen:
                    continue
                seen.add(job[0])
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
                    got[host] += bool(sha)
                    if got[host] >= HOST_MAX and host not in KEEP:
                        count["충분히 모은 사이트"] += 1
                        hosts[host].clear()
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
    if zips:
        zips[-1].close()
    state.commit()
    saved, total = count["저장"] + count["PDF"], state.execute("SELECT COUNT(*) FROM pages WHERE sha<>''").fetchone()[0]
    print(f"웹 본문: {saved:,}개 저장(PDF {count['PDF']:,}), 누적 {total:,}개, {sum(os.path.getsize(z.filename) for z in zips) / 1e6:.0f}MB({len(zips)}묶음), "
          f"대기 {waiting:,}개, {dict(count.most_common(12))}")
    state.close()


if __name__ == "__main__":
    main(float(sys.argv[1]))
