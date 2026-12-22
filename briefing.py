"""매일 아침 브리핑: 날씨 + 일정 + 한미 증시/환율(1개월 차트) + 구글트렌드 + 핵심/생산기술 뉴스 + 핵심기사 본문 요약 -> 텔레그램 및 웹 연동"""
import json
import os
import re
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from datetime import datetime
from zoneinfo import ZoneInfo

import feedparser
import requests
import yfinance as yf
from urllib.parse import quote

KST = ZoneInfo("Asia/Seoul")
NOW = datetime.now(KST)

HTTP_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    )
}

# ---------- 설정 ----------
LAT = float(os.getenv("LAT", "37.32"))    # 기본값: 안산
LON = float(os.getenv("LON", "126.83"))
PLACE = os.getenv("PLACE", "안산")

# 뉴스 카테고리 명확 분리
# [그룹 A: 오늘의 핵심 뉴스] 남양넥스모, 자동차, 자동차 부품사
# [그룹 B: 생산기술 & AI·부품 트렌드] 자동차 생산기술, AI·제조 트렌드
NEWS_QUERIES = {
    "남양넥스모": ("남양넥스모", 6),
    "자동차": ("현대차 OR 기아 OR 완성차 OR 전기차", 6),
    "자동차 부품사": ("자동차 부품 OR 자동차부품 OR 부품사 OR 현대모비스 OR 한온시스템 OR HL만도", 6),
    "자동차 생산기술": ('("자동차 부품" OR "완성차" OR "전기차" OR "현대차" OR "기아") (생산기술 OR 스마트팩토리 OR 공정자동화 OR 용접 OR 프레스 OR 금형 OR 주조 OR 로봇)', 6),
    "AI·제조 트렌드": ('("피지컬 AI" OR "제조 AI" OR "휴머노이드" OR "스마트공장" OR "산업용 로봇") (자동차 OR 공장 OR 제조 OR 부품)', 6),
}
NEWS_WINDOW = "when:2d"

WMO = {0: "맑음", 1: "대체로 맑음", 2: "구름 조금", 3: "흐림", 45: "안개", 48: "안개",
       51: "약한 이슬비", 53: "이슬비", 55: "강한 이슬비", 61: "약한 비", 63: "비",
       65: "강한 비", 71: "약한 눈", 73: "눈", 75: "강한 눈", 80: "소나기",
       81: "소나기", 82: "강한 소나기", 95: "뇌우"}


def get_weather() -> str:
    try:
        r = requests.get(
            "https://api.open-meteo.com/v1/forecast",
            params={
                "latitude": LAT, "longitude": LON, "timezone": "Asia/Seoul",
                "current": "temperature_2m,weather_code",
                "daily": "temperature_2m_max,temperature_2m_min,precipitation_probability_max,weather_code",
                "forecast_days": 1,
            },
            timeout=15,
        )
        r.raise_for_status()
        d = r.json()
        cur, day = d["current"], d["daily"]
        desc = WMO.get(day["weather_code"][0], "정보 없음")

        return (f"{PLACE} 현재 {cur['temperature_2m']:.1f}°C · 오늘 {desc}\n"
                f"최저 {day['temperature_2m_min'][0]:.0f}° / 최고 {day['temperature_2m_max'][0]:.0f}°\n"
                f"강수확률 {day['precipitation_probability_max'][0]}%")
    except Exception as e:
        return f"날씨 정보를 가져오지 못했어요 ({e})"


def get_events() -> str:
    url = os.getenv("ICS_URL")
    if not url:
        return "일정 연동 안 됨 (ICS_URL 미설정)"
    try:
        import icalendar
        import recurring_ical_events

        cal = icalendar.Calendar.from_ical(requests.get(url, timeout=20).content)
        events = recurring_ical_events.of(cal).at((NOW.year, NOW.month, NOW.day))
        rows = []
        for ev in events:
            start = ev.get("DTSTART").dt
            title = str(ev.get("SUMMARY", "(제목 없음)"))
            if isinstance(start, datetime):
                rows.append((start.astimezone(KST).strftime("%H:%M"), title))
            else:
                rows.append(("종일", title))
        if not rows:
            return "오늘 일정 없음"
        rows.sort()
        return "\n".join(f"• {t} {title}" for t, title in rows)
    except Exception as e:
        return f"일정을 가져오지 못했어요 ({e})"


