#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
מושך את לוח השידורים של HOT cinema 5 (ערוץ 21) משני מקורות במקביל
ושומר כל מקור לקובץ נפרד, כדי לנסות לתפוס גם את הלוח הרשמי של HOT
(שנותן לוח גדול יותר: היום + מחר) וגם את epg.today (היום בלבד).

פלטים:
- cinema5-hot.json      — הלוח הרשמי של HOT (אם הצליח).
- cinema5-epgtoday.json — הלוח של epg.today (אם הצליח).
- cinema5.json          — הקובץ הראשי שהאתר מושך: מעדיף HOT אם הצליח,
                          אחרת epg.today. כולל שדה "sources" עם סטטוס
                          כל מקור ושדה "hot_error" עם שגיאת HOT אם נכשל.

HOT מנוסה פעמיים: דסקטופ, ואם נכשל — מובייל (Android Chrome, viewport קטן).

הדפים נטענים ב-JavaScript, לכן משתמשים ב-Playwright (Chromium headless).
החילוץ עובד על טקסט (innerText/textContent) ורג'קס של שעות, לא על סלקטורים
שבירים, כדי לשרוד שינויים קטנים במבנה הדף.

אם מקור נכשל, קובץ המקור הקיים שלו לא נדרס. אם שני המקורות נכשלו,
או נמצאו פחות מ-5 תוכניות ליום, הסקריפט יוצא עם שגיאה ולא דורס כלום.

