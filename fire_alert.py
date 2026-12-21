# === [v2.5 메모중복차단·병합강화·지역기본값] 후속ID차단 + 60건병합 + 지역미상기본값 + 산재통합 ===
import calendar
import email.utils
import hashlib
import html
import json
import os
import re
import time
import urllib.parse
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone

import feedparser
import gspread
import requests
from google import genai
from google.genai import types

VERSION_TAG = "v2.5 메모중복차단·병합강화·지역기본값"

# 1. 보안 금고(Secrets)에서 설정값 불러오기
TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN", "").strip()
CHAT_ID = os.environ.get("CHAT_ID", "").strip()
GCP_SA_JSON = os.environ.get("GCP_SA_JSON", "").strip()
SHEET_ID = os.environ.get("SHEET_ID", "").strip()
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
DATA_GO_KR_KEY = os.environ.get("DATA_GO_KR_KEY", "").strip()

# 2. Gemini 모델 폴백 체인 (무료 한도·과부하 시 다음 모델로 자동 전환)
GEMINI_MODEL_CHAIN = [
    ("gemini-3.8-flash", "medium"),
    ("gemini-3.5-flash-lite", None),
]

# 3. 수집 범위 및 알림 분리 설정
TIME_WINDOW_MINUTES = 180         # 최근 3시간 탐색
RECENT_INCIDENT_HOURS = 48        # 최근 48시간 시트 기록과 대조해 사건 중복 병합
MAX_RECENT_COMPARE = 60           # AI 중복 대조 시 전달할 최근 사건 최대 수 (기존 25 -> 60)
MAX_AI_CALLS_PER_RUN = 20         # 1회 실행 최대 AI 분석 수
AI_CALL_DELAY_SECONDS = 3.0       # 분당 호출 제한(RPM) 보호용 간격(초)
SEND_TELEGRAM_FOR_B = False       # B급은 시트에만 적재 (즉시 푸시는 S/A급 신규 건만 발송)

# 4. 구글 뉴스 RSS 확장 키워드 (화재 + 공사현장 산재)
GOOGLE_SEARCH_EXCLUDE = "-점검 -예방 -간담회 -훈련 -캠페인 -지도방문 -협약"
GOOGLE_KEYWORD_GROUPS = [
    ("제조·공장", '(공장 OR 제조업체 OR 제조업 OR 산단 OR 공단 OR 작업장) (화재 OR 불 OR 전소 OR 완진) when:1d'),
    ("물류·창고", '(물류창고 OR 물류센터 OR 저온창고 OR 냉동창고 OR 자재창고 OR 창고) (화재 OR 불 OR 전소) when:1d'),
    ("상가·시장·식당", '(상가 OR 음식점 OR 식당 OR 전통시장 OR 시장 OR 점포 OR 마트) (화재 OR 불 OR 전소) when:1d'),
    ("숙박·다중·건물", '(숙박시설 OR 모텔 OR 호텔 OR 사우나 OR 요양원 OR 오피스텔 OR 상가주택 OR 건물) (화재 OR 불) when:1d'),
    ("축사·농업·태양광", '(축사 OR 돈사 OR 계사 OR 우사 OR 양계장 OR 비닐하우스 OR 태양광) (화재 OR 불) when:1d'),
    ("대형·폐기물·대응", '(폐기물 OR 재활용 OR 지식산업센터 OR "대응 1단계" OR "대응 2단계" OR 전소 OR 연소) 화재 when:1d'),
    ("충청권·지역단신", '(대전 OR 세종 OR 충남 OR 충북 OR 천안 OR 청주 OR 아산 OR 음성 OR 진천 OR 당진 OR 서산) (화재 OR 불) when:1d'),
    ("지역지·뉴스1보완", '(화재 OR 전소 OR 완진) (site:joongdo.co.kr OR site:inews365.com OR site:news1.kr) when:1d'),
    ("공사현장·산재", '("건설현장" OR "공사장" OR "공사현장" OR "중대재해") (추락 OR 끼임 OR 감전 OR 붕괴 OR 매몰 OR 사망 OR 심정지) when:1d'),
]