def get_market_data() -> tuple[str, list]:
    """한국(코스피·코스닥) + 미국(나스닥·S&P500) + 원/달러 환율 및 1개월 차트 시계열"""
    specs = [
        ("KOSPI", "코스피", "^KS11", "pt", "KR"),
        ("KOSDAQ", "코스닥", "^KQ11", "pt", "KR"),
        ("NASDAQ", "나스닥", "^IXIC", "pt", "US"),
        ("SP500", "S&P 500", "^GSPC", "pt", "US"),
        ("USDKRW", "원/달러 환율", "USDKRW=X", "원", "FX"),
    ]
    lines = []
    series = []

    for key, label, symbol, unit, group in specs:
        try:
            hist = yf.Ticker(symbol).history(period="1mo")
            if hist.empty or "Close" not in hist:
                continue
            closes_s = hist["Close"].dropna()
            if closes_s.empty:
                continue

            closes = [round(float(v), 2) for v in closes_s.tolist()]
            dates = [idx.strftime("%m/%d") for idx in closes_s.index]
            latest = closes[-1]
            prev = closes[-2] if len(closes) >= 2 else latest
            diff = round(latest - prev, 2)
            pct = round((diff / prev) * 100, 2) if prev else 0.0

            arrow = "▲" if diff > 0 else ("▼" if diff < 0 else "–")
            sign = "+" if diff > 0 else ""
            if unit == "원":
                val_str = f"{latest:,.1f}원"
            else:
                val_str = f"{latest:,.2f}"
            lines.append(f"• {label}: {val_str} ({arrow} {sign}{pct:.2f}%)")

            series.append({
                "key": key,
                "label": label,
                "group": group,
                "unit": unit,
                "price": latest,
                "change": diff,
                "change_pct": pct,
                "high_1m": max(closes),
                "low_1m": min(closes),
                "dates": dates,
                "closes": closes,
            })
        except Exception as e:
            print(f"시장 조회 오류 ({label}): {e}")

    text = "\n".join(lines) if lines else "시장 데이터를 가져오지 못했어요."
    return text, series


def get_google_trends() -> str:
    """구글 대한민국 일별 트렌드 검색어 TOP 5 (검색량 포함, 링크 제거)"""
    url = "https://trends.google.com/trending/rss?geo=KR"
    lines = []
    try:
        feed = feedparser.parse(url)
        for idx, entry in enumerate(feed.entries[:5], 1):
            title = entry.get("title", "").strip()
            traffic = entry.get("ht_approx_traffic", "").strip()
            if not title:
                continue
            if traffic:
                lines.append(f"{idx}. {title} ({traffic})")
            else:
                lines.append(f"{idx}. {title}")
    except Exception:
        pass
    return "\n".join(lines) if lines else "트렌드를 가져오지 못했어요."


def _is_generic_google_img(url: str) -> bool:
    if not url:
        return True
    lower = url.lower()
    return (
        "news.google.com" in lower
        or "gstatic.com" in lower
        or "j6_cofbogxhri9im864nl_ligxvsqp2aupskei7z0cnnfdfgumwuy20nuuhkreqyrpy4beeibuc" in lower
    )


def extract_article_image(entry, clean_title: str) -> str:
    """RSS 미디어 태그 -> 기사 og:image -> Bing News RSS 썸네일 순으로 안전하게 이미지 추출"""
    try:
        for field in ("media_content", "media_thumbnail"):
            media = entry.get(field) or []
            for m in media:
                u = (m.get("url") or "").strip()
                if u.startswith("http") and not _is_generic_google_img(u):
                    return u
    except Exception:
        pass

    try:
        summary_html = entry.get("summary", "") or ""
        m = re.search(r'<img[^>]+src=["\'](https?://[^"\']+)["\']', summary_html, re.IGNORECASE)
        if m and not _is_generic_google_img(m.group(1)):
            return m.group(1).replace("&amp;", "&")
    except Exception:
        pass

    link = (entry.get("link") or "").strip()
    if link.startswith("http"):
        try:
            resp = requests.get(link, headers=HTTP_HEADERS, timeout=4, allow_redirects=True)
            if resp.ok and resp.text:
                head = resp.text[:40000]
                for pat in (
                    r'<meta[^>]+(?:property|name)=["\'](?:og:image|twitter:image)["\'][^>]+content=["\'](https?://[^"\']+)["\']',
                    r'<meta[^>]+content=["\'](https?://[^"\']+)["\'][^>]+(?:property|name)=["\'](?:og:image|twitter:image)["\']',
                ):
                    m = re.search(pat, head, re.IGNORECASE)
                    if m and not _is_generic_google_img(m.group(1)):
                        return m.group(1).replace("&amp;", "&")
        except Exception:
            pass

    if clean_title:
        try:
            bing_url = (
                "https://www.bing.com/news/search?q="
                + quote(clean_title[:45])
                + "&format=rss&mkt=ko-KR"
            )
            resp = requests.get(bing_url, headers=HTTP_HEADERS, timeout=4)
            if resp.ok and resp.text:
                m = re.search(r"<News:Image[^>]*>(https?://[^<]+)</News:Image>", resp.text, re.IGNORECASE)
                if m:
                    return m.group(1).strip().replace("&amp;", "&")
        except Exception:
            pass

    return ""


