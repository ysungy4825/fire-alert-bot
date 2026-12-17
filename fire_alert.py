import calendar
import hashlib
import json
import os
import urllib.parse
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
import feedparser
import gspread
import requests

# 1. 보안 금고(Secrets)에서 설정값 불러오기
TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN", "").strip()
CHAT_ID = os.environ.get("CHAT_ID", "").strip()
GCP_SA_JSON = os.environ.get("GCP_SA_JSON", "").strip()
SHEET_ID = os.environ.get("SHEET_ID", "").strip()
DATA_GO_KR_KEY = os.environ.get("DATA_GO_KR_KEY", "").strip()

# 2. 감시할 뉴스 키워드 (원하는 단어 추가/수정 가능)
KEYWORDS = ["공장 화재", "물류창고 화재", "상가 화재", "화재 대응 1단계"]
TIME_WINDOW_MINUTES = 60

KST = timezone(timedelta(hours=9))


def validate_env():
    missing = []
    if not TELEGRAM_TOKEN:
        missing.append("TELEGRAM_TOKEN")
    if not CHAT_ID:
        missing.append("CHAT_ID")
    if not GCP_SA_JSON:
        missing.append("GCP_SA_JSON")
    if not SHEET_ID:
        missing.append("SHEET_ID")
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


def check_fire_news(ws, existing_ids):
    """1) 구글 뉴스 RSS 실시간 화재 속보 감시"""
    now_utc = datetime.now(timezone.utc)
    cutoff_time = now_utc - timedelta(minutes=TIME_WINDOW_MINUTES)
    added_count = 0

    for keyword in KEYWORDS:
        encoded_kw = urllib.parse.quote(keyword)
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

            item_id = hashlib.md5(entry.link.encode("utf-8")).hexdigest()[:12]
            if item_id in existing_ids:
                continue

            kst_str = pub_time.astimezone(KST).strftime("%Y-%m-%d %H:%M:%S")
            new_row = [
                item_id,
                kst_str,
                keyword,
                entry.title,
                entry.link,
                "",
                "신규",
                "",
                "",
            ]
            ws.append_row(new_row, value_input_option="USER_ENTERED")
            existing_ids.add(item_id)
            added_count += 1

            msg = (
                f"🔥 [{keyword}] 신규 화재 등록\n\n"
                f"제목: {entry.title}\n"
                f"시간: {kst_str}\n"
                f"링크: {entry.link}"
            )
            send_telegram(msg)

    print(f"[뉴스 RSS] 완료: 신규 {added_count}건 등록")


def parse_fire_api_items(response_text):
    """공공데이터포털 JSON 또는 XML 응답을 모두 안전하게 해석"""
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
        if isinstance(items, dict):
            items = [items]
        return items

    if text.startswith("<"):
        root = ET.fromstring(text)
        err_msg = root.findtext(".//returnAuthMsg") or root.findtext(".//errMsg")
        if err_msg:
            raise RuntimeError(f"공공데이터포털 인증/응답 오류: {err_msg}")
        items = []
        for elem in root.findall(".//item"):
            row = {child.tag: (child.text or "").strip() for child in elem}
            items.append(row)
        return items

    return []


def get_field(item, *names, default=""):
    """대소문자 차이를 무시하고 필드값 추출"""
    lower_map = {k.lower(): v for k, v in item.items()}
    for name in names:
        val = lower_map.get(name.lower())
        if val is not None and str(val).strip() != "":
            return str(val).strip()
    return default


def check_fire_agency_api(ws, existing_ids):
    """2) 소방청_화재정보서비스(소방관서별 화재발생현황) 조회"""
    if not DATA_GO_KR_KEY:
        print("[소방청 API] DATA_GO_KR_KEY가 없어 건너뜁니다.")
        return

    now_kst = datetime.now(KST)
    today_kst = now_kst.strftime("%Y%m%d")
    now_str = now_kst.strftime("%Y-%m-%d %H:%M:%S")

    # Encoding 키를 실수로 넣어도 자동 보정되도록 디코딩 처리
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
        print(f"[소방청 API] 조회 실패 (뉴스 봇은 정상 작동): {e}")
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

        # 같은 날·같은 관서·같은 진행건수는 중복 알림 차단
        raw_key = f"NFDS_{today_kst}_{station_id}_{prog_cnt}"
        item_id = "NFDS_" + hashlib.md5(raw_key.encode("utf-8")).hexdigest()[:8]
        if item_id in existing_ids:
            continue

        title = f"[소방청] {station_name} 화재 진행 중 ({prog_cnt}건)"
        memo = f"자체진화 {self_cnt}건 / 상황종료 {end_cnt}건 (공공데이터포털 자동수집)"

        new_row = [
            item_id,
            now_str,
            "소방청 API(진행중)",
            title,
            "https://www.nfds.go.kr",
            station_name,
            "신규",
            "",
            memo,
        ]
        ws.append_row(new_row, value_input_option="USER_ENTERED")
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