# 5. 국내 주요 통신사·방송사·충청권 지역지 공식 RSS 직수신 목록 (총 12개)
DIRECT_RSS_FEEDS = [
    ("연합뉴스(최신)", "https://www.yna.co.kr/rss/news.xml"),
    ("연합뉴스(사회)", "https://www.yna.co.kr/rss/society.xml"),
    ("연합뉴스(전국)", "https://www.yna.co.kr/rss/local.xml"),
    ("뉴시스(속보)", "https://www.newsis.com/RSS/sokbo.xml"),
    ("뉴시스(사회)", "https://www.newsis.com/RSS/society.xml"),
    ("뉴시스(수도권)", "https://www.newsis.com/RSS/met.xml"),
    ("뉴시스(지방)", "https://www.newsis.com/RSS/whol.xml"),
    ("SBS(속보)", "https://news.sbs.co.kr/news/newsflashRssFeed.do"),
    ("대전일보(전체)", "https://www.daejonilbo.com/rss/allArticle.xml"),
    ("충청투데이(전체)", "https://www.cctoday.co.kr/rss/allArticle.xml"),
    ("동양일보(전체)", "https://www.dynews.co.kr/rss/allArticle.xml"),
    ("중부매일(전체)", "https://www.jbnews.com/rss/allArticle.xml"),
]

# 6. 1차 정밀 규칙 필터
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
]

# (?<!문)화재: '문화재', '문화재단' 오탐 차단
FIRE_SIGNAL_REGEX = re.compile(
    r"(?<!문)화재|전소|반소|완진|초진|화마|불길|발화|방화|실화|소실|불타|연소\s*확대|"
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

# 시트 메모에 기록된 후속 기사 ID(#12자리 hex) 추출용
MEMO_ID_REGEX = re.compile(r"#([a-f0-9]{12})")

KST = timezone(timedelta(hours=9))
HTTP_HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; PersonalFireMonitor/2.5)"
}

