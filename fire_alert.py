# === [v3.1 S급상향알림 | v3.0 수도권RSS·네이버뉴스확장] 공식RSS 16개 + 네이버뉴스API + 주소확정통보 + 7일자동정리 + 수도권B급무음 ===
import calendar
import email.utils
import hashlib
import html
import json
import os
import re
import time
import urllib.parse
from datetime import datetime, timedelta, timezone

import feedparser
import gspread
import requests
from google import genai
from google.genai import types

VERSION_TAG = "v3.1 S급상향알림"

# 1. 보안 금고(Secrets)에서 설정값 불러오기
TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN", "").strip()
CHAT_ID = os.environ.get("CHAT_ID", "").strip()
GCP_SA_JSON = os.environ.get("GCP_SA_JSON", "").strip()
SHEET_ID = os.environ.get("SHEET_ID", "").strip()
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
KAKAO_REST_API_KEY = os.environ.get("KAKAO_REST_API_KEY", "").strip()
NAVER_CLIENT_ID = os.environ.get("NAVER_CLIENT_ID", "").strip()
NAVER_CLIENT_SECRET = os.environ.get("NAVER_CLIENT_SECRET", "").strip()
ENABLE_FIRE_AGENCY_API = False  # GitHub Actions 해외 러너 타임아웃 방지용 기본 비활성화

# 2. Gemini 모델 폴백 체인 (무료 한도·과부하 시 다음 모델로 자동 전환)
GEMINI_MODEL_CHAIN = [
    ("gemini-3.8-flash", "medium"),
    ("gemini-3.5-flash-lite", None),
]

# 3. 수집 범위, 알림 분리 및 7일 자동정리 설정
TIME_WINDOW_MINUTES = 180         # 최근 3시간 탐색
RECENT_INCIDENT_HOURS = 48        # 최근 48시간 시트 기록과 대조해 사건 중복 병합
MAX_RECENT_COMPARE = 60           # AI 중복 대조 시 전달할 최근 사건 최대 수
MAX_AI_CALLS_PER_RUN = 25         # 수집량 확장에 맞춰 1회 실행 최대 AI 분석 수 상향 (20 -> 25)
AI_CALL_DELAY_SECONDS = 3.0       # 분당 호출 제한(RPM) 보호용 간격(초)
SEND_TELEGRAM_FOR_B = False       # 전국 B급 전체 알림은 끔
SEND_TELEGRAM_FOR_B_CAPITAL = True  # 수도권(서울·인천·경기) B급만 무음 알림 켜기
RETENTION_DAYS = 7                # 발생 후 7일 경과 미수임 건 자동 삭제 기준(일)
PROTECTED_STATUS_KEYWORDS = ("선임", "수임", "계약", "진행", "보류")
ADDR_NOTIFIED_TAG = "[주소통보완료]"

# 수도권(서울·인천·경기) 판별 키워드 ('광주'는 광주광역시 오탐 방지를 위해 경기 광주로 명시)
CAPITAL_REGION_TOKENS = (
    "서울", "인천", "경기",
    "수원", "성남", "용인", "고양", "화성", "부천", "남양주", "안산", "평택",
    "안양", "시흥", "파주", "김포", "의정부", "하남", "광명", "군포", "양주",
    "오산", "이천", "안성", "구리", "의왕", "포천", "양평", "여주", "동두천",
    "과천", "가평", "연천", "경기 광주", "경기도 광주",
)

# 4. 네이버 뉴스 검색 API 키워드 (최신순 직수신)
NAVER_NEWS_QUERIES = [
    ("네이버·공장창고", "공장 화재"),
    ("네이버·상가건물", "상가 화재"),
    ("네이버·물류축사", "창고 화재"),
    ("네이버·공사산재", "공사현장 추락 사망"),
]

# 5. 구글 뉴스 RSS 확장 키워드 (화재 + 수도권 지역지 보완 + 공사현장 산재)
GOOGLE_SEARCH_EXCLUDE = "-점검 -예방 -간담회 -훈련 -캠페인 -지도방문 -협약 -베트남 -호찌민 -비대면진료"
GOOGLE_KEYWORD_GROUPS = [
    ("제조·공장", '(공장 OR 제조업체 OR 제조업 OR 산단 OR 공단 OR 작업장) (화재 OR 불 OR 전소 OR 완진) when:1d'),
    ("물류·창고", '(물류창고 OR 물류센터 OR 저온창고 OR 냉동창고 OR 자재창고 OR 창고) (화재 OR 불 OR 전소) when:1d'),
    ("상가·시장·식당", '(상가 OR 음식점 OR 식당 OR 전통시장 OR 시장 OR 점포 OR 마트) (화재 OR 불 OR 전소) when:1d'),
    ("숙박·다중·건물", '(숙박시설 OR 모텔 OR 호텔 OR 사우나 OR 요양원 OR 오피스텔 OR 상가주택 OR 건물) (화재 OR 불) when:1d'),
    ("축사·농업·태양광", '(축사 OR 돈사 OR 계사 OR 우사 OR 양계장 OR 비닐하우스 OR 태양광) (화재 OR 불) when:1d'),
    ("대형·폐기물·대응", '(폐기물 OR 재활용 OR 지식산업센터 OR "대응 1단계" OR "대응 2단계" OR 전소 OR 연소) 화재 when:1d'),
    ("수도권·지역지보완", '(화재 OR 불 OR 전소 OR 완진) (site:kyeonggi.com OR site:kyeongin.com OR site:incheonilbo.com OR site:joongboo.com) when:1d'),
    ("충청권·지역단신", '(대전 OR 세종 OR 충남 OR 충북 OR 천안 OR 청주 OR 아산 OR 음성 OR 진천 OR 당진 OR 서산) (화재 OR 불) when:1d'),
    ("지역지·뉴스1보완", '(화재 OR 전소 OR 완진) (site:joongdo.co.kr OR site:inews365.com OR site:news1.kr) when:1d'),
    ("공사현장·산재", '("건설현장" OR "공사장" OR "공사현장" OR "중대재해") (추락 OR 끼임 OR 감전 OR 붕괴 OR 매몰 OR 사망 OR 심정지) when:1d'),
]

