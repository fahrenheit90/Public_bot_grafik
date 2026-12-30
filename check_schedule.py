from datetime import date, datetime, timedelta
import html
import json
import os
import re
import time
from typing import Any
from zoneinfo import ZoneInfo
import requests

BOT_TOKEN = os.environ["BOT_TOKEN"].strip()
CHAT_ID = os.environ["CHAT_ID"].strip()
THREAD_ID = int(os.environ["THREAD_ID"].strip())
TARGET_QUEUE = os.environ.get("TARGET_QUEUE", "17.1")
STATE_FILE = os.environ.get("STATE_FILE", "dtek_17_1_state.json")
LOCAL_TZ = ZoneInfo("Europe/Kyiv")

EMERGENCY_KEY = "_emergency_active"
EMERGENCY_STATUS = "EmergencyShutdowns"
SOURCE_YASNO = "YASNO API"
SOURCE_ALERTS = "alerts.energy"

YASNO_URL = (
    "https://app.yasno.ua/api/blackout-service/public/shutdowns/"
    "regions/3/dsos/301/planned-outages"
)
ALERTS_ENERGY_BASE_URL = (
    "https://alerts.energy/dnipropetrovska-oblast/dtek-oblenergo"
)
REGION_LABEL = "Днепр и область — ДТЭК"
WEEKDAYS_RU = [
    "Понедельник",
    "Вторник",
    "Среда",
    "Четверг",
    "Пятница",
    "Суббота",
    "Воскресенье",
]

ALERTS_UPDATED_RE = re.compile(
    r'Оновлення графіка обраної черги(?:(?!</p>).)*?<time[^>]*datetime="([^"]+)"',
    re.DOTALL,
)
ALERTS_INTERVAL_RE = re.compile(
    r'<time[^>]*datetime="([^"]+)"[^>]*>(\d{2}:\d{2})</time>\s*'
    r'<span[^>]*aria-label="до"[^>]*>[^<]*</span>\s*'
    r'<time[^>]*datetime="([^"]+)"[^>]*>(\d{2}:\d{2})</time>'
)
ALERTS_UNPUBLISHED_MARKERS = (
    "Графік на обрану дату ще не опублікований",
    "Інтервали ще не опубліковано",
)

TG_API_BASE = f"https://api.telegram.org/bot{BOT_TOKEN}"


def send_to_topic(text: str) -> None:
    payload = {
        "chat_id": CHAT_ID,
        "message_thread_id": THREAD_ID,
        "text": text,
        "parse_mode": "HTML",
    }
    resp = requests.post(f"{TG_API_BASE}/sendMessage", json=payload, timeout=15)
    if not resp.ok:
        print(f"[TG ERROR] status={resp.status_code} body={resp.text}")
        resp.raise_for_status()


def parse_date_key(date_str: str) -> date | None:
    try:
        return datetime.strptime(date_str, "%d.%m.%Y").date()
    except ValueError:
        return None


def format_updated_at(raw_ts: str) -> str:
    if not raw_ts or raw_ts == "неизвестно":
        return "неизвестно"
    try:
        dt = datetime.fromisoformat(raw_ts.replace("Z", "+00:00"))
        if dt.tzinfo is not None:
            dt = dt.astimezone(LOCAL_TZ)
        return dt.strftime("%d.%m.%Y %H:%M")
    except ValueError:
        return raw_ts


def _to_minutes(hhmm: str) -> int:
    h, m = hhmm.split(":")
    return int(h) * 60 + int(m)


def merge_intervals(intervals: list[list[str]]) -> list[list[str]]:
    if not intervals:
        return []
    pairs = sorted((_to_minutes(s), _to_minutes(e)) for s, e in intervals)
    merged: list[list[int]] = [[pairs[0][0], pairs[0][1]]]
    for start, end in pairs[1:]:
        if start <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    return [
        [f"{s // 60:02d}:{s % 60:02d}", f"{e // 60:02d}:{e % 60:02d}"]
        for s, e in merged
    ]


def format_status_ru(status: str | None) -> str:
    if status == EMERGENCY_STATUS:
        return "экстренные (аварийные) отключения"
    if status == "ScheduleApplies":
        return "действует плановый график"
    if status == "WaitingForSchedule":
        return "ожидается публикация графика"
    if status:
        return f"статус YASNO: {status}"
    return "неизвестно"