SYSTEM_INSTRUCTION = """당신은 10년 경력의 한국 재물·배상책임 손해사정사 실무 보좌 AI입니다.
입력된 [신규 기사]와 [최근 48시간 시트에 등록된 사건 목록]을 정밀하게 추론하여 아래 3가지를 판별하세요.

[1. 실제 신규 국내 화재 또는 공사현장 산재 여부 — 아래에 해당하면 반드시 is_real_recent_incident=false]
- 소방서·고용노동부·지자체의 예방, 안전점검, 현장지도, 간담회, 훈련, 캠페인, 지원사업 보도자료
- 과거(수주·수개월·수년 전) 사고에 대한 재판, 판결, 기소, 보상 합의, 추모, 국정감사, 통계 분석 기사
- 해외(외국)에서 발생한 화재 또는 사고
- 단순 쓰레기·들불·단독 소형 차량 화재·담배꽁초·건물 피해 없는 단순 임야 산불
- 단순 교통사고, 개인 등산·레저 사고 등 공사현장·사업장 산재와 무관한 사고

[2. 사건 중복 병합 판정 — 엄격 적용]
- [최근 48시간 등록 목록]과 같은 시·군·구의 같은 시설군·현장·피해 규모의 동일 사건이라면, 언론사별 표기나 상호명 유무가 다르더라도(예: '모텔' vs 'OO호텔', '양주시' vs '양주시 남면', '아스콘 공장' vs '제조공장') 반드시 duplicate_of_id에 해당 기존 ID를 정확히 적으세요.
- 동일 사건이라도 '완진/초진 전환, 피해액 발표, 사상자 수 확정, 대응 단계 격상, 인접 연소·원청 시공사 확인' 등 유의미한 새 정보가 있다면 has_meaningful_update=true로 두고 update_note에 새 정보만 한 줄로 요약하세요. 기존 메모에 이미 있는 내용과 대동소이한 단순 중복 보도면 has_meaningful_update=false로 두세요.

[3. 영업 우선순위 등급 (grade) — 초동 기사 누락 방지 원칙]
- incident_type은 "화재" 또는 "산재" 중 하나로 분류하세요.
- "S":
  - [화재] 대응 1단계 이상, 공장·물류센터·대형상가·축사 전소/반소, 추산 피해액 5천만 원 이상, 인접 건물 연소 발생
  - [산재] 공사현장·건설현장 사망(심정지 포함), 중대재해, 다수 사상자 발생, 구조물·비계·거푸집 대형 붕괴/매몰
- "A":
  - [화재] 중소형 공장·제조업체·창고·작업장·상가·음식점·축사·숙박시설 등 상업·산업용 화재 (피해액 미상 초동 속보 포함)
  - [산재] 공사현장·사업장 추락·끼임·감전·질식·낙하물 중상 또는 배상책임·근재보험 검토 대상 사고
- "B":
  - [화재] 단독·다가구·아파트 주택 화재, 비닐하우스, 소규모 점포, 피해 규모 불명확/경미한 건물 부분 화재
  - [산재] 경상 또는 피해 규모·현장 정보가 불명확한 소규모 작업장 사고 (시트 적재용)
- "C": 영업 대상 아님(제외)

반드시 아래 JSON 형식으로만 응답하세요:
{
  "is_real_recent_incident": true 또는 false,
  "incident_type": "화재" 또는 "산재",
  "is_commercial_target": true 또는 false,
  "duplicate_of_id": "기존 사건 ID 또는 빈 문자열",
  "has_meaningful_update": true 또는 false,
  "update_note": "중복 사건에 덧붙일 새 핵심 정보 (없으면 빈 문자열)",
  "grade": "S" 또는 "A" 또는 "B" 또는 "C",
  "region": "기사에서 확인되는 시·도, 시·군·구, 읍·면·동·현장명 (모르면 빈 문자열)",
  "facility_type": "공장/물류창고/상가/축사/주택/복합건물/공사현장/특수시설/기타 중 하나",
  "estimated_damage": "추정 피해액, 소실 규모 또는 사상자 규모 (모르면 미상)",
  "liability_issue": "인접 연소·원청/하청 배상책임·근재/중대재해 쟁점 (없으면 없음)",
  "status": "진행중/초진/완진/조사중/미상 중 하나",
  "summary": "영업 참고 핵심 한 줄 요약 (한국어 65자 이내)",
  "reason": "판정 근거 한 문장"
}
"""


def validate_env():
    missing = []
    for name, val in [
        ("TELEGRAM_TOKEN", TELEGRAM_TOKEN),
        ("CHAT_ID", CHAT_ID),
        ("GCP_SA_JSON", GCP_SA_JSON),
        ("SHEET_ID", SHEET_ID),
        ("GEMINI_API_KEY", GEMINI_API_KEY),
    ]:
        if not val:
            missing.append(name)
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
                wait_sec = attempt * 3
                print(f"[시트 연결 재시도 {attempt}/{max_retries}] 오류({str(e)[:100]}) -> {wait_sec}초 후 재시도")
                time.sleep(wait_sec)
    raise last_err


def send_telegram(message, silent=False):
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    res = requests.post(
        url,
        data={
            "chat_id": CHAT_ID,
            "text": message,
            "disable_notification": silent,
        },
        timeout=10,
    )
    res.raise_for_status()


def clean_html(raw_text):
    text = html.unescape(raw_text or "")
    text = re.sub(r"<[^>]+>", " ", text)
    return re.sub(r"\s+", " ", text).strip()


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