# 6. 국내 주요 통신사·방송사·수도권·충청권 공식 RSS 직수신 목록 (총 16개)
DIRECT_RSS_FEEDS = [
    ("연합뉴스(최신)", "https://www.yna.co.kr/rss/news.xml"),
    ("연합뉴스(사회)", "https://www.yna.co.kr/rss/society.xml"),
    ("연합뉴스(전국)", "https://www.yna.co.kr/rss/local.xml"),
    ("연합뉴스TV(최신)", "https://www.yonhapnewstv.co.kr/browse/feed/"),
    ("뉴시스(속보)", "https://www.newsis.com/RSS/sokbo.xml"),
    ("뉴시스(사회)", "https://www.newsis.com/RSS/society.xml"),
    ("뉴시스(수도권)", "https://www.newsis.com/RSS/met.xml"),
    ("뉴시스(지방)", "https://www.newsis.com/RSS/whol.xml"),
    ("SBS(속보)", "https://news.sbs.co.kr/news/newsflashRssFeed.do"),
    ("노컷뉴스(전체)", "https://rss.nocutnews.co.kr/news/news.xml"),
    ("기호일보(수도권)", "https://www.kihoilbo.co.kr/rss/allArticle.xml"),
    ("인천신문(수도권)", "https://www.incheonnewspaper.com/rss/allArticle.xml"),
    ("대전일보(전체)", "https://www.daejonilbo.com/rss/allArticle.xml"),
    ("충청투데이(전체)", "https://www.cctoday.co.kr/rss/allArticle.xml"),
    ("동양일보(전체)", "https://www.dynews.co.kr/rss/allArticle.xml"),
    ("중부매일(전체)", "https://www.jbnews.com/rss/allArticle.xml"),
]

# 7. 1차 정밀 규칙 필터
TITLE_EXCLUDE_WORDS = [
    "점검", "예방", "간담회", "훈련", "캠페인", "지도방문", "정책소통",
    "안전수칙", "준수", "홍보", "교육", "협약", "MOU", "표창",
    "시상", "기부", "성금", "보험료", "특약", "조례", "법안", "위촉",
    "취임", "인사", "부고", "모집", "채용", "컨설팅", "화재안전",
    "소방서장", "소방본부장", "안전점검", "현장점검", "예방수칙",
    "징역", "집행유예", "기소", "송치", "선고", "항소", "배상 판결",
    "국정감사", "추모", "주기", "백서", "통계", "전년 대비",
    "지원사업", "무상 보급", "소화기 전달", "의용소방대", "소방안전대책", "경진대회",
    "삼성화재", "메리츠화재", "흥국화재",
    "비대면진료", "비만약", "처방", "약국",
    "베트남", "호찌민", "하노이", "다낭", "미국", "중국", "일본", "유럽", "필리핀", "태국", "인도네시아",
]

# (?<!문)화재: '문화재', '문화재단' 오탐 차단
FIRE_SIGNAL_REGEX = re.compile(
    r"(?<!문)화재|전소|반소|완진|화마|불길|발화|방화|실화|소실|불타|연소\s*확대|"
    r"대응\s*[123]단계|큰불|불나|불났|불\s*(?:나|났|번져|번지|타|탄|꺼)|"
    r"불이\s*(?:나|났|번져|번지)|"
    r"(?:공장|창고|상가|건물|주택|축사|돈사|계사|우사|양계장|시장|식당|음식점|점포|모텔|호텔|아파트|빌라|하우스|작업장|물류|센터|산단|공단|시설|서|에|로|내)\s*불(?:$|[^가-힣])"
)

# 공사현장·작업장 산업재해 신호어
INDUSTRIAL_SIGNAL_REGEX = re.compile(
    r"(?:건설현장|공사장|공사현장|신축\s*현장|철거\s*현장|작업장|공장).{0,20}(?:추락|끼임|감전|질식|매몰|압사|붕괴|사망|심정지|중상|부상|사고)|"
    r"(?:추락|끼임|감전|질식|매몰|압사|붕괴).{0,20}(?:근로자|작업자|노동자|인부|현장|사망|심정지)|"
    r"중대재해|산업재해|산재\s*사망"
)

# 상호·건물 단서 없이 일반 업종명만 들어온 경우 오매칭 차단용
GENERIC_PLACE_WORDS = {
    "공장", "창고", "물류창고", "물류센터", "상가", "건물", "주택", "단독주택",
    "다가구주택", "아파트", "빌라", "원룸", "식당", "음식점", "점포", "시장",
    "모텔", "호텔", "숙박시설", "축사", "돈사", "계사", "우사", "비닐하우스",
    "공사장", "공사현장", "건설현장", "작업장", "복합건물", "특수시설", "기타", "화재", "산재",
}

PRECISE_ADDR_REGEX = re.compile(r"(?:로|길)\s*\d+|(?:동|리|가)\s*\d+(?:-\d+)?")
ADMIN_TOKEN_REGEX = re.compile(r"([가-힣]{2,}(?:시|군|구))")
MEMO_ID_REGEX = re.compile(r"#([a-f0-9]{12})")

# 업데이트_이력 탭 동기화 설정
HISTORY_SHEET_NAME = "업데이트_이력"
MEMO_FOLLOWUP_REGEX = re.compile(
    r"^\[후속 (\d{2})/(\d{2}) (\d{2}:\d{2}) #([a-f0-9]{12})\][ \t]*(.*)$", re.MULTILINE
)
HISTORY_FIELD_RULES = [
    ("진화상태", r"완진|초진|진화|진압|잔불|불길|대응 ?[123]단계"),
    ("인명·피해규모", r"사망|숨|부상|경상|중상|연기 ?흡입|대피|구조|이송|인명|심정지|실종|전소|소실|폐사|\d+동"),
    ("재산피해", r"재산 ?피해|피해액|\d ?(?:억|만|천만) ?\d*[^,.]{0,6}원"),
    ("원인·감식", r"원인|감식|추정|발화|합선|누전|방화|실화"),
    ("수사·행정·정정", r"수사|경찰|입건|체포|구속|노동부|작업중지|중대재해|정정|혐의"),
    ("상세위치·대응", r"위치|소재|시각|시간\(|헬기|재난문자|통제|우회|장비|인력"),
]

KST = timezone(timedelta(hours=9))
HTTP_HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; PersonalFireMonitor/3.0)"}

