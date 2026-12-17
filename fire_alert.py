import calendar
import hashlib
import html
import json
import os
import re
import urllib.parse
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone

import feedparser
import gspread
import requests
from google import genai
from google.genai import types

# 1. 보안 금고(Secrets)에서 설정값 불러오기
TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN", "").strip()
CHAT_ID = os.environ.get("CHAT_ID", "").strip()
GCP_SA_JSON = os.environ.get("GCP_SA_JSON", "").strip()
SHEET_ID = os.environ.get("SHEET_ID", "").strip()
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
DATA_GO_KR_KEY = os.environ.get("DATA_GO_KR_KEY", "").strip()

# 2. Gemini 모델 및 최고 추론 설정 (옵션 A: 무료 즉시 실행 + 최고 추론 xhigh)
GEMINI_MODEL = "gemini-4-hydrogen"
GEMINI_THINKING_LEVEL = "xhigh"

# 3. 구글 뉴스 검색어 (1차 제외 연산자 적용)
SEARCH_EXCLUDE = "-점검 -예방 -간담회 -훈련 -캠페인 -지도방문 -당부 -협약"
KEYWORDS = [
    "공장 화재",
    "물류창고 화재",
    "물류센터 화재",
    "상가 화재",
    "화재 대응 1단계",
    "화재 대응 2단계",
]
TIME_WINDOW_MINUTES = 60

# 4. 1차 규칙 필터 (제목 기준 즉시 차단 / 실제 화재 신호어 확인)
TITLE_EXCLUDE_WORDS = [
    "점검", "예방", "간담회", "훈련", "캠페인", "지도방문", "정책소통",
    "안전수칙", "준수", "당부", "홍보", "교육", "협약", "MOU", "표창",
    "시상", "기부", "성금", "보험료", "특약", "조례", "법안", "위촉",
    "취임", "인사", "부고", "모집", "채용", "컨설팅", "화재안전",
    "소방서장", "소방본부장", "안전점검", "현장점검", "예방수칙",
]
TITLE_FIRE_SIGNALS = [
    "화재", "불", "전소", "완진", "진화", "진압",
    "대응 1단계", "대응 2단계", "대응 3단계", "화마", "불길", "폭발",
]

KST = timezone(timedelta(hours=9))

