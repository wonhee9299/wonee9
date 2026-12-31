"""모은 제목에서 새 기술 이름을 스스로 배워 검색어로 추가."""
import collections
import re
import urllib.parse as up

OFF_TOPIC = re.compile("신청|급여|지원|예약|조회|통화|휴직|근무|보험|대출|임대|수리비|서비스|센터|교육|광고|연예|드라마|게임|뉴스|주식|부동산|"
                       "겨울|여름|봄맞이|가을|크리스마스|[0-9]")      # 기술이 아닌 생활 정보
GENERIC = set("방법 만들기 만드는 하는 하는법 순서 과정 기초 초보 입문 강좌 강의 추천 정리 총정리 완벽 가이드 쉽게 쉬운 직접 셀프 혼자 "
              "집에서 이렇게 하면 바로 진짜 최고 비교 리뷰 후기 소개 안내 문의 질문 답변 관련 필요 이유 원인 해결 종류 차이 차이점 주의사항 "
              "주의할 주의점 꿀팁 노하우 비법 팁 영상 동영상 유튜브 youtube shorts 쇼츠 블로그 네이버 카페 티스토리 브런치 갤러리 커뮤니티 "
              "디시인사이드 클리앙 뽐뿌 공지사항 자격증 시험 실기 필기 학원 레슨 원데이 클래스 서울 부산 대구 인천 광주 대전 울산 경기 강남 "
              "수원 일산 분당 제주 무료 가격 비용 견적 업체 전문 판매 할인 오늘 우리 정말 너무 어떻게 무엇 무엇을 알려 알아보기 알아보는 "
              "합니다 하나요 있나요 있는 없는 하기 되는 되나요 좋은 새로운 다양한 시작 시작하는 완성 공개 최신 모음 사용 사용법 활용 "
              "the and for how to of in 년 월 일 편 화 부 회 탄 단계 가지 있습니다 주세요 해주세요 알려주세요 그리고 대한 위한 통해 따른 "
              "없이 있을까요 할까요 이란 뜻 의미 특징 장단점 선택 고르는 배우는 배우기 제작 작업 시공 교체 수리".split())
END = re.compile(r"(습니다|네요|어요|아요|해요|세요|까요|나요|하는|되는|했던|하고|해서|에서|으로|부터|까지|에게|이나|라고|하면|한다|됩니다|입니다|인가요|은|는|을|를|의|에|도|와|과|로)$")


def learn(titles, known, per_field=12, min_titles=6, min_places=4):
    """titles = (분야, 세부 항목, 제목, 출처) 들. {분야: [새 검색어]} 를 돌려줌."""
    seen = collections.defaultdict(lambda: collections.defaultdict(lambda: (set(), set(), set())))
    spread = collections.defaultdict(set)
    for field, term, title, place in titles:
        words = re.findall(r"[가-힣A-Za-z0-9]+", title)
        for w in words:
            spread[w].add(field)
        for a, b in set(zip(words, words[1:])):
            if all(2 <= len(w) <= 8 and re.search("[가-힣]", w) and w not in GENERIC and not END.search(w) for w in (a, b)):
                t, p, s = seen[f"{a} {b}"][field]
                s.add(term)
                t.add(title)
                p.add(place)
    known = {k.replace(" ", "") for k in known}
    out = collections.defaultdict(list)
    for phrase, by in seen.items():
        field, (t, p, s) = max(by.items(), key=lambda x: len(x[1][0]))
        total = sum(len(x[0]) for x in by.values())
        a, b = phrase.split()
        if OFF_TOPIC.search(phrase):
            continue
        if len(t) < min_titles or len(p) < min_places or len(s) < 2 or len(t) < total * 0.7 or a + b in known or b + a in known:
            continue
        if min(len(spread[a]), len(spread[b])) > 8:     # 여러 분야에 두루 나오는 말끼리의 조합은 뺌
            continue
        out[field].append((len(p), phrase))
    return {f: [x for _, x in sorted(v, reverse=True)[:per_field]] for f, v in out.items()}


def place(url):
    p = up.urlsplit(url)
    return p.netloc + "/" + p.path.strip("/").split("/")[0] if "blog.naver" in p.netloc else p.netloc