SYSTEM_INSTRUCTION = """당신은 10년 경력의 한국 재물·배상책임 손해사정사 실무 보좌 AI입니다.
입력된 [신규 기사]와 [최근 48시간 시트에 등록된 사건 목록]을 정밀하게 추론하여 아래 항목을 판별하세요.

[1. 실제 신규 국내 화재 또는 공사현장 산재 여부]
- 소방서·고용노동부·지자체의 예방, 안전점검, 현장지도, 간담회, 훈련, 캠페인, 지원사업 보도자료는 is_real_recent_incident=false
- 과거 재판·판결·기소·보상합의·추모·통계 기사, 해외 사고, 의료·비대면진료 문맥, 단순 쓰레기/들불/단독차량/무피해 산불은 false

[2. 사건 중복 병합 판정]
- 동일 시·군·구의 같은 시설군·현장·피해 규모 사건이면 duplicate_of_id에 기존 ID를 적으세요.
- 유의미한 새 정보가 있으면 has_meaningful_update=true, update_note에 새 정보만 한 줄 요약하세요.
- 기존 사건의 후속 기사라도 grade는 기존 등급을 따르지 말고, 이 기사로 확인된 최신 피해 규모를 기준으로 [4]에 따라 새로 판정하세요.

[3. 주소·상호 단서(place_query) 추출 원칙 — 매우 중요]
- 기사에 특정 상호명, 공장명, 건물명, 아파트명, 산업단지명, 도로명(OO로/OO길), 지번이 언급된 경우에만 place_query에 정확히 적으세요.
- 기사에서 상호·건물명·도로명 단서가 전혀 없고 단순히 "OO시 공장 화재"처럼 일반 업종만 나온 경우에는 place_query를 반드시 빈 문자열("")로 두세요.

[4. 영업 우선순위 등급 (grade)]
- incident_type: "화재" 또는 "산재"
- "S": 대형 화재(대응 1단계 이상, 전소/반소, 5천만 원 이상, 인접 연소) 또는 공사현장 사망·중대재해·다수 사상·대형 붕괴
- "A": 중소형 공장·상가·식당·창고·축사·숙박시설 화재(초동 미상 포함) 또는 공사현장 중상·배상/근재 검토 대상
- "B": 주택·비닐하우스·소규모 점포·경미한 사건 (시트 적재용, 수도권은 무음 알림)
- "C": 제외

반드시 아래 JSON 형식으로만 응답하세요:
{
  "is_real_recent_incident": true 또는 false,
  "incident_type": "화재" 또는 "산재",
  "is_commercial_target": true 또는 false,
  "duplicate_of_id": "기존 사건 ID 또는 빈 문자열",
  "has_meaningful_update": true 또는 false,
  "update_note": "중복 사건에 덧붙일 새 핵심 정보 (없으면 빈 문자열)",
  "grade": "S" 또는 "A" 또는 "B" 또는 "C",
  "region": "시·도 시·군·구 읍·면·동·도로명 (모르면 빈 문자열)",
  "place_query": "특정 상호·공장명·건물명·산단명·도로명 (일반 업종만 있으면 반드시 빈 문자열)",
  "facility_type": "공장/물류창고/상가/축사/주택/복합건물/공사현장/특수시설/기타 중 하나",
  "estimated_damage": "추정 피해액, 소실 규모 또는 사상자 규모 (모르면 미상)",
  "liability_issue": "인접 연소·원청/하청 배상책임·근재/중대재해 쟁점 (없으면 없음)",
  "status": "진행중/초진/완진/조사중/미상 중 하나",
  "summary": "영업 참고 핵심 한 줄 요약 (한국어 65자 이내)",
  "reason": "판정 근거 한 문장"
}
"""


def validate_env():
    missing = [
        name for name, val in [
            ("TELEGRAM_TOKEN", TELEGRAM_TOKEN),
            ("CHAT_ID", CHAT_ID),
            ("GCP_SA_JSON", GCP_SA_JSON),
            ("SHEET_ID", SHEET_ID),
            ("GEMINI_API_KEY", GEMINI_API_KEY),
        ]
        if not val
    ]
    if missing:
        raise ValueError(f"Secrets 누락: {', '.join(missing)}")


def get_worksheet(max_retries=3):
    creds_dict = json.loads(GCP_SA_JSON)
    last_err = None
    for attempt in range(1, max_retries + 1):
        try:
            gc = gspread.service_account_from_dict(creds_dict)
            sh = gc.open_by_key(SHEET_ID)
            return sh.worksheet("화재현황")
        except Exception as e:
            last_err = e
            if attempt < max_retries:
                time.sleep(attempt * 3)
    raise last_err


def send_telegram(message, silent=False):
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    res = requests.post(
        url,
        data={
            "chat_id": CHAT_ID,
            "text": message,
            "disable_notification": silent,
            "disable_web_page_preview": True,
        },
        timeout=10,
    )
    res.raise_for_status()


def send_confirmed_address_alert(title, confirmed_addr, phone, link, silent=False):
    """후속 보강으로 상세주소가 새로 확정된 경우 텔레그램 1회 통보"""
    map_q = urllib.parse.quote(confirmed_addr)
    phone_line = f"📞 추정 연락처: {phone}\n" if phone else ""
    msg = (
        f"📍 [주소 확정 통보]\n\n"
        f"📌 사건: {title}\n"
        f"🏠 확정 주소: {confirmed_addr}\n"
        f"{phone_line}"
        f"🗺️ 네이버지도: https://map.naver.com/p/search/{map_q}\n"
        f"🗺️ 카카오맵: https://map.kakao.com/?q={map_q}\n"
        f"🔗 관련 기사: {link}"
    )
    send_telegram(msg, silent=silent)


def raise_grade_to_s(text):
    """제목·키워드 맨 앞의 [A급…], [B급…] 표시를 [S급…]으로 바꾼다. 이미 S급이거나 표시가 없으면 그대로 둔다."""
    return re.sub(r"^\[[AB]급", "[S급", text or "")


def send_grade_raised_alert(target, note, damage, article):
    """작게 보도된 사건이 후속 기사에서 S급으로 커졌을 때 텔레그램 1회 재통보"""
    region = target["region"]
    phone_line = f"📞 추정 연락처: {target['phone']}\n" if target.get("phone") else ""
    map_line = (
        f"🗺️ 네이버지도: https://map.naver.com/p/search/{urllib.parse.quote(region)}\n"
        if region and region != "지역 미상"
        else ""
    )
    send_telegram(
        f"🚨 [S급으로 상향 · 피해 확대]\n\n"
        f"📌 처음 알림: {target['title']}\n"
        f"📍 지역/주소: {region or '미상'}\n"
        f"{phone_line}"
        f"{map_line}"
        f"💥 피해·규모: {damage}\n"
        f"📝 새 내용: {note}\n"
        f"📰 후속 기사: {article['title']}\n"
        f"🔗 링크: {article['link']}\n\n"
        f"※ 두 제목이 서로 다른 화재로 보이면 잘못 묶인 것이니 기사를 확인하세요."
    )