def parse_entry_pub_utc(entry, default_tz=timezone.utc):
    raw_date = getattr(entry, "published", None) or getattr(entry, "updated", None)
    if raw_date:
        try:
            dt = email.utils.parsedate_to_datetime(raw_date)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=default_tz)
            return dt.astimezone(timezone.utc)
        except Exception:
            pass
    parsed = getattr(entry, "published_parsed", None) or getattr(entry, "updated_parsed", None)
    if parsed:
        return datetime.fromtimestamp(calendar.timegm(parsed), tz=timezone.utc)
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

        # 메모(I열)에 기록된 후속 기사 ID(#xxxxxxxxxxxx)도 중복 차단 목록에 적재
        memo_text = row[8].strip()
        for merged_id in MEMO_ID_REGEX.findall(memo_text):
            existing_ids.add(merged_id)

        try:
            row_dt = datetime.strptime(row[1].strip(), "%Y-%m-%d %H:%M:%S").replace(tzinfo=KST)
        except ValueError:
            continue

        if row_dt >= cutoff_kst:
            recent_incidents.append({
                "row_num": row_num,
                "id": item_id,
                "time": row[1].strip(),
                "keyword": row[2].strip(),
                "title": row[3].strip(),
                "region": row[5].strip(),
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
    if recent_incidents:
        lines = []
        for inc in recent_incidents[-MAX_RECENT_COMPARE:]:
            lines.append(
                f"- ID:{inc['id']} | 시각:{inc['time']} | 지역:{inc['region'] or '미상'} "
                f"| 제목:{inc['title']} | 메모:{inc['memo'][:120]}"
            )
        recent_block = "\n".join(lines)
    else:
        recent_block = "(없음)"

    prompt = (
        f"현재 한국 시각: {now_kst_str}\n\n"
        f"[최근 48시간 시트에 등록된 사건 목록]\n{recent_block}\n\n"
        f"[신규 분석 대상 기사]\n"
        f"- 출처: {article['source']} (분류: {article['keyword']})\n"
        f"- 발행시각: {pub_kst_str}\n"
        f"- 제목: {article['title']}\n"
        f"- 본문요약: {article['summary'][:600]}\n\n"
        "위 기사를 판별하고 중복 병합 여부와 사건 유형(화재/산재), 영업 등급(S/A/B/C)을 JSON으로 답하세요."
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
                print(f"[AI 한도 초과] {model_name} 일일 한도 도달 -> 다음 모델로 자동 전환")
                exhausted_models.add(model_name)
            else:
                print(f"[AI 폴백] {model_name} 오류({err_str[:120]}) -> 다음 모델로 재시도")
                time.sleep(2.0)

    raise RuntimeError(f"사용 가능한 모든 Gemini 모델 실패: {last_err}")


def extract_appended_row_num(append_resp):
    try:
        updated_range = append_resp.get("updates", {}).get("updatedRange", "")
        m = re.search(r"(\d+)$", updated_range)
        return int(m.group(1)) if m else None
    except Exception:
        return None


def process_fire_news(ws, existing_ids, existing_urls, recent_incidents, now_utc):
    cutoff_utc = now_utc - timedelta(minutes=TIME_WINDOW_MINUTES)
    now_kst_str = now_utc.astimezone(KST).strftime("%Y-%m-%d %H:%M:%S")

    raw_articles = collect_direct_press_rss(cutoff_utc) + collect_google_rss(cutoff_utc)
    raw_articles.sort(key=lambda x: (x["source"] == "구글RSS", -x["pub_utc"].timestamp()))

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
        print(f"[{VERSION_TAG} 완료] 신규 0건 (1차 필터 통과 후보 없음)")
        return

    client = genai.Client(api_key=GEMINI_API_KEY)
    recent_map = {inc["id"]: inc for inc in recent_incidents}
    exhausted_models = set()

    added_count = 0
    merged_updated = 0
    merged_skipped = 0
    ai_blocked = 0

    for idx, art in enumerate(candidates[:MAX_AI_CALLS_PER_RUN]):
        if len(exhausted_models) >= len(GEMINI_MODEL_CHAIN):
            print("[AI 중단] 설정된 모든 모델의 일일 무료 한도가 소진되어 이번 실행을 종료합니다.")
            break

        if idx > 0:
            time.sleep(AI_CALL_DELAY_SECONDS)

        try:
            result = analyze_article_with_gemini(
                client, art, recent_incidents, now_kst_str, exhausted_models
            )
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
            print(f"[2차 AI 차단] grade={grade} | {reason} | {art['title']}")
            continue

        kst_str = art["pub_utc"].astimezone(KST).strftime("%Y-%m-%d %H:%M:%S")
        kst_hhmm = art["pub_utc"].astimezone(KST).strftime("%m/%d %H:%M")

        dup_id = str(result.get("duplicate_of_id", "")).strip()
        if dup_id and dup_id in recent_map:
            target = recent_map[dup_id]
            has_update = bool(result.get("has_meaningful_update"))
            update_note = str(result.get("update_note", "")).strip()

            # 후속 업데이트는 시트 메모(I열)에만 #기사ID와 함께 기록 (텔레그램 푸시 안 함)
            if has_update and update_note and target.get("row_num") and (f"#{art['item_id']}" not in target["memo"]):
                new_memo = f"{target['memo']}\n[후속 {kst_hhmm} #{art['item_id']}] {update_note}".strip()
                ws.update_cell(target["row_num"], 9, new_memo)
                target["memo"] = new_memo

                new_region = str(result.get("region", "")).strip()
                if new_region and (not target["region"] or target["region"] == "지역 미상"):
                    ws.update_cell(target["row_num"], 6, new_region)
                    target["region"] = new_region

                existing_urls.add(art["link"])
                existing_ids.add(art["item_id"])
                merged_updated += 1
                print(f"[사건 병합 업데이트(시트만 반영)] {dup_id} <- {update_note}")
            else:
                merged_skipped += 1
                print(f"[중복 기사 스킵] {dup_id}와 동일 사건 | {art['title']}")
            continue

        region = str(result.get("region", "")).strip() or "지역 미상"
        facility = str(result.get("facility_type", "")).strip() or art["keyword"]
        damage = str(result.get("estimated_damage", "")).strip() or "미상"
        liability = str(result.get("liability_issue", "")).strip() or "없음"
        status = str(result.get("status", "")).strip() or "미상"
        summary = str(result.get("summary", "")).strip() or reason

        type_tag = "·산재" if incident_type == "산재" else ""
        display_keyword = f"[{grade}급{type_tag}] {facility}"
        display_title = f"[{grade}급{type_tag}] {art['title']}"
        memo = f"유형:{incident_type} | 상태:{status} | 피해:{damage} | 배상·쟁점:{liability} | {summary}"

        new_row = [
            art["item_id"],
            kst_str,
            display_keyword,
            display_title,
            art["link"],
            region,
            "신규",
            "",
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
            "memo": memo,
        }
        recent_incidents.append(new_inc)
        recent_map[art["item_id"]] = new_inc
        added_count += 1

        if grade in ("S", "A") or SEND_TELEGRAM_FOR_B:
            if incident_type == "산재":
                badge = {"S": "🚧 [S급 중대재해", "A": "⚠️ [A급 산재", "B": "📋 [B급 산재"}[grade]
            else:
                badge = {"S": "🚨 [S급 긴급", "A": "🔥 [A급 화재", "B": "📋 [B급 참고"}[grade]

            msg = (
                f"{badge} · {facility}]\n\n"
                f"📍 지역: {region}\n"
                f"💥 피해·규모: {damage} ({status})\n"
                f"⚖️ 배상·쟁점: {liability}\n"
                f"📝 요약: {summary}\n"
                f"📰 제목: {art['title']}\n"
                f"⏰ 시각: {kst_str} ({art['source']})\n"
                f"🔗 링크: {art['link']}"
            )
            send_telegram(msg, silent=(grade == "B"))

    print(
        f"[{VERSION_TAG} 완료] 신규 {added_count}건 | 시트병합 {merged_updated}건 "
        f"| 중복스킵 {merged_skipped}건 | AI차단 {ai_blocked}건"
    )


def parse_fire_api_items(response_text):
    text = response_text.strip()
    if text.startswith("{") or text.startswith("["):
        data = json.loads(text)
        header = data.get("response", {}).get("header", {}) if isinstance(data, dict) else {}
        body = data.get("response", {}).get("body", {}) if isinstance(data, dict) else {}
        items_obj = body.get("items", [])
        if isinstance(items_obj, dict):
            items = items_obj.get("item", [])
        elif isinstance(items_obj, list):
            items = items_obj
        else:
            items = []
        items = [items] if isinstance(items, dict) else items
        return items, header.get("resultCode", ""), header.get("resultMsg", "")

    if text.startswith("<"):
        root = ET.fromstring(text)
        err_msg = root.findtext(".//returnAuthMsg") or root.findtext(".//errMsg")
        if err_msg:
            raise RuntimeError(f"공공데이터포털 인증/응답 오류: {err_msg}")
        code = (root.findtext(".//resultCode") or "").strip()
        msg = (root.findtext(".//resultMsg") or "").strip()
        items = [
            {child.tag: (child.text or "").strip() for child in elem}
            for elem in root.findall(".//item")
        ]
        return items, code, msg
    return [], "", ""


def get_field(item, *names, default=""):
    lower_map = {k.lower(): v for k, v in item.items()}
    for name in names:
        val = lower_map.get(name.lower())
        if val is not None and str(val).strip() != "":
            return str(val).strip()
    return default


def check_fire_agency_api(ws, existing_ids, now_utc):
    if not DATA_GO_KR_KEY:
        return

    now_kst = now_utc.astimezone(KST)
    today_kst = now_kst.strftime("%Y%m%d")
    now_str = now_kst.strftime("%Y-%m-%d %H:%M:%S")
    decoded_key = urllib.parse.unquote(DATA_GO_KR_KEY)

    url = "https://apis.data.go.kr/1661000/FireInformationService/getOcByfrstFireSmrzPcnd"
    params = {
        "serviceKey": decoded_key,
        "pageNo": "1",
        "numOfRows": "300",
        "resultType": "json",
        "ocrn_ymd": today_kst,
    }

    try:
        res = requests.get(url, params=params, timeout=15)
        res.raise_for_status()
        items, res_code, res_msg = parse_fire_api_items(res.text)
    except Exception as e:
        print(f"[소방청 API] 조회 실패 (뉴스 봇은 정상 완료): {e}")
        return

    added_count = 0
    for item in items:
        prog_cnt = int(get_field(item, "FIRE_PROG_MNB", "firePrgrsCnt", default="0"))
        if prog_cnt <= 0:
            continue

        station_name = get_field(item, "SIDO_HQ_FRST_CETR_NM", "frstNm", default="소방관서")
        station_id = get_field(item, "SIDO_HQ_FRST_CNTRID", default=station_name)
        self_cnt = get_field(item, "SLF_EXTSH_MNB", default="0")
        end_cnt = get_field(item, "STN_END_MNB", default="0")

        raw_key = f"NFDS_{today_kst}_{station_id}_{prog_cnt}"
        item_id = "NFDS_" + hashlib.md5(raw_key.encode("utf-8")).hexdigest()[:8]
        if item_id in existing_ids:
            continue

        title = f"[소방청] {station_name} 화재 진행 중 ({prog_cnt}건)"
        memo = f"자체진화 {self_cnt}건 / 상황종료 {end_cnt}건 (공공데이터포털 자동수집)"
        ws.append_row(
            [item_id, now_str, "소방청 API(진행중)", title, "https://www.nfds.go.kr", station_name, "신규", "", memo],
            value_input_option="USER_ENTERED",
        )
        existing_ids.add(item_id)
        added_count += 1

        msg = (
            f"🚒 [소방청 API] 화재 진행 감지\n\n"
            f"관서: {station_name}\n"
            f"진행 중: {prog_cnt}건 (자체진화 {self_cnt} / 종료 {end_cnt})\n"
            f"확인 시각: {now_str}\n"
            f"국가화재정보시스템: https://www.nfds.go.kr"
        )
        send_telegram(msg)

    status_info = f" (응답:{res_code} {res_msg})" if res_code or res_msg else ""
    print(f"[소방청 API] 완료: 조회 {len(items)}개 관서 / 신규 진행 감지 {added_count}건{status_info}")


def main():
    print(f"=== [{VERSION_TAG}] 화재·산재 알림 봇 실행 시작 ===")
    validate_env()
    ws = get_worksheet()
    now_utc = datetime.now(timezone.utc)
    now_kst = now_utc.astimezone(KST)

    existing_ids, existing_urls, recent_incidents = load_sheet_state(ws, now_kst)
    process_fire_news(ws, existing_ids, existing_urls, recent_incidents, now_utc)
    check_fire_agency_api(ws, existing_ids, now_utc)


if __name__ == "__main__":
    main()