SYSTEM_INSTRUCTION = """당신은 10년 경력의 한국 재물손해사정사 실무 보좌 AI입니다.
입력된 뉴스 기사(제목, 요약, 발행시각)를 정밀하게 추론하여,
'지금/최근 48시간 이내에 대한민국에서 실제로 발생한 신규 재물 화재 사고'인지 판별하세요.

[엄격한 제외 기준 — 아래에 해당하면 반드시 is_real_recent_fire=false]
1. 소방서·지자체의 화재예방, 안전점검, 현장지도, 간담회, 합동훈련, 캠페인, 당부 보도자료
2. 과거(수주·수개월·수년 전) 화재에 대한 재판, 판결, 기소, 보상 합의, 추모, 국정감사, 통계 분석 기사
3. 해외(외국)에서 발생한 화재
4. 단순 쓰레기·들불·소규모 차량 화재·담배꽁초 등 재물손해사정 영업 대상이 아닌 경미한 사건

[영업 대상 기준 — is_commercial_target=true]
공장, 제조시설, 물류창고, 물류센터, 상가, 근린생활시설, 음식점/시장, 숙박시설, 대형 건물, 축사/대형 비닐하우스 등 재물 손해 규모가 유의미할 것으로 추정되는 화재.

반드시 아래 JSON 형식으로만 응답하세요:
{
  "is_real_recent_fire": true 또는 false,
  "is_commercial_target": true 또는 false,
  "region": "기사에서 확인되는 시·도 및 시·군·구(가능하면 읍·면·동·산단명 포함, 모르면 빈 문자열)",
  "facility_type": "공장/물류창고/상가/복합건물/기타 중 하나",
  "damage_summary": "피해 규모·진화 상태·대응 단계·영업 참고 포인트 한 줄 요약 (한국어 60자 이내)",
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


def get_worksheet():
    creds_dict = json.loads(GCP_SA_JSON)
    gc = gspread.service_account_from_dict(creds_dict)
    sh = gc.open_by_key(SHEET_ID)
    return sh.worksheet("화재현황")


def send_telegram(message):
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    res = requests.post(
        url,
        data={"chat_id": CHAT_ID, "text": message},
        timeout=10,
    )
    res.raise_for_status()


def clean_html(raw_text):
    text = html.unescape(raw_text or "")
    text = re.sub(r"<[^>]+>", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def passes_rule_filter(title):
    """1차 규칙 필터: 홍보·점검 기사 즉시 차단 & 화재 신호어 확인"""
    for bad in TITLE_EXCLUDE_WORDS:
        if bad in title:
            return False, f"제외어({bad})"
    if not any(sig in title for sig in TITLE_FIRE_SIGNALS):
        return False, "제목 내 화재 신호어 없음"
    return True, "통과"


def call_gemini_once(client, prompt, level):
    response = client.models.generate_content(
        model=GEMINI_MODEL,
        contents=prompt,
        config=types.GenerateContentConfig(
            system_instruction=SYSTEM_INSTRUCTION,
            thinking_config=types.ThinkingConfig(thinking_level=level),
            response_mime_type="application/json",
            max_output_tokens=16384,
        ),
    )
    text = (response.text or "").strip()
    if not text:
        raise ValueError("응답 텍스트가 비어 있음(토큰 소진 가능)")
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.DOTALL).strip()
    return json.loads(text)


def analyze_fire_with_gemini(client, title, summary, pub_kst_str, now_kst_str):
    """2차 Gemini 최고 추론 정밀 판별 (xhigh 실패 시 high 자동 재시도)"""
    prompt = (
        f"현재 한국 시각: {now_kst_str}\n"
        f"기사 발행 시각: {pub_kst_str}\n"
        f"기사 제목: {title}\n"
        f"기사 요약: {summary[:500]}\n\n"
        "위 기사가 지금/최근 실제 발생한 재물손해사정 영업 대상 화재 사고인지 분석해 JSON으로 답하세요."
    )

    primary_level = GEMINI_THINKING_LEVEL
    if "carbon" in GEMINI_MODEL.lower() and primary_level == "xhigh":
        primary_level = "high"

    try:
        return call_gemini_once(client, prompt, primary_level)
    except Exception as e:
        if primary_level == "xhigh":
            print(f"[AI 재시도] xhigh 오류({e}) -> high로 재분석")
            return call_gemini_once(client, prompt, "high")
        raise


def check_fire_news(ws, existing_ids):
    """구글 뉴스 RSS 수집 -> 1차 규칙 필터 -> 2차 Gemini 최고 추론 판별"""
    client = genai.Client(api_key=GEMINI_API_KEY)
    now_utc = datetime.now(timezone.utc)
    now_kst_str = now_utc.astimezone(KST).strftime("%Y-%m-%d %H:%M:%S")
    cutoff_time = now_utc - timedelta(minutes=TIME_WINDOW_MINUTES)

    checked_links = set()
    added_count = 0
    rule_blocked = 0
    ai_blocked = 0

    for keyword in KEYWORDS:
        query = f"{keyword} {SEARCH_EXCLUDE}"
        encoded_kw = urllib.parse.quote(query)
        rss_url = (
            f"https://news.google.com/rss/search?"
            f"q={encoded_kw}&hl=ko&gl=KR&ceid=KR:ko"
        )
        feed = feedparser.parse(rss_url)

        for entry in feed.entries:
            if not hasattr(entry, "published_parsed") or not entry.published_parsed:
                continue

            pub_ts = calendar.timegm(entry.published_parsed)
            pub_time = datetime.fromtimestamp(pub_ts, tz=timezone.utc)
            if pub_time < cutoff_time:
                continue

            if entry.link in checked_links:
                continue
            checked_links.add(entry.link)

            item_id = hashlib.md5(entry.link.encode("utf-8")).hexdigest()[:12]
            if item_id in existing_ids:
                continue

            title = (entry.title or "").strip()
            ok, rule_reason = passes_rule_filter(title)
            if not ok:
                rule_blocked += 1
                print(f"[1차 차단] {rule_reason} | {title}")
                continue

            kst_str = pub_time.astimezone(KST).strftime("%Y-%m-%d %H:%M:%S")
            summary = clean_html(getattr(entry, "summary", ""))

            try:
                result = analyze_fire_with_gemini(
                    client, title, summary, kst_str, now_kst_str
                )
            except Exception as e:
                print(f"[AI 분석 오류] 건너뜀: {e} | {title}")
                continue

            is_real = bool(result.get("is_real_recent_fire"))
            is_target = bool(result.get("is_commercial_target"))
            reason = str(result.get("reason", "")).strip()

            if not (is_real and is_target):
                ai_blocked += 1
                print(f"[2차 AI 차단] real={is_real}, target={is_target} | {reason} | {title}")
                continue

            region = str(result.get("region", "")).strip()
            facility = str(result.get("facility_type", "")).strip() or keyword
            damage = str(result.get("damage_summary", "")).strip()
            memo = f"[{facility}] {damage}" if damage else f"[{facility}] AI 판별: {reason}"

            new_row = [
                item_id,
                kst_str,
                keyword,
                title,
                entry.link,
                region,
                "신규",
                "",
                memo,
            ]
            ws.append_row(new_row, value_input_option="USER_ENTERED")
            existing_ids.add(item_id)
            added_count += 1

            msg = (
                f"🚨 [실제 화재 확인 · {facility}]\n\n"
                f"📍 지역: {region or '기사 본문 확인 필요'}\n"
                f"📝 요약: {damage or reason}\n"
                f"📰 제목: {title}\n"
                f"⏰ 시각: {kst_str}\n"
                f"🔗 링크: {entry.link}"
            )
            send_telegram(msg)

    print(
        f"[뉴스+AI 분석 완료] 신규 실제화재 {added_count}건 등록 "
        f"(1차 규칙 차단 {rule_blocked}건 / 2차 AI 차단 {ai_blocked}건)"
    )


def parse_fire_api_items(response_text):
    text = response_text.strip()
    if text.startswith("{") or text.startswith("["):
        data = json.loads(text)
        body = data.get("response", {}).get("body", {}) if isinstance(data, dict) else {}
        items_obj = body.get("items", [])
        if isinstance(items_obj, dict):
            items = items_obj.get("item", [])
        elif isinstance(items_obj, list):
            items = items_obj
        else:
            items = []
        return [items] if isinstance(items, dict) else items

    if text.startswith("<"):
        root = ET.fromstring(text)
        err_msg = root.findtext(".//returnAuthMsg") or root.findtext(".//errMsg")
        if err_msg:
            raise RuntimeError(f"공공데이터포털 인증/응답 오류: {err_msg}")
        return [
            {child.tag: (child.text or "").strip() for child in elem}
            for elem in root.findall(".//item")
        ]
    return []


def get_field(item, *names, default=""):
    lower_map = {k.lower(): v for k, v in item.items()}
    for name in names:
        val = lower_map.get(name.lower())
        if val is not None and str(val).strip() != "":
            return str(val).strip()
    return default


def check_fire_agency_api(ws, existing_ids):
    """소방청_화재정보서비스 연동 (DATA_GO_KR_KEY 등록 시 자동 실행)"""
    if not DATA_GO_KR_KEY:
        return

    now_kst = datetime.now(KST)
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
        items = parse_fire_api_items(res.text)
    except Exception as e:
        print(f"[소방청 API] 조회 실패 (뉴스+AI 봇은 정상 작동): {e}")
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

    print(f"[소방청 API] 완료: 조회 {len(items)}개 관서 / 신규 진행 감지 {added_count}건")


def main():
    validate_env()
    ws = get_worksheet()
    existing_ids = set(ws.col_values(1))

    check_fire_news(ws, existing_ids)
    check_fire_agency_api(ws, existing_ids)


if __name__ == "__main__":
    main()