def clean_html(raw_text):
    text = html.unescape(raw_text or "")
    text = re.sub(r"<[^>]+>", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def is_precise_address(addr):
    return bool(PRECISE_ADDR_REGEX.search(addr or ""))


def is_capital_region(region, title=""):
    text = f"{region or ''} {title or ''}"
    return any(tok in text for tok in CAPITAL_REGION_TOKENS)


def is_specific_place_query(place_query):
    q = (place_query or "").strip()
    if len(q) < 2 or q in GENERIC_PLACE_WORDS:
        return False
    return True


def region_matches(raw_region, candidate_addr):
    """검색된 주소가 기사 속 시·군·구와 일치하는지 검증해 타지역 오매칭을 차단"""
    if not candidate_addr:
        return False
    if not raw_region or raw_region == "지역 미상":
        return True
    admin_tokens = ADMIN_TOKEN_REGEX.findall(raw_region)
    if admin_tokens:
        for tok in admin_tokens:
            stem = tok[:-1] if len(tok) >= 3 else tok
            if stem and stem in candidate_addr:
                return True
        return False
    first_tok = raw_region.split()[0]
    return first_tok[:2] in candidate_addr


def search_kakao_local(query, raw_region):
    if not KAKAO_REST_API_KEY or not query:
        return "", "", ""
    headers = {"Authorization": f"KakaoAK {KAKAO_REST_API_KEY}"}
    try:
        resp = requests.get(
            "https://dapi.kakao.com/v2/local/search/keyword.json",
            headers=headers,
            params={"query": query, "size": 5},
            timeout=8,
        )
        if resp.status_code != 200:
            return "", "", ""
        for doc in (resp.json().get("documents") or []):
            road_addr = (doc.get("road_address_name") or "").strip()
            lot_addr = (doc.get("address_name") or "").strip()
            best_addr = road_addr or lot_addr
            if not region_matches(raw_region, best_addr):
                continue
            place_name = (doc.get("place_name") or "").strip()
            phone = (doc.get("phone") or "").strip()
            return best_addr, place_name, phone
    except Exception as e:
        print(f"[카카오 로컬 오류] {query}: {e}")
    return "", "", ""


def search_naver_local(query, raw_region):
    if not (NAVER_CLIENT_ID and NAVER_CLIENT_SECRET) or not query:
        return "", "", ""
    headers = {
        "X-Naver-Client-Id": NAVER_CLIENT_ID,
        "X-Naver-Client-Secret": NAVER_CLIENT_SECRET,
    }
    try:
        resp = requests.get(
            "https://openapi.naver.com/v1/search/local.json",
            headers=headers,
            params={"query": query, "display": 5, "sort": "random"},
            timeout=8,
        )
        if resp.status_code != 200:
            return "", "", ""
        for item in (resp.json().get("items") or []):
            road_addr = (item.get("roadAddress") or "").strip()
            lot_addr = (item.get("address") or "").strip()
            best_addr = road_addr or lot_addr
            if not region_matches(raw_region, best_addr):
                continue
            place_name = clean_html(item.get("title") or "")
            phone = (item.get("telephone") or "").strip()
            return best_addr, place_name, phone
    except Exception as e:
        print(f"[네이버 지역검색 오류] {query}: {e}")
    return "", "", ""


def enrich_address_chain(raw_region, place_query):
    """
    1단계: 카카오 로컬 -> 2단계: 네이버 지역 검색 연쇄 보강
    반환값: (보강된 주소/상호, 연락처, 명확한 주소 확정 여부)
    """
    clean_region = (raw_region or "").strip()
    if not clean_region:
        clean_region = "지역 미상"

    if not is_specific_place_query(place_query):
        return clean_region, "", is_precise_address(clean_region)

    queries = []
    if clean_region != "지역 미상":
        queries.append(f"{clean_region} {place_query}".strip())
    queries.append(place_query.strip())

    best_addr, best_name, best_phone = "", "", ""

    for q in queries:
        k_addr, k_name, k_phone = search_kakao_local(q, clean_region)
        if k_addr:
            best_addr, best_name, best_phone = k_addr, k_name, k_phone
            break

    if (not is_precise_address(best_addr)) or (not best_phone):
        for q in queries:
            n_addr, n_name, n_phone = search_naver_local(q, clean_region)
            if not n_addr and not n_phone:
                continue
            if (not is_precise_address(best_addr)) and n_addr:
                best_addr = n_addr
                if not best_name and n_name:
                    best_name = n_name
            if (not best_phone) and n_phone:
                best_phone = n_phone
            if is_precise_address(best_addr) and best_phone:
                break

    if best_addr:
        final_region = f"{best_addr} ({best_name})" if (best_name and best_name not in best_addr) else best_addr
        return final_region, best_phone, is_precise_address(best_addr)

    return clean_region, best_phone, is_precise_address(clean_region)


def normalize_title(title):
    t = re.sub(r"\s*[-|·]\s*[^-|·]{2,20}$", "", title or "")
    t = re.sub(r"\[[^\]]{1,12}\]", "", t)
    t = re.sub(r"[^가-힣a-zA-Z0-9]", "", t)
    return t.lower()


def passes_rule_filter(title):
    for bad in TITLE_EXCLUDE_WORDS:
        if bad in title:
            return False, f"제외어({bad})"
    if FIRE_SIGNAL_REGEX.search(title):
        return True, "화재통과"
    if INDUSTRIAL_SIGNAL_REGEX.search(title):
        return True, "산재통과"
    return False, "신호어 없음"


def parse_rfc822_utc(raw_date, default_tz=timezone.utc):
    if not raw_date:
        return None
    try:
        dt = email.utils.parsedate_to_datetime(raw_date)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=default_tz)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


def parse_entry_pub_utc(entry, default_tz=timezone.utc):
    raw_date = getattr(entry, "published", None) or getattr(entry, "updated", None)
    dt = parse_rfc822_utc(raw_date, default_tz=default_tz)
    if dt:
        return dt
    parsed = getattr(entry, "published_parsed", None) or getattr(entry, "updated_parsed", None)
    if parsed:
        return datetime.fromtimestamp(calendar.timegm(parsed), tz=timezone.utc)
    return None


def parse_sheet_dt_kst(dt_str):
    s = (dt_str or "").strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(s, fmt).replace(tzinfo=KST)
        except ValueError:
            continue
    return None


def fetch_rss_entries(url):
    res = requests.get(url, headers=HTTP_HEADERS, timeout=12)
    res.raise_for_status()
    return feedparser.parse(res.content).entries


