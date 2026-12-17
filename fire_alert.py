import calendar
import hashlib
import json
import os
import urllib.parse
from datetime import datetime, timedelta, timezone
import feedparser
import gspread
import requests

# 1. 보안 금고(Secrets)에서 설정값 불러오기
TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN", "").strip()
CHAT_ID = os.environ.get("CHAT_ID", "").strip()
GCP_SA_JSON = os.environ.get("GCP_SA_JSON", "").strip()
SHEET_ID = os.environ.get("SHEET_ID", "").strip()

# 2. 감시할 화재 키워드 (원하는 단어 추가/수정 가능)
KEYWORDS = ["공장 화재", "물류창고 화재", "상가 화재", "화재 대응 1단계"]

# 3. 최근 60분 이내 기사 탐색 (시트 기반 중복 제거로 재발송 없음)
TIME_WINDOW_MINUTES = 60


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


def check_and_save_fire_news():
    validate_env()
    ws = get_worksheet()
    existing_ids = set(ws.col_values(1))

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

            kst_str = pub_time.astimezone(
                timezone(timedelta(hours=9))
            ).strftime("%Y-%m-%d %H:%M:%S")

            # 구글 시트 A~I열 순서에 맞춰 새 행 기록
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

            # 텔레그램 즉시 알림 발송
            msg = (
                f"🔥 [{keyword}] 신규 화재 등록\n\n"
                f"제목: {entry.title}\n"
                f"시간: {kst_str}\n"
                f"링크: {entry.link}"
            )
            send_telegram(msg)

    print(f"실행 완료: 신규 화재 속보 {added_count}건 등록 및 알림 발송")


if __name__ == "__main__":
    check_and_save_fire_news()