def parse_yasno_data(
    data: dict[str, Any], today_dt: date
) -> tuple[
    str,
    dict[str, list[list[str]] | None],
    dict[str, str],
    dict[str, str],
]:
    queue_data = data.get(TARGET_QUEUE)
    if not isinstance(queue_data, dict):
        raise ValueError(
            f"Очередь {TARGET_QUEUE} не найдена в ответе YASNO API. "
            f"Ключи: {sorted(data.keys())[:25]}"
        )

    updated_str = format_updated_at(str(queue_data.get("updatedOn") or "неизвестно"))
    tomorrow_dt = today_dt + timedelta(days=1)
    today_str = today_dt.strftime("%d.%m.%Y")
    tomorrow_str = tomorrow_dt.strftime("%d.%m.%Y")
    allowed_dates = {today_dt: today_str, tomorrow_dt: tomorrow_str}

    day_outages: dict[str, list[list[str]] | None] = {
        today_str: None,
        tomorrow_str: None,
    }
    day_notes: dict[str, str] = {}
    day_statuses: dict[str, str] = {}

    for day_key in ("today", "tomorrow"):
        entry = queue_data.get(day_key)
        if not isinstance(entry, dict):
            continue

        raw_date = entry.get("date")
        if not raw_date:
            continue
        try:
            entry_dt = datetime.fromisoformat(str(raw_date).replace("Z", "+00:00"))
            if entry_dt.tzinfo is not None:
                entry_dt = entry_dt.astimezone(LOCAL_TZ)
            entry_date = entry_dt.date()
        except ValueError:
            continue

        date_str = allowed_dates.get(entry_date)
        if not date_str:
            continue

        status = str(entry.get("status") or "").strip()
        if status:
            day_statuses[date_str] = status

        if status == "ScheduleApplies":
            raw_slots = entry.get("slots")
            if not isinstance(raw_slots, list):
                continue
            intervals: list[list[str]] = []
            for slot in raw_slots:
                if not isinstance(slot, dict):
                    continue
                if slot.get("type") == "Definite":
                    start_min = slot.get("start")
                    end_min = slot.get("end")
                    if isinstance(start_min, (int, float)) and isinstance(end_min, (int, float)):
                        if end_min > start_min:
                            sh, sm = divmod(int(start_min), 60)
                            eh, em = divmod(int(end_min), 60)
                            intervals.append([f"{sh:02d}:{sm:02d}", f"{eh:02d}:{em:02d}"])
            day_outages[date_str] = merge_intervals(intervals)
        elif status == "WaitingForSchedule":
            day_outages[date_str] = None
            print(f"[YASNO] Для {date_str} статус WaitingForSchedule (графика ещё нет).")
        elif status == EMERGENCY_STATUS:
            day_outages[date_str] = None
            day_notes[date_str] = "экстренные отключения"
            print(f"[YASNO] Для {date_str} статус {EMERGENCY_STATUS} (экстренные отключения).")
        else:
            day_outages[date_str] = None
            if status:
                day_notes[date_str] = f"статус YASNO: {status}"
            print(f"[YASNO] Нестандартный статус для {date_str}: {status!r}")

    return updated_str, day_outages, day_notes, day_statuses


def fetch_from_yasno(
    today_dt: date,
) -> tuple[
    str,
    dict[str, list[list[str]] | None],
    dict[str, str],
    dict[str, str],
]:
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/131.0.0.0 Safari/537.36"
        ),
        "Accept": "application/json, text/plain, */*",
        "Cache-Control": "no-cache",
        "Pragma": "no-cache",
    }
    resp = requests.get(
        YASNO_URL, headers=headers, params={"t": int(time.time())}, timeout=20
    )
    resp.raise_for_status()
    data = resp.json()
    if not isinstance(data, dict):
        raise ValueError("Ответ YASNO API не является JSON-объектом.")
    return parse_yasno_data(data, today_dt)