def load_sheet_state(ws, now_kst):
    all_rows = ws.get_all_values()
    existing_ids = set()
    existing_urls = set()
    recent_incidents = []
    cutoff_kst = now_kst - timedelta(hours=RECENT_INCIDENT_HOURS)

    for row_num, raw_row in enumerate(all_rows[1:], start=2):
        row = raw_row + [""] * max(0, 9 - len(raw_row))
        item_id = row[0].strip()
        if not item_id or item_id == "SAMPLE001":
            continue

        existing_ids.add(item_id)
        if row[4].strip():
            existing_urls.add(row[4].strip())

        memo_text = row[8].strip()
        for merged_id in MEMO_ID_REGEX.findall(memo_text):
            existing_ids.add(merged_id)

        row_dt = parse_sheet_dt_kst(row[1])
        if not row_dt:
            continue

        if row_dt >= cutoff_kst:
            recent_incidents.append({
                "row_num": row_num,
                "id": item_id,
                "time": row[1].strip(),
                "keyword": row[2].strip(),
                "title": row[3].strip(),
                "region": row[5].strip(),
                "phone": row[7].strip(),
                "memo": memo_text,
            })

    return existing_ids, existing_urls, recent_incidents


def collect_direct_press_rss(cutoff_utc):
    collected = []
    ok_feeds = 0
    for source_name, rss_url in DIRECT_RSS_FEEDS:
        try:
            entries = fetch_rss_entries(rss_url)
            ok_feeds += 1
        except Exception as e:
            print(f"[언론사 RSS 오류] {source_name}: {e}")
            continue
        for entry in entries:
            pub_utc = parse_entry_pub_utc(entry, default_tz=KST)
            if not pub_utc or pub_utc < cutoff_utc:
                continue
            title = clean_html(getattr(entry, "title", ""))
            link = (getattr(entry, "link", "") or "").strip()
            if not title or not link:
                continue
            collected.append({
                "source": source_name,
                "keyword": "언론사직수신",
                "title": title,
                "summary": clean_html(getattr(entry, "summary", "")),
                "link": link,
                "pub_utc": pub_utc,
            })
    print(f"[언론사 RSS] {ok_feeds}/{len(DIRECT_RSS_FEEDS)}개 정상 수신 / 최근 {TIME_WINDOW_MINUTES}분 전체 {len(collected)}건")
    return collected


def collect_naver_news_api(cutoff_utc):
    """네이버 뉴스 검색 API(최신순) 수집 — 권한 미활성화 시 안전하게 건너뜀"""
    if not (NAVER_CLIENT_ID and NAVER_CLIENT_SECRET):
        return []

    headers = {
        "X-Naver-Client-Id": NAVER_CLIENT_ID,
        "X-Naver-Client-Secret": NAVER_CLIENT_SECRET,
    }
    collected = []
    ok_queries = 0

    for label, query in NAVER_NEWS_QUERIES:
        try:
            resp = requests.get(
                "https://openapi.naver.com/v1/search/news.json",
                headers=headers,
                params={"query": query, "display": 30, "sort": "date"},
                timeout=10,
            )
            if resp.status_code in (401, 403):
                print(f"[네이버 뉴스 API 건너뜀] 권한 미활성화(HTTP {resp.status_code}) -> RSS 수집만 진행")
                return []
            if resp.status_code != 200:
                print(f"[네이버 뉴스 API 오류] {label}: HTTP {resp.status_code}")
                continue

            ok_queries += 1
            for item in (resp.json().get("items") or []):
                pub_utc = parse_rfc822_utc(item.get("pubDate"), default_tz=KST)
                if not pub_utc or pub_utc < cutoff_utc:
                    continue
                title = clean_html(item.get("title", ""))
                link = (item.get("originallink") or item.get("link") or "").strip()
                if not title or not link:
                    continue
                collected.append({
                    "source": "네이버뉴스API",
                    "keyword": label,
                    "title": title,
                    "summary": clean_html(item.get("description", "")),
                    "link": link,
                    "pub_utc": pub_utc,
                })
        except Exception as e:
            print(f"[네이버 뉴스 API 오류] {label}: {e}")
            continue
        time.sleep(0.3)

    print(f"[네이버 뉴스 API] {ok_queries}/{len(NAVER_NEWS_QUERIES)}개 조회 / 최근 {TIME_WINDOW_MINUTES}분 원시 기사 {len(collected)}건")
    return collected


def collect_google_rss(cutoff_utc):
    collected = []
    for group_name, group_query in GOOGLE_KEYWORD_GROUPS:
        full_query = f"{group_query} {GOOGLE_SEARCH_EXCLUDE}"
        rss_url = (
            f"https://news.google.com/rss/search?"
            f"q={urllib.parse.quote(full_query)}&hl=ko&gl=KR&ceid=KR:ko"
        )
        try:
            entries = fetch_rss_entries(rss_url)
        except Exception as e:
            print(f"[구글 RSS 오류] {group_name}: {e}")
            continue
        for entry in entries:
            pub_utc = parse_entry_pub_utc(entry, default_tz=timezone.utc)
            if not pub_utc or pub_utc < cutoff_utc:
                continue
            title = clean_html(getattr(entry, "title", ""))
            link = (getattr(entry, "link", "") or "").strip()
            if not title or not link:
                continue
            collected.append({
                "source": "구글RSS",
                "keyword": group_name,
                "title": title,
                "summary": clean_html(getattr(entry, "summary", "")),
                "link": link,
                "pub_utc": pub_utc,
            })
        time.sleep(1.2)
    print(f"[구글 RSS] {len(GOOGLE_KEYWORD_GROUPS)}개 그룹 / 최근 {TIME_WINDOW_MINUTES}분 원시 기사 {len(collected)}건")
    return collected


def call_gemini_once(client, model_name, prompt, thinking_level=None):
    cfg_kwargs = {
        "system_instruction": SYSTEM_INSTRUCTION,
        "response_mime_type": "application/json",
        "max_output_tokens": 8192,
    }
    if thinking_level:
        cfg_kwargs["thinking_config"] = types.ThinkingConfig(thinking_level=thinking_level)
    response = client.models.generate_content(
        model=model_name,
        contents=prompt,
        config=types.GenerateContentConfig(**cfg_kwargs),
    )
    text = (response.text or "").strip()
    if not text:
        raise ValueError("응답 텍스트가 비어 있음")
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.DOTALL).strip()
    return json.loads(text)