בנוסף, הסקריפט רושם ללוג שורות [network] עם בקשות הרשת הרלוונטיות
(api/json/epg/tv/guide) של שני הדפים, כדי לזהות מהלוג של GitHub Actions
את ה-API הפנימי שממנו הדף טוען את הלוח. אם תגובת JSON מכילה נתוני
לוח (שם תוכנית או "Cinema 5"), נשמר עותק שלה ל-debug_api.json.
"""

import json
import re
import sys
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Asia/Jerusalem")

CHANNEL_NAME = "Cinema 5 - קולנוע בלתי נשכח"
CHANNEL_NUMBER = 21
CHANNEL_LOGO = "https://www.hot.net.il/heb/PortalImages/TVGuide/ChannelLogo/787_xxxhdpi.png"

HOT_GUIDE_URL = "https://www.hot.net.il/heb/tv/tvguide/"
EPG_TODAY_URL = "https://www.epg.today/tv?country=ilhot&cat=&gl=he&q=Cinema+5&view=grid"

OUTPUT_PATH = Path(__file__).resolve().parent / "cinema5.json"
HOT_OUTPUT_PATH = Path(__file__).resolve().parent / "cinema5-hot.json"
EPG_OUTPUT_PATH = Path(__file__).resolve().parent / "cinema5-epgtoday.json"

DESKTOP_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)
MOBILE_UA = (
    "Mozilla/5.0 (Linux; Android 14; SM-S928B) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Mobile Safari/537.36"
)
DEBUG_PATH = Path(__file__).resolve().parent / "debug_api.json"
MIN_PROGRAMMES = 5

# מילות מפתח ב-URL שמסמנות בקשת רשת שמעניינת אותנו לזיהוי ה-API
NETWORK_KEYWORDS = ("api", "json", "epg", "tv", "guide")

TIME_RE = re.compile(r"\b([01]?\d|2[0-3]):([0-5]\d)\b")

# שורות טקסט שאינן שם תוכנית (שם הערוץ, כפתורים וכו')
TITLE_STOPLIST = {
    "cinema 5",
    "cinema 5 - קולנוע בלתי נשכח",
    "קולנוע בלתי נשכח",
    "hot cinema 5",
    "סינמה 5",
    "לכל התוכניות",
    "הוספה ליומן",
    "21",
}


def _clean_title(segment: str) -> str:
    """מנקה קטע טקסט שאחרי שעה ומחזיר את שם התוכנית (השורה המשמעותית הראשונה)."""
    for raw_line in segment.splitlines():
        line = raw_line.strip(" \t\r\n-–—|•·,;:")
        if len(line) < 2:
            continue
        if line.lower() in TITLE_STOPLIST:
            continue
        if re.fullmatch(r"[\d\s/.:-]+", line):  # תאריכים/מספרים בלבד
            continue
        # חיתוך תיאור ארוך שנדבק לאותה שורה אחרי נקודה/מקף ארוך
        return re.sub(r"\s+", " ", line).strip()
    return ""


def extract_programmes(text: str) -> list[dict]:
    """
    מחלץ זוגות (שעת התחלה, שם תוכנית) מטקסט של שורת ערוץ.

    תומך בתבניות:
      "16:08 ארין ברוקוביץ' 18:19 דבר אחד אמיתי"      (שעה ואז שם)
      "16:08-18:19 ארין ברוקוביץ' 18:19-20:25 ..."     (טווח שעות ואז שם)
      שורות נפרדות לשעה ולשם.
    מחזיר רשימת {"start": "HH:MM", "end": "HH:MM"|None, "title": str}.
    """
    if not text:
        return []
    matches = list(TIME_RE.finditer(text))
    programmes: list[dict] = []

    i = 0
    while i < len(matches):
        start = f"{int(matches[i].group(1)):02d}:{matches[i].group(2)}"
        end = None
        title_from = matches[i].end()
        next_idx = i + 1

        # טווח שעות: "16:08-18:19 שם"
        if i + 1 < len(matches):
            between = text[matches[i].end():matches[i + 1].start()]
            if re.fullmatch(r"\s*[-–—]\s*", between):
                end = f"{int(matches[i + 1].group(1)):02d}:{matches[i + 1].group(2)}"
                title_from = matches[i + 1].end()
                next_idx = i + 2

        title_to = matches[next_idx].start() if next_idx < len(matches) else len(text)
        title = _clean_title(text[title_from:title_to])

        if not title:
            # תבנית הפוכה: "שם התוכנית 16:08" — לוקחים את השורה שלפני השעה
            prev_end = matches[i - 1].end() if i > 0 else 0
            before_lines = [
                ln.strip() for ln in text[prev_end:matches[i].start()].splitlines()
                if ln.strip()
            ]
            if before_lines:
                title = _clean_title(before_lines[-1])

        if title and title.lower() not in TITLE_STOPLIST:
            programmes.append({"start": start, "end": end, "title": title})
        i = next_idx

    # הסרת כפילויות רצופות (אותה שעה ואותו שם)
    deduped: list[dict] = []
    for prog in programmes:
        if deduped and deduped[-1]["start"] == prog["start"] and deduped[-1]["title"] == prog["title"]:
            continue
        deduped.append(prog)

    # תוכנית ראשונה שמתחילה אחרי השנייה היא שארית מאתמול (למשל סרט של
    # 22:00 אתמול שממשיך לתוך הלילה ומופיע בתחילת שורת היום ב-epg.today)
    while len(deduped) > 1 and deduped[0]["start"] > deduped[1]["start"]:
        deduped.pop(0)

    # end = תחילת התוכנית הבאה, אם לא נמצא טווח מפורש
    for idx, prog in enumerate(deduped):
        if not prog["end"] and idx + 1 < len(deduped):
            prog["end"] = deduped[idx + 1]["start"]

    return deduped


# ---------------------------------------------------------------------------
# חילוץ שורת הערוץ מהדף
# ---------------------------------------------------------------------------

# מוצא את האלמנט הקטן ביותר שמכיל את שם הערוץ ולפחות 5 שעות,
# ומחזיר את הטקסט שלו. עובד גם אם המבנה משתנה.
_ROW_TEXT_JS = """
(channelNeedles) => {
  const timeCount = (s) => (s.match(/\\b([01]?\\d|2[0-3]):[0-5]\\d\\b/g) || []).length;
  const all = Array.from(document.querySelectorAll('body *'));
  let best = null;
  for (const el of all) {
    const text = el.innerText || '';
    if (!channelNeedles.some(n => text.includes(n))) continue;
    const times = timeCount(text);
    if (times < 5) continue;
    if (!best || text.length < best.length) best = text;
  }
  if (best) return best;
  // גיבוי: textContent (כולל אלמנטים מוסתרים/מחוץ לחלון הגלילה)
  for (const el of all) {
    const text = el.textContent || '';
    if (!channelNeedles.some(n => text.includes(n))) continue;
    if (timeCount(text) < 5) continue;
    if (!best || text.length < best.length) best = text;
  }
  return best || '';
}
"""

_CHANNEL_NEEDLES = ["Cinema 5 - קולנוע בלתי נשכח", "Cinema 5", "סינמה 5"]


class NetworkLogger:
    """
    רושם ללוג את בקשות הרשת הרלוונטיות בזמן טעינת דף, כדי לזהות
    מהלוג של GitHub Actions את ה-API הפנימי שממנו הדף טוען את הלוח.

    לכל תגובה שה-URL שלה מכיל api/json/epg/tv/guide או שה-content-type
    שלה הוא JSON, מודפסת שורת [network] עם URL מלא, סטטוס ו-content-type.
    תגובות JSON נשמרות בזיכרון, וב-check() בודקים אם אחת מהן מכילה
    נתוני לוח (שם תוכנית או "Cinema 5") — אם כן, נשמר עותק ל-debug_api.json.
    """

    def __init__(self, label: str):
        self.label = label
        self._json_responses = []  # אובייקטי response של JSON, לקריאה מאוחרת
        self._bodies = {}  # url -> טקסט הגוף (אחרי קריאה)
        self._saved = False

    def attach(self, page) -> None:
        page.on("response", self._on_response)

    def _on_response(self, response) -> None:
        try:
            url = response.url or ""
            content_type = (response.headers or {}).get("content-type", "")
        except Exception:  # noqa: BLE001
            return
        # מילות מפתח נבדקות בנתיב וב-query בלבד, לא בדומיין
        # (הדומיין epg.today עצמו מכיל "tv"/"epg" ויציף את הלוג)
        parts = urlsplit(url)
        path_query = f"{parts.path}?{parts.query}".lower()
        is_json = "json" in content_type.lower() or ".json" in path_query
        if is_json or any(kw in path_query for kw in NETWORK_KEYWORDS):
            print(f"[network] {self.label} {response.status} "
                  f"{content_type or '-'} {url}", flush=True)
        if is_json:
            # לא קוראים את הגוף בתוך ה-handler (Playwright לא אוהב קריאות
            # API מתוך event handler) — שומרים את האובייקט וקוראים ב-check().
            self._json_responses.append(response)

    def _body_text(self, response) -> str:
        url = response.url or ""
        if url in self._bodies:
            return self._bodies[url]
        text = ""
        try:
            raw = response.body()
            if raw and len(raw) <= 10 * 1024 * 1024:
                text = raw.decode("utf-8", errors="ignore")
        except Exception:  # noqa: BLE001
            text = ""
        self._bodies[url] = text
        return text

    def check(self, titles=()) -> None:
        """מחפש תגובת JSON עם נתוני לוח ושומר עותק ל-debug_api.json."""
        if self._saved or not self._json_responses:
            return
        needles = ["Cinema 5"] + [t for t in titles if t and len(t) >= 2]
        if not needles:
            # גיבוי: שמות התוכניות מה-cinema5.json הקיים (למשל אם החילוץ נכשל)
            try:
                existing = json.loads(OUTPUT_PATH.read_text(encoding="utf-8"))
                for day in existing.get("days", []):
                    needles += [p.get("title", "") for p in day.get("programmes", [])]
            except Exception:  # noqa: BLE001
                pass
        for response in self._json_responses:
            body = self._body_text(response)
            if body and any(n in body for n in needles):
                print(f"[network] נמצאה תגובת JSON עם נתוני לוח: {response.url}",
                      flush=True)
                try:
                    parsed = json.loads(body)
                    DEBUG_PATH.write_text(
                        json.dumps(parsed, ensure_ascii=False, indent=2) + "\n",
                        encoding="utf-8",
                    )
                except Exception:  # noqa: BLE001
                    try:
                        DEBUG_PATH.write_text(body, encoding="utf-8")
                    except Exception:  # noqa: BLE001
                        pass
                self._saved = True
                return


def _open_page(browser, url: str, logger: NetworkLogger | None = None,
               user_agent: str | None = None, viewport: dict | None = None):
    context = browser.new_context(
        locale="he-IL",
        timezone_id="Asia/Jerusalem",
        viewport=viewport or {"width": 1920, "height": 1200},
        user_agent=user_agent or DESKTOP_UA,
    )
    page = context.new_page()
    if logger is not None:
        logger.attach(page)  # לפני goto, כדי לא לפספס בקשות מוקדמות
    page.goto(url, wait_until="domcontentloaded", timeout=60_000)
    try:
        page.wait_for_load_state("networkidle", timeout=20_000)
    except Exception:
        pass  # יש דפים שלא מגיעים ל-networkidle; ממשיכים עם המתנה קבועה
    page.wait_for_timeout(4_000)
    return context, page


def _page_diagnostics(page) -> str:
    """אבחון לכשל: URL סופי, כותרת דף ותחילת טקסט הדף (עד 300 תווים)."""
    try:
        url = page.url
    except Exception:  # noqa: BLE001
        url = "?"
    try:
        title = page.title()
    except Exception:  # noqa: BLE001
        title = "?"
    try:
        text = page.evaluate(
            "() => document.body ? document.body.innerText : ''") or ""
    except Exception:  # noqa: BLE001
        text = ""
    text = re.sub(r"\s+", " ", text).strip()[:300]
    return f"url={url} | title={title!r} | text={text!r}"


def _extract_row(page) -> list[dict]:
    # ממתינים שהערוץ יופיע בטקסט הדף (הטעינה בצד לקוח)
    try:
        page.wait_for_function(
            "() => document.body && document.body.innerText.includes('Cinema 5')",
            timeout=30_000,
        )
    except Exception:
        pass
    page.wait_for_timeout(2_000)
    text = page.evaluate(_ROW_TEXT_JS, _CHANNEL_NEEDLES)
    return extract_programmes(text or "")


def _click_tomorrow(page, tomorrow) -> bool:
    """מנסה ללחוץ על תאריך מחר בממשק הלוח. מחזיר True אם נלחץ משהו."""
    candidates = [
        tomorrow.strftime("%d/%m/%y"),
        tomorrow.strftime("%d/%m/%Y"),
        tomorrow.strftime("%d.%m.%Y"),
        f"{tomorrow.day}/{tomorrow.month}",
        f"{tomorrow.day}.{tomorrow.month}",
    ]
    clicked = page.evaluate(
        """
        (candidates) => {
          const els = Array.from(document.querySelectorAll('a, button, li, div, span, td'));
          let best = null;
          for (const el of els) {
            const text = (el.innerText || '').trim();
            if (!text || text.length > 40) continue;
            if (!candidates.some(c => text.includes(c))) continue;
            if (!best || text.length < (best.innerText || '').length) best = el;
          }
          if (best) { best.click(); return true; }
          return false;
        }
        """,
        candidates,
    )
    if clicked:
        page.wait_for_timeout(4_000)
    return bool(clicked)


def scrape_hot(browser, today, tomorrow, mobile: bool = False) -> list[dict]:
    """HOT הרשמי. מחזיר days (היום, ואולי מחר). זורק חריגה עם אבחון בכשל."""
    label = "HOT (מובייל)" if mobile else "HOT"
    logger = NetworkLogger(label)
    context, page = _open_page(
        browser, HOT_GUIDE_URL, logger,
        user_agent=MOBILE_UA if mobile else None,
        viewport={"width": 412, "height": 915} if mobile else None,
    )
    try:
        today_progs = _extract_row(page)
        logger.check([p["title"] for p in today_progs])
        if len(today_progs) < MIN_PROGRAMMES:
            raise RuntimeError(
                f"HOT: נמצאו רק {len(today_progs)} תוכניות להיום "
                f"(צריך לפחות {MIN_PROGRAMMES})"
            )
        days = [{"date": today.isoformat(), "programmes": today_progs}]

        # ניסיון לעבור למחר — לא קריטי אם נכשל, היום כבר בידינו
        try:
            if _click_tomorrow(page, tomorrow):
                tomorrow_progs = _extract_row(page)
                logger.check([p["title"] for p in tomorrow_progs])
                same_as_today = (
                    [p["title"] for p in tomorrow_progs]
                    == [p["title"] for p in today_progs]
                )
                if len(tomorrow_progs) >= MIN_PROGRAMMES and not same_as_today:
                    days.append(
                        {"date": tomorrow.isoformat(), "programmes": tomorrow_progs}
                    )
                else:
                    print("HOT: מעבר למחר לא החזיר לוח שונה/מלא — שומרים רק היום",
                          file=sys.stderr)
            else:
                print("HOT: לא נמצא כפתור/תאריך של מחר — שומרים רק היום",
                      file=sys.stderr)
        except Exception as exc:  # noqa: BLE001
            print(f"HOT: חילוץ מחר נכשל ({exc}) — שומרים רק היום", file=sys.stderr)

        return days
    except Exception as exc:
        logger.check()  # גם בכשל: אולי ה-API נראה בלוג/ב-debug_api.json
        raise RuntimeError(f"{exc} | {_page_diagnostics(page)}") from exc
    finally:
        context.close()


def scrape_hot_with_retry(browser, today, tomorrow) -> list[dict]:
    """HOT בדסקטופ, ואם נכשל — ניסיון שני כמובייל (ממשק שונה)."""
    try:
        return scrape_hot(browser, today, tomorrow)
    except Exception as exc_desktop:  # noqa: BLE001
        print(f"HOT דסקטופ נכשל: {exc_desktop}", file=sys.stderr)
        print("HOT: מנסה שוב כמובייל...", file=sys.stderr)
        try:
            return scrape_hot(browser, today, tomorrow, mobile=True)
        except Exception as exc_mobile:  # noqa: BLE001
            raise RuntimeError(
                f"שני הניסיונות נכשלו. מובייל: {exc_mobile} "
                f"(דסקטופ: {exc_desktop})"
            ) from exc_mobile


def scrape_epg_today(browser, today) -> list[dict]:
    """מקור גיבוי: epg.today, היום בלבד. מאמת שהתאריך בדף הוא היום."""
    logger = NetworkLogger("epg.today")
    context, page = _open_page(browser, EPG_TODAY_URL, logger)
    try:
        body_text = page.evaluate("() => document.body ? document.body.innerText : ''")
        date_formats = [
            today.strftime("%d.%m.%Y"),
            today.strftime("%d/%m/%Y"),
            today.strftime("%Y-%m-%d"),
            f"{today.day}.{today.month}.{today.year}",
            f"{today.day}/{today.month}/{today.year}",
        ]
        if not any(fmt in (body_text or "") for fmt in date_formats):
            raise RuntimeError(
                "epg.today: התאריך של היום לא נמצא בדף — לא סומכים על הנתונים"
            )
        progs = _extract_row(page)
        logger.check([p["title"] for p in progs])
        if len(progs) < MIN_PROGRAMMES:
            raise RuntimeError(
                f"epg.today: נמצאו רק {len(progs)} תוכניות "
                f"(צריך לפחות {MIN_PROGRAMMES})"
            )
        return [{"date": today.isoformat(), "programmes": progs}]
    except Exception:
        logger.check()  # גם בכשל: אולי ה-API נראה בלוג/ב-debug_api.json
        raise
    finally:
        context.close()


def _build_payload(source: str, days: list[dict], now) -> dict:
    return {
        "channel": CHANNEL_NAME,
        "number": CHANNEL_NUMBER,
        "logo": CHANNEL_LOGO,
        "updated_at": now.isoformat(timespec="seconds"),
        "source": source,
        "days": days,
    }


def _write_json(path: Path, payload: dict) -> None:
    tmp_path = path.with_suffix(".json.tmp")
    tmp_path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    tmp_path.replace(path)


def _load_existing_hot_days(today, tomorrow):
    """הלוח הרשמי שכבר בריפו (נדחף מבחוץ), אם הוא עדיין מכסה היום ומחר.

    בלי זה, ריצת Actions של 06:10/12:10/18:10 — שבה HOT חסום — דורסת את
    הקובץ הראשי בלוח epg.today של יום אחד, ומחר נעלם מהאתר עד הלילה.
    """
    try:
        existing = json.loads(HOT_OUTPUT_PATH.read_text(encoding="utf-8"))
        days = existing["days"]
        dates = {d["date"] for d in days}
        if today.isoformat() in dates and tomorrow.isoformat() in dates:
            return [d for d in days
                    if d["date"] in (today.isoformat(), tomorrow.isoformat())]
    except Exception:  # noqa: BLE001 - קובץ חסר/פגום = אין לוח קיים
        pass
    return None


def _source_status(days, error) -> dict:
    if days:
        return {
            "ok": True,
            "days": len(days),
            "programmes": sum(len(d["programmes"]) for d in days),
            "error": None,
        }
    return {"ok": False, "days": 0, "programmes": 0, "error": error}


def main() -> int:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("שגיאה: Playwright לא מותקן. הרץ: pip install playwright && "
              "playwright install chromium", file=sys.stderr)
        return 1

    now = datetime.now(TZ)
    today = now.date()
    tomorrow = today + timedelta(days=1)

    hot_days = None
    hot_error = None
    epg_days = None
    epg_error = None

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True, args=["--no-sandbox"])
        try:
            # תמיד מנסים את שני המקורות, כל אחד בנפרד
            try:
                hot_days = scrape_hot_with_retry(browser, today, tomorrow)
            except Exception as exc:  # noqa: BLE001
                hot_error = str(exc)
                print(f"HOT נכשל: {hot_error}", file=sys.stderr)
            try:
                epg_days = scrape_epg_today(browser, today)
            except Exception as exc:  # noqa: BLE001
                epg_error = str(exc)
                print(f"epg.today נכשל: {epg_error}", file=sys.stderr)
        finally:
            browser.close()

    if not hot_days and not epg_days:
        print("שגיאה: שני המקורות נכשלו. שום קובץ קיים לא נדרס.",
              file=sys.stderr)
        return 1

    # קובץ נפרד לכל מקור שהצליח; כשל לא דורס קובץ מקור קיים
    if hot_days:
        _write_json(HOT_OUTPUT_PATH, _build_payload("hot.net.il", hot_days, now))
        print(f"נשמר {HOT_OUTPUT_PATH.name}: {len(hot_days)} ימים, "
              f"{sum(len(d['programmes']) for d in hot_days)} תוכניות")
    if epg_days:
        _write_json(EPG_OUTPUT_PATH, _build_payload("epg.today", epg_days, now))
        print(f"נשמר {EPG_OUTPUT_PATH.name}: {len(epg_days)} ימים, "
              f"{sum(len(d['programmes']) for d in epg_days)} תוכניות")

    # הקובץ הראשי: מעדיף HOT (לוח גדול יותר). אם HOT חסום בריצה הזו אבל
    # הלוח הרשמי מהלילה עדיין מכסה היום ומחר, שומרים אותו כראשי במקום
    # לדרוס אותו בלוח epg.today של יום אחד בלבד.
    existing_hot_days = None if hot_days else _load_existing_hot_days(today, tomorrow)
    if hot_days:
        payload = _build_payload("hot.net.il", hot_days, now)
    elif existing_hot_days:
        payload = _build_payload("hot.net.il", existing_hot_days, now)
        print("HOT חסום בריצה הזו; הקובץ הראשי נשאר הלוח הרשמי הקיים "
              "(היום ומחר), ו-epg.today נשמר כגיבוי נפרד.")
    else:
        payload = _build_payload("epg.today", epg_days, now)
    payload["sources"] = {
        "hot": _source_status(hot_days or existing_hot_days, hot_error),
        "epg_today": _source_status(epg_days, epg_error),
    }
    payload["hot_error"] = hot_error
    _write_json(OUTPUT_PATH, payload)

    total = sum(len(d["programmes"]) for d in payload["days"])
    print(f"נשמר {OUTPUT_PATH.name}: מקור {payload['source']}, "
          f"{len(payload['days'])} ימים, {total} תוכניות, "
          f"עודכן {payload['updated_at']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