def get_news() -> dict:
    news, seen = {}, set()
    pending = []
    for name, (query, limit) in NEWS_QUERIES.items():
        url = ("https://news.google.com/rss/search?q="
               + quote(f"{query} {NEWS_WINDOW}")
               + "&hl=ko&gl=KR&ceid=KR:ko")
        items = []
        try:
            for e in feedparser.parse(url).entries:
                title = e.get("title", "").strip()
                key = title.rsplit(" - ", 1)[0]
                if not title or key in seen:
                    continue
                seen.add(key)
                item = {
                    "title": title,
                    "summary": re.sub(r"<[^>]+>", " ", e.get("summary", "") or "").strip(),
                    "link": e.get("link", ""),
                    "image": "",
                }
                items.append(item)
                pending.append((item, e, key))
                if len(items) >= limit:
                    break
        except Exception:
            pass
        news[name] = items

    def _populate(task):
        item, entry, clean_title = task
        item["image"] = extract_article_image(entry, clean_title)

    if pending:
        with ThreadPoolExecutor(max_workers=6) as ex:
            list(ex.map(_populate, pending[:30]))

    return news


def _fetch_article_body_text(url: str) -> str:
    """핵심 기사 1건의 본문 텍스트 추출 (og:description + <p> 본문 조합)"""
    if not url or not url.startswith("http"):
        return ""
    try:
        resp = requests.get(url, headers=HTTP_HEADERS, timeout=6, allow_redirects=True)
        if not resp.ok or not resp.text:
            return ""
        html_text = resp.text
        chunks = []

        for pat in (
            r'<meta[^>]+(?:property|name)=["\'](?:og:description|description)["\'][^>]+content=["\']([^"\']{20,})["\']',
            r'<meta[^>]+content=["\']([^"\']{20,})["\'][^>]+(?:property|name)=["\'](?:og:description|description)["\']',
        ):
            m = re.search(pat, html_text[:30000], re.IGNORECASE)
            if m:
                desc = re.sub(r"\s+", " ", m.group(1)).strip()
                if desc and "Google 뉴스" not in desc:
                    chunks.append(desc)
                    break

        cleaned = re.sub(r"<(script|style|noscript|header|footer|nav|aside)[^>]*>.*?</\1>", " ", html_text, flags=re.IGNORECASE | re.DOTALL)
        for p in re.findall(r"<p[^>]*>(.*?)</p>", cleaned, flags=re.IGNORECASE | re.DOTALL):
            txt = re.sub(r"<[^>]+>", " ", p)
            txt = re.sub(r"\s+", " ", txt).strip()
            if len(txt) >= 35 and not any(bad in txt for bad in ("무단전재", "재배포 금지", "저작권자", "구독", "로그인")):
                chunks.append(txt)
            if sum(len(c) for c in chunks) > 1500:
                break

        return "\n".join(chunks)
    except Exception:
        return ""


def _split_clean_sentences(text: str, max_count: int = 3) -> list[str]:
    if not text:
        return []
    raw_sents = re.split(r"(?<=[.다요!?])\s+|\n+", text)
    picked = []
    seen = set()
    for s in raw_sents:
        s = re.sub(r"\s+", " ", s).strip(" •-·")
        if len(s) < 22 or len(s) > 180:
            continue
        if s in seen or "Google 뉴스" in s:
            continue
        seen.add(s)
        picked.append(s)
        if len(picked) >= max_count:
            break
    return picked