def analyze_article_with_gemini(client, article, recent_incidents, now_kst_str, exhausted_models):
    pub_kst_str = article["pub_utc"].astimezone(KST).strftime("%Y-%m-%d %H:%M:%S")
    lines = [
        f"- ID:{inc['id']} | 시각:{inc['time']} | 지역:{inc['region'] or '미상'} | 제목:{inc['title']} | 메모:{inc['memo'][:120]}"
        for inc in recent_incidents[-MAX_RECENT_COMPARE:]
    ]
    recent_block = "\n".join(lines) if lines else "(없음)"

    prompt = (
        f"현재 한국 시각: {now_kst_str}\n\n"
        f"[최근 48시간 시트에 등록된 사건 목록]\n{recent_block}\n\n"
        f"[신규 분석 대상 기사]\n"
        f"- 출처: {article['source']} (분류: {article['keyword']})\n"
        f"- 발행시각: {pub_kst_str}\n"
        f"- 제목: {article['title']}\n"
        f"- 본문요약: {article['summary'][:600]}\n\n"
        "위 기사를 판별하고 중복 병합 여부, 특정 상호·건물명(place_query), 등급(S/A/B/C)을 JSON으로 답하세요."
    )

    last_err = None
    for model_name, level in GEMINI_MODEL_CHAIN:
        if model_name in exhausted_models:
            continue
        try:
            return call_gemini_once(client, model_name, prompt, level)
        except Exception as e:
            last_err = e
            err_str = str(e)
            if "429" in err_str and ("PerDay" in err_str or "free_tier_requests" in err_str):
                exhausted_models.add(model_name)
            else:
                time.sleep(2.0)
    raise RuntimeError(f"사용 가능한 모든 Gemini 모델 실패: {last_err}")


def extract_appended_row_num(append_resp):
    try:
        updated_range = append_resp.get("updates", {}).get("updatedRange", "")
        m = re.search(r"(\d+)$", updated_range)
        return int(m.group(1)) if m else None
    except Exception:
        return None


def as_sheet_text(value):
    """USER_ENTERED 입력에서 숫자·수식으로 바뀌지 않도록 텍스트로 고정 (예: 9579251380e9)"""
    s = str(value or "")
    return f"'{s}" if s else ""


def classify_history_fields(note):
    names = [name for name, pattern in HISTORY_FIELD_RULES if re.search(pattern, note)]
    return "·".join(names) if names else "후속보도"


def infer_followup_datetime(month, day, hhmm, incident_dt):
    """메모에는 연도가 없으므로 사고 발생일에 가장 가까운 연도를 고른다 (연말·연초 대응)"""
    candidates = []
    for year in (incident_dt.year - 1, incident_dt.year, incident_dt.year + 1):
        try:
            candidates.append(datetime.strptime(f"{year}-{month}-{day} {hhmm}", "%Y-%m-%d %H:%M").replace(tzinfo=KST))
        except ValueError:
            continue
    return min(candidates, key=lambda dt: abs(dt - incident_dt)) if candidates else None


def build_missing_history_rows(status_rows, history_rows):
    """화재현황 메모의 [후속 ...] 줄 중 업데이트_이력에 없는 것만 이력 행으로 만든다 (기사 ID 기준 중복 방지)"""
    recorded_ids = set()
    for row in history_rows[1:]:
        if len(row) > 8:
            recorded_ids.update(re.findall(r"\b[a-f0-9]{12}\b", row[8]))

    pending = []
    for row_num, raw_row in enumerate(status_rows[1:], start=2):
        row = raw_row + [""] * max(0, 9 - len(raw_row))
        item_id = row[0].strip()
        incident_dt = parse_sheet_dt_kst(row[1])
        if not item_id or item_id == "SAMPLE001" or not incident_dt:
            continue

        memo = row[8]
        first_line = memo.split("\n", 1)[0]
        status_m = re.search(r"상태:([^|\n]+)", first_line)
        damage_m = re.search(r"피해:([^|\n]+)", first_line)
        before = " / ".join(
            part for part in (
                f"상태:{status_m.group(1).strip()}" if status_m else "",
                f"피해:{damage_m.group(1).strip()}" if damage_m else "",
            ) if part
        )
        title = re.sub(r"^\[[^\]]*급[^\]]*\]\s*", "", row[3].strip())
        title = re.sub(r"\s+-\s+[^-]{2,20}$", "", title)

        for month, day, hhmm, article_id, note in MEMO_FOLLOWUP_REGEX.findall(memo):
            if article_id in recorded_ids:
                continue
            followup_dt = infer_followup_datetime(month, day, hhmm, incident_dt)
            if not followup_dt:
                continue
            recorded_ids.add(article_id)
            note = note.replace(ADDR_NOTIFIED_TAG, "").strip()
            pending.append((followup_dt, [
                as_sheet_text(item_id),
                as_sheet_text(title),
                as_sheet_text(row[5].strip()),
                "후속업데이트",
                followup_dt.strftime("%Y-%m-%d %H:%M:%S"),
                classify_history_fields(note),
                as_sheet_text(before),
                as_sheet_text(note),
                as_sheet_text(article_id),
                row_num,
            ]))

    pending.sort(key=lambda item: item[0])
    return [row for _, row in pending]


def sync_update_history(ws):
    """메모와 이력 탭을 대조해 빠진 후속을 한 번에 추가한다. 성공하면 True."""
    try:
        history_ws = ws.spreadsheet.worksheet(HISTORY_SHEET_NAME)
        new_rows = build_missing_history_rows(ws.get_all_values(), history_ws.get_all_values())
        if new_rows:
            history_ws.append_rows(new_rows, value_input_option="USER_ENTERED", table_range="A1:J1")
        print(f"[이력 동기화] {HISTORY_SHEET_NAME} 추가 {len(new_rows)}건")
        return True
    except Exception as e:
        print(f"[이력 동기화 실패] {type(e).__name__}: {e}")
        return False


def mark_keyword_followup(keyword_text):
    if "후속" in keyword_text:
        return keyword_text
    if "·최초]" in keyword_text:
        return keyword_text.replace("·최초]", "·최초+후속]")
    if "]" in keyword_text:
        return keyword_text.replace("]", "·후속]", 1)
    return f"[후속] {keyword_text}"