def _format_alerts_interval(
    start_iso: str, end_iso: str, expected_date: date
) -> list[str] | None:
    try:
        start_dt = datetime.fromisoformat(
            start_iso.replace("Z", "+00:00")
        ).astimezone(LOCAL_TZ)
        end_dt = datetime.fromisoformat(
            end_iso.replace("Z", "+00:00")
        ).astimezone(LOCAL_TZ)
    except ValueError:
        return None

    if start_dt.date() != expected_date or end_dt <= start_dt:
        return None

    start_str = start_dt.strftime("%H:%M")
    if end_dt.date() == expected_date:
        end_str = end_dt.strftime("%H:%M")
    elif (
        end_dt.date() == expected_date + timedelta(days=1)
        and end_dt.hour == 0
        and end_dt.minute == 0
    ):
        end_str = "24:00"
    else:
        return None

    return [start_str, end_str]


def parse_alerts_energy_html(
    html_text: str, expected_date: date
) -> tuple[str | None, list[list[str]] | None]:
    updated_match = ALERTS_UPDATED_RE.search(html_text)
    updated_str = format_updated_at(updated_match.group(1)) if updated_match else None

    intervals: list[list[str]] = []
    for match in ALERTS_INTERVAL_RE.finditer(html_text):
        pair = _format_alerts_interval(
            match.group(1), match.group(3), expected_date
        )
        if pair is not None:
            intervals.append(pair)

    if intervals:
        return updated_str, merge_intervals(intervals)

    if any(marker in html_text for marker in ALERTS_UNPUBLISHED_MARKERS):
        print(
            f"[ALERTS.ENERGY] Для {expected_date.strftime('%d.%m.%Y')} "
            "график ещё не опубликован."
        )
    else:
        print(
            f"[ALERTS.ENERGY] Для {expected_date.strftime('%d.%m.%Y')} "
            "интервалы не найдены."
        )
    return updated_str, None


def fetch_from_alerts_energy(
    expected_date: date, is_tomorrow: bool
) -> tuple[str | None, list[list[str]] | None]:
    url = f"{ALERTS_ENERGY_BASE_URL}/{TARGET_QUEUE}"
    if is_tomorrow:
        url = f"{url}/zavtra"

    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/131.0.0.0 Safari/537.36"
        ),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "uk-UA,uk;q=0.9,ru;q=0.8",
        "Cache-Control": "no-cache",
        "Pragma": "no-cache",
    }
    try:
        resp = requests.get(url, headers=headers, timeout=20)
        resp.raise_for_status()
        updated_str, intervals = parse_alerts_energy_html(resp.text, expected_date)
        print(
            f"[ALERTS.ENERGY] HTTP {resp.status_code} | "
            f"{expected_date.strftime('%d.%m.%Y')} | "
            f"обновлено={updated_str or 'неизвестно'} | "
            f"{format_day_status_log(intervals)}"
        )
        return updated_str, intervals
    except Exception as exc:
        print(
            f"[ALERTS.ENERGY ERROR] {url} -> {type(exc).__name__}: {exc}"
        )
        return None, None


def format_day_status_log(outages: list[list[str]] | None) -> str:
    if outages is None:
        return "информации нет"
    if len(outages) == 0:
        return "отключений не планируется"
    return ", ".join(f"{s[0]}–{s[1]}" for s in outages)


def build_emergency_message(
    is_emergency_now: bool,
    updated_str: str,
    today_str: str,
    today_status: str | None,
    restored_outages: list[list[str]] | None = None,
    restored_source: str | None = None,
) -> str:
    if is_emergency_now:
        title = "🚨 <b>Введены экстренные отключения!</b>"
        body = f"На <b>{today_str}</b> плановый график временно не действует."
    else:
        title = "✅ <b>Экстренные отключения отменены!</b>"
        status_text = html.escape(format_status_ru(today_status))
        body = f"На <b>{today_str}</b>: {status_text}."
        if restored_outages is not None:
            src_note = (
                f" ({html.escape(restored_source)})"
                if restored_source and restored_source != SOURCE_YASNO
                else ""
            )
            if len(restored_outages) == 0:
                body += f"\n• отключений не планируется{src_note}"
            else:
                intervals = "\n".join(f"• {s} – {e}" for s, e in restored_outages)
                body += f"\n\nГрафик на <b>{today_str}</b>{src_note}:\n{intervals}"

    return "\n".join([
        f"{title}\n",
        f"⚡️ <b>{REGION_LABEL} | Группа {TARGET_QUEUE}</b>",
        f"🕒 <i>Обновлено: {html.escape(updated_str)}</i>",
        f"📡 <i>Источник: {SOURCE_YASNO}</i>\n",
        body,
    ])