def build_featured_insight(news: dict) -> tuple[dict, str]:
    """핵심 뉴스 중 가장 중요한 1건의 본문을 요약해 인사이트 카드 데이터 생성 (중복 제거)"""
    pick_order = ["남양넥스모", "자동차 부품사", "자동차 생산기술", "자동차", "AI·제조 트렌드"]
    chosen = None
    chosen_cat = ""
    for cat in pick_order:
        items = news.get(cat) or []
        if items:
            chosen = items[0]
            chosen_cat = cat
            break

    if not chosen:
        empty_insight = {
            "category": "",
            "title": "오늘의 핵심 기사 없음",
            "source": "",
            "link": "",
            "image": "",
            "bullets": ["최근 48시간 내 수집된 주요 기사가 없습니다."],
        }
        return empty_insight, "오늘의 핵심 기사가 없습니다."

    raw_title = chosen["title"]
    clean_title, _, source = raw_title.rpartition(" - ")
    if not clean_title:
        clean_title, source = raw_title, ""

    body_text = _fetch_article_body_text(chosen.get("link", ""))
    fallback_text = chosen.get("summary", "")
    source_text = body_text if len(body_text) >= 60 else fallback_text

    bullets = []
    if os.getenv("ANTHROPIC_API_KEY") and source_text:
        try:
            import anthropic
            client = anthropic.Anthropic()
            msg = client.messages.create(
                model=os.getenv("CLAUDE_MODEL", "claude-3-5-haiku-latest"),
                max_tokens=500,
                messages=[{
                    "role": "user",
                    "content": (
                        f"다음 자동차·부품 관련 기사 1건의 본문을 읽고, 자동차 부품사 생산기술팀 관점에서 "
                        f"핵심 내용 3줄을 한국어로 간결하게 요약해 주세요.\n"
                        f"- 각 줄은 '• '로 시작하는 순수 텍스트 (마크다운 **, # 금지)\n"
                        f"- 본문에 없는 사실은 절대 추측하지 말 것\n\n"
                        f"제목: {clean_title}\n본문:\n{source_text[:2000]}"
                    ),
                }],
            )
            lines = [ln.strip().lstrip("•-· ").strip() for ln in msg.content[0].text.strip().splitlines() if ln.strip()]
            bullets = [ln for ln in lines if len(ln) >= 10][:3]
        except Exception as e:
            print(f"AI 핵심 기사 요약 오류: {e}")

    if not bullets:
        bullets = _split_clean_sentences(source_text, max_count=3)

    if not bullets:
        bullets = [
            f"[{chosen_cat}] 분야의 오늘 가장 주목할 헤드라인입니다.",
            "원문 링크를 통해 상세 수치와 업계 동향을 확인해 보세요.",
        ]

    insight = {
        "category": chosen_cat,
        "title": clean_title,
        "source": source,
        "link": chosen.get("link", ""),
        "image": chosen.get("image", ""),
        "bullets": bullets,
    }
    summary_text = f"[{chosen_cat}] {clean_title}\n" + "\n".join(f"• {b}" for b in bullets)
    return insight, summary_text


def send_telegram(text: str) -> None:
    token, chat_id = os.environ.get("TELEGRAM_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat_id:
        return
    r = requests.post(
        f"https://api.telegram.org/bot{token}/sendMessage",
        json={"chat_id": chat_id, "text": text[:4000],
              "disable_web_page_preview": True},
        timeout=20,
    )
    r.raise_for_status()


def write_data(
    weather: str,
    events: str,
    market: str,
    market_series: list,
    trends: str,
    summary: str,
    featured_insight: dict,
    news: dict,
) -> None:
    """앱(docs/index.html)이 읽는 data.json 생성"""
    def split(title: str):
        t, _, src = title.rpartition(" - ")
        return (t, src) if t else (title, "")

    data = {
        "updated": NOW.isoformat(timespec="minutes"),
        "weather": weather,
        "events": events if os.getenv("PUBLISH_EVENTS") == "1" else None,
        "market": market,
        "market_series": market_series,
        "trends": trends,
        "summary": summary,
        "featured_insight": featured_insight,
        "news": {
            k: [
                dict(zip(("title", "source"), split(it["title"])), link=it["link"], image=it.get("image", ""))
                for it in v
            ]
            for k, v in news.items()
        },
    }
    out = Path(__file__).parent / "docs" / "data.json"
    out.parent.mkdir(exist_ok=True)
    out.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")


def main() -> None:
    weekday = "월화수목금토일"[NOW.weekday()]

    weather = get_weather()
    events = get_events()
    market, market_series = get_market_data()
    trends = get_google_trends()
    news = get_news()
    featured_insight, summary = build_featured_insight(news)

    write_data(weather, events, market, market_series, trends, summary, featured_insight, news)

    message = (
        f"☀️ {NOW:%Y.%m.%d}({weekday}) 아침 브리핑\n\n"
        f"🌤 날씨\n{weather}\n\n"
        f"📅 오늘 일정\n{events}\n\n"
        f"📈 증시 & 환율\n{market}\n\n"
        f"🔍 인기 검색어 TOP 5\n{trends}\n\n"
        f"💡 오늘의 핵심 기사 요약\n{summary}"
    )

    if os.getenv("DRY_RUN"):
        print(message)
    else:
        send_telegram(message)


if __name__ == "__main__":
    main()