def process_fire_news(ws, existing_ids, existing_urls, recent_incidents, now_utc):
    cutoff_utc = now_utc - timedelta(minutes=TIME_WINDOW_MINUTES)
    now_kst_str = now_utc.astimezone(KST).strftime("%Y-%m-%d %H:%M:%S")

    raw_articles = (
        collect_direct_press_rss(cutoff_utc)
        + collect_naver_news_api(cutoff_utc)
        + collect_google_rss(cutoff_utc)
    )
    priority_map = {"구글RSS": 2, "네이버뉴스API": 1}
    raw_articles.sort(key=lambda x: (priority_map.get(x["source"], 0), -x["pub_utc"].timestamp()))

    candidates = []
    seen_urls = set(existing_urls)
    seen_norm_titles = set()
    rule_blocked = 0

    for art in raw_articles:
        link = art["link"]
        item_id = hashlib.md5(link.encode("utf-8")).hexdigest()[:12]
        norm_t = normalize_title(art["title"])

        if item_id in existing_ids or link in seen_urls or (norm_t and norm_t in seen_norm_titles):
            continue

        ok, _ = passes_rule_filter(art["title"])
        if not ok:
            rule_blocked += 1
            continue

        seen_urls.add(link)
        if norm_t:
            seen_norm_titles.add(norm_t)
        art["item_id"] = item_id
        candidates.append(art)

    print(f"[1차 필터 완료] 원시 {len(raw_articles)}건 -> AI 분석 후보 {len(candidates)}건 (규칙 차단 {rule_blocked}건)")
    if not candidates:
        print(f"[{VERSION_TAG} 수집 완료] 신규 0건")
        return

    client = genai.Client(api_key=GEMINI_API_KEY)
    recent_map = {inc["id"]: inc for inc in recent_incidents}
    exhausted_models = set()

    added_count = 0
    merged_updated = 0
    merged_skipped = 0
    ai_blocked = 0
    addr_enriched_count = 0
    addr_notified_count = 0
    grade_raised_count = 0

    for idx, art in enumerate(candidates[:MAX_AI_CALLS_PER_RUN]):
        if len(exhausted_models) >= len(GEMINI_MODEL_CHAIN):
            break
        if idx > 0:
            time.sleep(AI_CALL_DELAY_SECONDS)

        try:
            result = analyze_article_with_gemini(client, art, recent_incidents, now_kst_str, exhausted_models)
        except Exception as e:
            print(f"[AI 오류] 건너뜀: {e} | {art['title']}")
            continue

        is_real = bool(result.get("is_real_recent_incident"))
        incident_type = str(result.get("incident_type", "화재")).strip()
        if incident_type not in ("화재", "산재"):
            incident_type = "화재"
        grade = str(result.get("grade", "C")).strip().upper()
        reason = str(result.get("reason", "")).strip()

        if (not is_real) or grade not in ("S", "A", "B"):
            ai_blocked += 1
            continue

        kst_str = art["pub_utc"].astimezone(KST).strftime("%Y-%m-%d %H:%M:%S")
        kst_hhmm = art["pub_utc"].astimezone(KST).strftime("%m/%d %H:%M")
        place_query = str(result.get("place_query", "")).strip()
        facility = str(result.get("facility_type", "")).strip() or art["keyword"]

        # (A) 기존 사건 후속 병합 + 주소 확정 시 텔레그램 1회 통보
        dup_id = str(result.get("duplicate_of_id", "")).strip()
        if dup_id and dup_id in recent_map:
            target = recent_map[dup_id]
            has_update = bool(result.get("has_meaningful_update"))
            update_note = str(result.get("update_note", "")).strip()

            old_region = target["region"]
            old_was_precise = is_precise_address(old_region)
            newly_confirmed_addr = False

            new_raw_region = str(result.get("region", "")).strip() or old_region
            if target.get("row_num") and (not old_was_precise or not target.get("phone")):
                enriched_region, enriched_phone, precise = enrich_address_chain(new_raw_region, place_query)
                if enriched_region and (
                    (precise and not old_was_precise)
                    or (not old_region or old_region == "지역 미상")
                    or (len(enriched_region) > len(old_region) and region_matches(old_region, enriched_region))
                ):
                    ws.update_cell(target["row_num"], 6, enriched_region)
                    target["region"] = enriched_region
                    addr_enriched_count += 1
                    print(f"[후속 주소 보강] {dup_id} -> {enriched_region}")
                    if precise and not old_was_precise:
                        newly_confirmed_addr = True
                if enriched_phone and not target.get("phone"):
                    ws.update_cell(target["row_num"], 8, enriched_phone)
                    target["phone"] = enriched_phone

            memo_changed = False
            new_memo = target["memo"]

            # 후속 기사에서 S급으로 커진 사건은 1회 재통보 (제목이 [S급]으로 바뀌므로 반복되지 않음)
            raised_title = raise_grade_to_s(target["title"])
            if grade == "S" and target.get("row_num") and raised_title != target["title"]:
                damage_now = str(result.get("estimated_damage", "")).strip() or "미상"
                update_note = update_note or str(result.get("summary", "")).strip() or f"피해 확대: {damage_now}"
                update_note = re.sub(r"\s+", " ", update_note)
                try:
                    send_grade_raised_alert(target, update_note, damage_now, art)
                except Exception as e:
                    # 오류 문구에 텔레그램 토큰이 든 주소가 섞일 수 있어 종류만 남긴다. 기사를 기록하지 않아 다음 실행에서 다시 시도한다.
                    print(f"[S급 상향 통보 실패] {dup_id}: {type(e).__name__} (다음 실행에서 재시도)")
                    continue
                ws.update_cell(target["row_num"], 4, raised_title)
                target["title"] = raised_title
                raised_kw = raise_grade_to_s(target["keyword"])
                if raised_kw != target["keyword"]:
                    ws.update_cell(target["row_num"], 3, raised_kw)
                    target["keyword"] = raised_kw
                has_update = True
                grade_raised_count += 1
                if newly_confirmed_addr:  # 확정 주소를 이미 함께 알렸으므로 주소 통보는 따로 보내지 않음
                    newly_confirmed_addr = False
                    if ADDR_NOTIFIED_TAG not in new_memo:
                        new_memo = f"{new_memo} {ADDR_NOTIFIED_TAG}".strip()
                        memo_changed = True
                print(f"[S급 상향 통보 발송] {dup_id} <- {update_note}")

            if has_update and update_note and target.get("row_num") and (f"#{art['item_id']}" not in new_memo):
                new_memo = f"{new_memo}\n[후속 {kst_hhmm} #{art['item_id']}] {update_note}".strip()
                memo_changed = True

                new_kw = mark_keyword_followup(target["keyword"])
                if new_kw != target["keyword"]:
                    ws.update_cell(target["row_num"], 3, new_kw)
                    target["keyword"] = new_kw

                merged_updated += 1
                print(f"[사건 병합 업데이트(시트만 반영)] {dup_id} <- {update_note}")
            else:
                merged_skipped += 1

            is_sa_target = any(tag in target["title"] for tag in ("[S급", "[A급")) or grade in ("S", "A")
            is_capital_b_target = (not is_sa_target) and SEND_TELEGRAM_FOR_B_CAPITAL and is_capital_region(target["region"], target["title"])
            if newly_confirmed_addr and (is_sa_target or is_capital_b_target) and (ADDR_NOTIFIED_TAG not in new_memo) and target.get("row_num"):
                send_confirmed_address_alert(
                    target["title"],
                    target["region"],
                    target.get("phone", ""),
                    art["link"],
                    silent=(not is_sa_target),
                )
                new_memo = f"{new_memo} {ADDR_NOTIFIED_TAG}".strip()
                memo_changed = True
                addr_notified_count += 1
                print(f"[주소 확정 통보 발송] {dup_id} -> {target['region']}")

            if memo_changed and target.get("row_num"):
                ws.update_cell(target["row_num"], 9, new_memo)
                target["memo"] = new_memo

            existing_urls.add(art["link"])
            existing_ids.add(art["item_id"])
            continue

        # (B) 신규 사건 등록 + 카카오·네이버 연쇄 주소 보강
        raw_region = str(result.get("region", "")).strip() or "지역 미상"
        region, phone, precise = enrich_address_chain(raw_region, place_query)
        if precise:
            addr_enriched_count += 1

        damage = str(result.get("estimated_damage", "")).strip() or "미상"
        liability = str(result.get("liability_issue", "")).strip() or "없음"
        status = str(result.get("status", "")).strip() or "미상"
        summary = str(result.get("summary", "")).strip() or reason

        type_tag = "·산재" if incident_type == "산재" else ""
        display_keyword = f"[{grade}급{type_tag}·최초] {facility}"
        display_title = f"[{grade}급{type_tag}] {art['title']}"
        memo = f"[최초] 유형:{incident_type} | 상태:{status} | 피해:{damage} | 배상·쟁점:{liability} | {summary}"

        is_capital_b = (grade == "B") and SEND_TELEGRAM_FOR_B_CAPITAL and is_capital_region(region, art["title"])
        will_send_initial = (grade in ("S", "A")) or SEND_TELEGRAM_FOR_B or is_capital_b
        if precise and will_send_initial:
            memo = f"{memo} {ADDR_NOTIFIED_TAG}"

        new_row = [
            as_sheet_text(art["item_id"]),
            kst_str,
            display_keyword,
            display_title,
            art["link"],
            region,
            "신규",
            phone,
            memo,
        ]
        append_resp = ws.append_row(new_row, value_input_option="USER_ENTERED")
        appended_row_num = extract_appended_row_num(append_resp)

        existing_ids.add(art["item_id"])
        existing_urls.add(art["link"])
        new_inc = {
            "row_num": appended_row_num,
            "id": art["item_id"],
            "time": kst_str,
            "keyword": display_keyword,
            "title": display_title,
            "region": region,
            "phone": phone,
            "memo": memo,
        }
        recent_incidents.append(new_inc)
        recent_map[art["item_id"]] = new_inc
        added_count += 1

        if will_send_initial:
            badge = (
                {"S": "🚧 [S급 중대재해", "A": "⚠️ [A급 산재", "B": "📋 [B급·수도권 산재"}[grade]
                if incident_type == "산재"
                else {"S": "🚨 [S급 긴급", "A": "🔥 [A급 화재", "B": "📋 [B급·수도권 참고"}[grade]
            )
            addr_tag = " (주소확정)" if precise else ""
            phone_line = f"📞 추정 연락처: {phone}\n" if phone else ""
            map_q = urllib.parse.quote(region)
            map_lines = (
                f"🗺️ 네이버지도: https://map.naver.com/p/search/{map_q}\n"
                f"🗺️ 카카오맵: https://map.kakao.com/?q={map_q}\n"
                if region != "지역 미상"
                else ""
            )
            msg = (
                f"{badge} · {facility}]\n\n"
                f"📍 지역/주소{addr_tag}: {region}\n"
                f"{phone_line}"
                f"{map_lines}"
                f"💥 피해·규모: {damage} ({status})\n"
                f"⚖️ 배상·쟁점: {liability}\n"
                f"📝 요약: {summary}\n"
                f"📰 제목: {art['title']}\n"
                f"⏰ 시각: {kst_str} ({art['source']})\n"
                f"🔗 링크: {art['link']}"
            )
            send_telegram(msg, silent=(grade == "B"))
            if precise:
                addr_notified_count += 1

    print(
        f"[{VERSION_TAG} 수집 완료] 신규 {added_count}건 | 시트병합 {merged_updated}건 "
        f"| 주소보강 {addr_enriched_count}건 | 주소확정통보 {addr_notified_count}건 | S급상향 {grade_raised_count}건 "
        f"| 중복스킵 {merged_skipped}건 | AI차단 {ai_blocked}건"
    )