def build_message(
    yasno_updated_str: str,
    alerts_updated_by_date: dict[str, str],
    current_days: dict[str, list[list[str]] | None],
    day_sources: dict[str, str],
    day_meta: dict[str, tuple[str, str]],
    day_notes: dict[str, str],
    is_first_run: bool,
    new_dates: set[str],
    modified_dates: set[str],
) -> str:
    if is_first_run:
        prefix = ""
    elif modified_dates:
        prefix = "🔄 <b>Изменение в графике!</b>\n\n"
    else:
        prefix = "🆕 <b>Добавлен новый график!</b>\n\n"

    published_sources = {
        day_sources[d]
        for d, outages in current_days.items()
        if outages is not None and d in day_sources
    }
    has_yasno = SOURCE_YASNO in published_sources
    has_alerts = SOURCE_ALERTS in published_sources

    alerts_timestamps = [
        alerts_updated_by_date[d]
        for d, outages in current_days.items()
        if outages is not None
        and day_sources.get(d) == SOURCE_ALERTS
        and d in alerts_updated_by_date
    ]
    alerts_updated_str = alerts_timestamps[0] if alerts_timestamps else "неизвестно"

    lines = [
        f"{prefix}⚡️ <b>{REGION_LABEL} | Группа {TARGET_QUEUE}</b>",
    ]
    if has_yasno and has_alerts:
        lines.append(f"🕒 <i>Обновлено YASNO: {html.escape(yasno_updated_str)}</i>")
        lines.append(
            f"🕒 <i>Обновлено {SOURCE_ALERTS}: {html.escape(alerts_updated_str)}</i>"
        )
        lines.append(
            f"📡 <i>Источник: {SOURCE_YASNO} + {SOURCE_ALERTS} (резерв)</i>\n"
        )
    elif has_alerts:
        lines.append(f"🕒 <i>Обновлено: {html.escape(alerts_updated_str)}</i>")
        lines.append(
            f"📡 <i>Источник: {SOURCE_ALERTS} (резерв; на YASNO данных нет)</i>\n"
        )
    else:
        lines.append(f"🕒 <i>Обновлено: {html.escape(yasno_updated_str)}</i>")
        lines.append(f"📡 <i>Источник: {SOURCE_YASNO}</i>\n")

    for formatted_date, outages in current_days.items():
        day_label, weekday = day_meta.get(formatted_date, ("", ""))
        meta_parts = [p for p in (day_label, weekday) if p]
        meta = f" ({', '.join(meta_parts)})" if meta_parts else ""

        tags: list[str] = []
        if formatted_date in new_dates:
            tags.append("<i>• новое</i>")
        elif formatted_date in modified_dates:
            tags.append("<i>• изменено</i>")
        if outages is not None and day_sources.get(formatted_date) == SOURCE_ALERTS:
            tags.append(f"<i>• {SOURCE_ALERTS}</i>")
        tag_str = f" {' '.join(tags)}" if tags else ""

        lines.append(f"📅 <b>{formatted_date}</b>{meta}{tag_str}:")
        note = day_notes.get(formatted_date)
        if outages is None:
            if note:
                lines.append(f"  • информации нет ({html.escape(note)})")
            else:
                lines.append("  • информации нет")
        elif len(outages) == 0:
            lines.append("  • отключений не планируется")
        else:
            if note == "экстренные отключения":
                lines.append(
                    "  <i>⚠️ Экстренные отключения — график может не действовать</i>"
                )
            for start, end in outages:
                lines.append(f"  • {start} – {end}")

    return "\n".join(lines)


def load_state() -> dict[str, Any] | None:
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            if isinstance(data, dict) and data:
                return data
    return None


def save_state(state_obj: dict[str, Any]) -> None:
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state_obj, f, ensure_ascii=False, indent=2)


