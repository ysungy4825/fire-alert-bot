# === [v3.0 수도권RSS·네이버뉴스확장] 공식RSS 16개 + 네이버뉴스API + 주소확정통보 + 7일자동정리 + 수도권B급무음 ===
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

VERSION_TAG = "v3.0 수도권RSS·네이버뉴스확장"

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


def clean_html(raw_text):
    text = html.unescape(raw_text or "")
    text = re.sub(r"<[^>]+>", " ", text)