def cleanup_expired_unretained_rows(ws, now_kst):
    """발생 후 7일 경과한 미수임 건을 역순(Bottom-up)으로 자동 삭제 (선임·진행 건 보호)"""
    all_rows = ws.get_all_values()
    cutoff_kst = now_kst - timedelta(days=RETENTION_DAYS)
    rows_to_delete = []
    protected_count = 0

    for row_num, raw_row in enumerate(all_rows[1:], start=2):
        row = raw_row + [""] * max(0, 9 - len(raw_row))
        item_id = row[0].strip()
        if not item_id or item_id == "SAMPLE001":
            continue

        row_dt = parse_sheet_dt_kst(row[1])
        if not row_dt or row_dt >= cutoff_kst:
            continue

        sales_status = row[6].strip()
        if any(kw in sales_status for kw in PROTECTED_STATUS_KEYWORDS):
            protected_count += 1
            continue

        rows_to_delete.append(row_num)

    if not rows_to_delete:
        print(f"[7일 자동정리] 삭제 대상 0건 (7일 경과 보호 유지 {protected_count}건)")
        return

    ranges = []
    start_r = prev_r = rows_to_delete[0]
    for r in rows_to_delete[1:]:
        if r == prev_r + 1:
            prev_r = r
        else:
            ranges.append((start_r, prev_r))
            start_r = prev_r = r
    ranges.append((start_r, prev_r))

    for start_r, end_r in reversed(ranges):
        ws.delete_rows(start_r, end_r)
        time.sleep(0.5)

    print(f"[7일 자동정리] 7일 경과 미수임 {len(rows_to_delete)}건 자동 삭제 완료 (선임·진행 보호 {protected_count}건)")


def main():
    print(f"=== [{VERSION_TAG}] 화재·산재 알림 봇 실행 시작 ===")
    validate_env()
    ws = get_worksheet()
    now_utc = datetime.now(timezone.utc)
    now_kst = now_utc.astimezone(KST)

    existing_ids, existing_urls, recent_incidents = load_sheet_state(ws, now_kst)
    process_fire_news(ws, existing_ids, existing_urls, recent_incidents, now_utc)
    if sync_update_history(ws):
        cleanup_expired_unretained_rows(ws, now_kst)
    else:
        print("[7일 자동정리] 이력 동기화 실패로 이번 실행은 삭제를 건너뜀 (후속 기록 유실 방지)")
    if ENABLE_FIRE_AGENCY_API:
        print("[소방청 API] 비활성화 설정 상태")


if __name__ == "__main__":
    main()