def main() -> None:
    today_dt = datetime.now(LOCAL_TZ).date()
    tomorrow_dt = today_dt + timedelta(days=1)
    today_str = today_dt.strftime("%d.%m.%Y")
    tomorrow_str = tomorrow_dt.strftime("%d.%m.%Y")

    day_meta = {
        today_str: ("Сегодня", WEEKDAYS_RU[today_dt.weekday()]),
        tomorrow_str: ("Завтра", WEEKDAYS_RU[tomorrow_dt.weekday()]),
    }

    updated_str, current_days, day_notes, day_statuses = fetch_from_yasno(today_dt)
    today_status = day_statuses.get(today_str)

    day_sources: dict[str, str] = {
        d: SOURCE_YASNO for d, v in current_days.items() if v is not None
    }
    alerts_updated_by_date: dict[str, str] = {}

    for target_dt, date_str, is_tomorrow in (
        (today_dt, today_str, False),
        (tomorrow_dt, tomorrow_str, True),
    ):
        if current_days.get(date_str) is None:
            fb_updated, fb_intervals = fetch_from_alerts_energy(
                target_dt, is_tomorrow
            )
            if fb_intervals is not None:
                current_days[date_str] = fb_intervals
                day_sources[date_str] = SOURCE_ALERTS
                if fb_updated:
                    alerts_updated_by_date[date_str] = fb_updated

    summary = " | ".join(
        f"{d} [{day_sources.get(d, '—')}]: {format_day_status_log(current_days[d])}"
        for d in (today_str, tomorrow_str)
    )
    print(
        f"[SOURCE] {SOURCE_YASNO} обновлено={updated_str} | "
        f"today_status={today_status or 'неизвестно'} | {summary}"
    )

    last_state = load_state()
    is_first_run = last_state is None
    base_state = last_state or {}

    published_current = {
        d: v for d, v in current_days.items() if v is not None
    }
    new_dates = (
        {d for d in published_current if d not in base_state}
        if not is_first_run
        else set()
    )
    modified_dates = (
        {
            d
            for d in published_current
            if d in base_state and published_current[d] != base_state[d]
        }
        if not is_first_run
        else set()
    )
    will_send_schedule = bool(
        (is_first_run and published_current) or new_dates or modified_dates
    )

    pruned_state: dict[str, Any] = {}
    for date_key, slots in base_state.items():
        parsed = parse_date_key(date_key)
        if parsed is not None and parsed >= today_dt:
            pruned_state[date_key] = slots

    was_emergency = bool(base_state.get(EMERGENCY_KEY, False))
    next_emergency_flag = was_emergency
    emergency_changed = False

    if today_status:
        is_emergency_now = today_status == EMERGENCY_STATUS
        next_emergency_flag = is_emergency_now
        emergency_changed = is_emergency_now != was_emergency
    else:
        print(
            f"[YASNO] Статус на сегодня ({today_str}) отсутствует — "
            "флаг экстренных отключений не меняем."
        )

    if emergency_changed:
        restored_outages = (
            published_current.get(today_str)
            if not next_emergency_flag and not will_send_schedule
            else None
        )
        emergency_text = build_emergency_message(
            is_emergency_now=next_emergency_flag,
            updated_str=updated_str,
            today_str=today_str,
            today_status=today_status,
            restored_outages=restored_outages,
            restored_source=day_sources.get(today_str),
        )
        send_to_topic(emergency_text)
        intermediate_state = dict(pruned_state)
        intermediate_state[EMERGENCY_KEY] = next_emergency_flag
        save_state(intermediate_state)
        print(
            "Уведомление об экстренных отключениях отправлено "
            f"({EMERGENCY_KEY}={next_emergency_flag})."
        )
    else:
        intermediate_state = base_state

    next_state = dict(pruned_state)
    next_state.update(published_current)
    next_state[EMERGENCY_KEY] = next_emergency_flag

    if will_send_schedule:
        message_text = build_message(
            updated_str,
            alerts_updated_by_date,
            current_days,
            day_sources,
            day_meta,
            day_notes,
            is_first_run,
            new_dates,
            modified_dates,
        )
        send_to_topic(message_text)
        save_state(next_state)
        print("Уведомление о графике отправлено и состояние сохранено.")
    elif next_state != intermediate_state:
        save_state(next_state)
        print(
            "Состояние обновлено (очистка старых дней / флаг экстренных) — "
            "уведомление о графике не требуется."
        )
    elif not published_current:
        if not emergency_changed:
            print("Информации по графику на сегодня и завтра пока нет — уведомление не отправляется.")
    elif not emergency_changed:
        print("Изменений по очереди не обнаружено.")


if __name__ == "__main__":
    main()
