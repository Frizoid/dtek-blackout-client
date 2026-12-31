"""Fetch DTEK outage schedule for one address and send it to a Telegram chat.

All configuration comes from environment variables (GitHub Actions secrets).
"""

from __future__ import annotations

import asyncio
import datetime
import json
import logging
import os
import re
import sys
import time
import urllib.error
import urllib.request
from contextlib import AsyncExitStack
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from dtek_client import DtekClient
from dtek_client.exceptions import DtekBlockedError
from dtek_client.models import HomeNumResponse, SlotStatus

KYIV = ZoneInfo("Europe/Kyiv")


def env(name: str, default: str | None = None) -> str:
    value = os.environ.get(name, default)
    if value is None or value == "":
        raise SystemExit(f"Missing required environment variable: {name}")
    return value


def flag(name: str) -> bool:
    return os.environ.get(name, "0") == "1"


def _post_json(url: str, payload: dict[str, Any], timeout: float) -> tuple[int, str]:
    """POST JSON with the standard library; follows redirects (302 -> GET), like Apps Script needs."""
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")


def tg_send(token: str, chat_id: str, text: str) -> None:
    status, body = _post_json(
        f"https://api.telegram.org/bot{token}/sendMessage",
        {"chat_id": chat_id, "text": text, "parse_mode": "HTML"},
        20,
    )
    # Never print the URL: it contains the bot token.
    if status != 200:
        raise RuntimeError(f"Telegram API HTTP {status}: {body[:200]}")


def _slot_sort_key(key: str) -> tuple[int, str]:
    return (int(key) if key.isdigit() else 10**6, key)


_TIME_RE = re.compile(r"^\s*(\d{1,2})(?:[:.](\d{2}))?\s*$")


def _to_minutes(part: str) -> int | None:
    m = _TIME_RE.match(part)
    if not m:
        return None
    return int(m.group(1)) * 60 + int(m.group(2) or 0)


def _slot_bounds(key: str, labels: dict[str, str], total: int) -> tuple[int, int]:
    """Return (start, end) in minutes for a slot.

    Real labels are like "00-01" (hourly sites) or "00:00–00:30" (30-min slots).
    Falls back to key arithmetic when the label cannot be parsed.
    """
    label = labels.get(key, "")
    parts = re.split(r"\s*[–—-]\s*", label, maxsplit=1)
    if len(parts) == 2:
        start, end = _to_minutes(parts[0]), _to_minutes(parts[1])
        if start is not None and end is not None:
            if end <= start:  # e.g. "23-00"
                end += 24 * 60
            return start, end
    size = 30 if total > 24 else 60
    idx = int(key) - 1 if key.isdigit() else 0
    return idx * size, (idx + 1) * size


def _fmt(minutes: int) -> str:
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def slots_to_intervals(
    slots: dict[str, SlotStatus], labels: dict[str, str]
) -> list[tuple[str, int, int]]:
    """Convert slot statuses into merged (kind, start_min, end_min) intervals.

    kind is "outage" or "maybe". FIRST/MFIRST = first half of the slot,
    SECOND/MSECOND = second half.
    """
    intervals: list[tuple[str, int, int]] = []
    total = len(slots)
    for key in sorted(slots, key=_slot_sort_key):
        st = slots[key]
        if st.has_outage:
            kind = "outage"
        elif st.may_have_outage:
            kind = "maybe"
        else:
            continue
        start, end = _slot_bounds(key, labels, total)
        mid = (start + end) // 2
        if st in (SlotStatus.FIRST, SlotStatus.MFIRST):
            end = mid
        elif st in (SlotStatus.SECOND, SlotStatus.MSECOND):
            start = mid
        intervals.append((kind, start, end))

    merged: list[list[Any]] = []
    for kind, start, end in sorted(intervals, key=lambda x: (x[1], x[2])):
        if merged and merged[-1][0] == kind and start <= merged[-1][2]:
            merged[-1][2] = max(merged[-1][2], end)
        else:
            merged.append([kind, start, end])
    return [(k, a, b) for k, a, b in merged]


def format_slots(slots: dict[str, SlotStatus], labels: dict[str, str]) -> str:
    """Human-readable ranges (🔴 outage, 🟡 possible) for the Telegram message."""
    merged = slots_to_intervals(slots, labels)
    if not merged:
        return "Відключень не заплановано ✅"
    icons = {"outage": "🔴", "maybe": "🟡"}
    return "\n".join(
        f"{icons[k]} {_fmt(a)}–{_fmt(b)}" + (" (можливо)" if k == "maybe" else "")
        for k, a, b in merged
    )


# ── Google Sheet mode: payload in the same shape as the Yasno API ─────────────
def group_label(group_id: str, names: dict[str, str]) -> str:
    """"GPV4.1" -> "4.1" (falls back to the display name, then to the raw id)."""
    for source in (group_id, names.get(group_id, "")):
        m = re.search(r"(\d+\.\d+)", source)
        if m:
            return m.group(1)
    return group_id


def build_gas_payload(resp: HomeNumResponse, secret: str) -> dict[str, Any]:
    """Build JSON for the Apps Script web app.

    Shape (same as Yasno planned-outages, so the existing sheet code keeps working):
      {"4.1": {"today": {"date","status","slots":[{"start","end","type"}]}, "tomorrow": {...}}}
    start/end are minutes from the start of the day; type is "Definite" or "Possible".
    """
    if resp.fact is None:
        raise RuntimeError("DTEK returned no published schedule (fact is empty).")
    names = resp.preset.sch_names if resp.preset else {}
    labels = resp.preset.time_zone if resp.preset else {}
    today_ts = resp.fact.today_ts
    only = {g.strip() for g in os.environ.get("DTEK_GROUPS", "").split(",") if g.strip()}

    data: dict[str, Any] = {}
    available: set[str] = set()
    for ts_str in sorted(resp.fact.days, key=int):
        ts = int(ts_str)
        if ts == today_ts:
            day_key = "today"
        elif ts == today_ts + 86400:
            day_key = "tomorrow"
        else:
            continue
        date = datetime.datetime.fromtimestamp(ts, KYIV).date().isoformat()
        for group_id, slots in resp.fact.days[ts_str].items():
            label = group_label(group_id, names)
            available.add(label)
            if only and label not in only:
                continue
            slot_list = [
                {"start": a, "end": b, "type": "Definite" if kind == "outage" else "Possible"}
                for kind, a, b in slots_to_intervals(slots, labels)
            ]
            data.setdefault(label, {})[day_key] = {
                "date": date,
                "status": "ScheduleApplies",
                "slots": slot_list,
            }
    missing = only - set(data)
    if missing:
        print(f"WARNING: groups not found in DTEK data: {sorted(missing)}. Available: {sorted(available)}")
    if not data:
        raise RuntimeError(f"No groups in the schedule (DTEK_GROUPS={sorted(only)!r}).")
    return {"source": "dtek-github", "secret": secret, "data": data}


def push_to_gas(url: str, payload: dict[str, Any]) -> str:
    """POST payload to the Apps Script web app. Returns the response text."""
    status, text = _post_json(url, payload, 60)
    body = text[:300]
    # Never print the url/payload: both contain secrets.
    if status != 200 or '"ok":true' not in body.replace(" ", ""):
        raise RuntimeError(f"Apps Script web app: HTTP {status}: {body[:150]}")
    return body


BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)
_FETCH_JS = """
async ({url, body, csrf}) => {
  const r = await fetch(url, {
    method: 'POST',
    credentials: 'same-origin',
    headers: {
      'Content-Type': 'application/x-www-form-urlencoded; charset=UTF-8',
      'X-Requested-With': 'XMLHttpRequest',
      'Accept': 'application/json, text/javascript, */*; q=0.01',
      'X-CSRF-Token': csrf,
    },
    body: body,
  });
  return {status: r.status, text: await r.text()};
}
"""


class BrowserDtekClient:
    """Fetch getHomeNum from inside a real Chromium page (same-origin fetch).

    Used when plain HTTP requests are answered with the Imperva anti-bot challenge:
    the browser clears the challenge, then the AJAX call is made by the page itself,
    so the WAF sees a normal browser (TLS fingerprint, cookies, headers).
    Needs: pip install "dtek-blackout-client[browser]" && playwright install chromium
    """

    def __init__(self, site: str, show_browser: bool = False) -> None:
        from dtek_client.const import DTEK_SITES

        self._base_url, self._schedule_path = DTEK_SITES[site]
        self._show = show_browser
        self._stack = AsyncExitStack()
        self._page: Any = None
        self._csrf: str | None = None

    async def __aenter__(self) -> BrowserDtekClient:
        try:
            from playwright.async_api import async_playwright
            from playwright_stealth import Stealth
        except ImportError as exc:  # pragma: no cover
            raise ImportError(
                'Playwright is not installed. Run: pip install "dtek-blackout-client[browser]" '
                "and then: playwright install chromium"
            ) from exc
        try:
            pw = await self._stack.enter_async_context(Stealth().use_async(async_playwright()))
            browser = await pw.chromium.launch(
                headless=not self._show,
                args=["--disable-blink-features=AutomationControlled"],
            )
            self._stack.push_async_callback(browser.close)
            context = await browser.new_context(
                user_agent=BROWSER_UA, locale="uk-UA", timezone_id="Europe/Kyiv"
            )
            self._page = await context.new_page()
            url = f"{self._base_url}{self._schedule_path}"
            print("Browser: opening the schedule page...", flush=True)
            await self._page.goto(url, wait_until="domcontentloaded", timeout=60000)
            try:
                await self._page.wait_for_selector(
                    'meta[name="csrf-token"]', state="attached", timeout=90000
                )
            except Exception as exc:
                raise DtekBlockedError(
                    "Browser could not clear the DTEK anti-bot challenge (no csrf-token meta)."
                ) from exc
            self._csrf = await self._page.get_attribute('meta[name="csrf-token"]', "content")
            print("Browser: challenge cleared, CSRF token found.", flush=True)
        except BaseException:
            await self._stack.aclose()
            raise
        return self

    async def __aexit__(self, *exc_info: Any) -> None:
        await self._stack.aclose()

    async def _call(self, form: dict[str, str]) -> Any:
        """POST one AJAX form from inside the page; return the decoded JSON payload."""
        from urllib.parse import urlencode

        result = await self._page.evaluate(
            _FETCH_JS,
            {"url": f"{self._base_url}/ua/ajax", "body": urlencode(form), "csrf": self._csrf or ""},
        )
        status, text = int(result["status"]), str(result["text"])
        if "_Incapsula_Resource" in text:
            raise DtekBlockedError("DTEK returned an anti-bot challenge inside the browser.")
        if status >= 400:
            raise RuntimeError(f"DTEK AJAX HTTP {status} (browser mode): {text[:120]}")
        try:
            return json.loads(text)
        except ValueError as exc:
            raise RuntimeError(f"DTEK AJAX returned non-JSON: {text[:120]}") from exc

    @staticmethod
    def _home_num_form(city: str, street: str) -> dict[str, str]:
        from dtek_client.const import FORCE_UPDATE_FACT, METHOD_GET_HOME_NUM

        return {
            "method": METHOD_GET_HOME_NUM,
            "data[0][name]": "city",
            "data[0][value]": city,
            "data[1][name]": "street",
            "data[1][value]": street,
            "data[2][name]": "updateFact",
            "data[2][value]": FORCE_UPDATE_FACT,
        }

    async def get_home_num(self, city: str, street: str) -> HomeNumResponse:
        payload = await self._call(self._home_num_form(city, street))
        if isinstance(payload, dict) and payload.get("result") is False:
            # Usually "street not found": the exact spelling on the site differs (quotes etc.).
            streets_raw = await self._call({"method": "getStreets"})
            names = extract_streets(streets_raw, city)
            canonical = resolve_street(names, street)
            if canonical and canonical != street:
                print(f"Street name taken from the DTEK list: {canonical!r}", flush=True)
                payload = await self._call(self._home_num_form(city, canonical))
            elif not canonical:
                close = suggest_streets(names, street)
                hint = f" Closest names on the site: {close}" if close else " City/street list is empty."
                raise RuntimeError(f"Street not found on DTEK site.{hint}")
        if isinstance(payload, dict) and payload.get("result") is False:
            raise RuntimeError(f"DTEK AJAX returned result=false: {str(payload)[:200]}")
        return HomeNumResponse.model_validate(payload)


_QUOTE_CHARS = dict.fromkeys(map(ord, "\"'`«»“”„‟’ʼ‘′″"), None)
_PREFIXES = (
    ("вулиця ", "вул. "), ("проспект ", "просп. "), ("бульвар ", "бульв. "),
    ("провулок ", "пров. "), ("площа ", "пл. "), ("шосе ", "шосе "),
)


def norm_street(name: str) -> str:
    """Normalize a street name: case, quotes/apostrophes, spaces, long street-type prefixes."""
    text = " ".join(name.translate(_QUOTE_CHARS).lower().split())
    for long, short in _PREFIXES:
        if text.startswith(long):
            text = short + text[len(long):]
            break
    return text


def extract_streets(raw: Any, city: str) -> list[str]:
    """Street names for `city` from a getStreets payload (flat list or {city: [streets]})."""
    data = raw.get("streets", raw.get("data", {})) if isinstance(raw, dict) else {}
    if isinstance(data, list):
        return [str(x) for x in data if x]
    if isinstance(data, dict):
        wanted = city.lower().strip()
        for key, value in data.items():
            if str(key).lower().strip() == wanted and isinstance(value, list):
                return [str(x) for x in value if x]
    return []


def resolve_street(names: list[str], street: str) -> str | None:
    """Return the exact name from the site list that matches `street` ignoring quotes/case."""
    wanted = norm_street(street)
    matches = [n for n in names if norm_street(n) == wanted]
    return matches[0] if matches else None


def suggest_streets(names: list[str], street: str, limit: int = 6) -> list[str]:
    import difflib

    index = {norm_street(n): n for n in names}
    close = difflib.get_close_matches(norm_street(street), list(index), n=limit, cutoff=0.6)
    return [index[c] for c in close]


async def make_client(site: str, browser: bool = False) -> Any:
    if flag("DTEK_STUB"):
        from dtek_client.stub_client import StubDtekClient

        return StubDtekClient(site)
    if browser:
        return BrowserDtekClient(site, show_browser=flag("DTEK_SHOW_BROWSER"))
    return DtekClient(site, timeout=30.0)


# ── State (change detection) ──────────────────────────────────────────────────
# The state file holds only schedule text and the last error notice — no secrets,
# no address. In GitHub Actions it is persisted between runs with actions/cache.
STATE_FILE = Path(os.environ.get("STATE_FILE", ".state/last.json"))
ERROR_COOLDOWN_SEC = 6 * 3600  # repeat the same error notice at most every 6 hours


def load_state() -> dict[str, Any]:
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_state(state: dict[str, Any]) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")


def schedule_changed(old: dict[str, str], new: dict[str, str]) -> bool:
    """True if any currently published day is new or differs from the stored one.

    Days that merely disappeared (yesterday after midnight) do not count as a change.
    """
    return any(old.get(key) != value for key, value in new.items())


def build_message(
    resp: HomeNumResponse, city: str, street: str, house: str
) -> tuple[str, dict[str, str]]:
    """Return (message_text, signature). The signature has no timestamps in it."""
    entry = resp.find_house(house)
    if entry is None:
        raise RuntimeError(
            f"House {house!r} not found. Available: {', '.join(sorted(resp.houses)[:30])}"
        )
    now = datetime.datetime.now(KYIV).strftime("%d.%m.%Y %H:%M")
    head = [f"<b>Графік відключень</b> ({now})", f"{city}, {street}, {house}"]

    if entry.is_excluded:
        body = "Адреса не входить до графіків відключень."
        return "\n".join(head + [body]), {"_status": body}
    if entry.is_multi_group:
        body = (
            f"Складна схема підключення, групи: {', '.join(entry.group_ids)}. "
            "Точний прогноз неможливий."
        )
        return "\n".join(head + [body]), {"_status": body}

    group = entry.primary_group or "?"
    names = resp.preset.sch_names if resp.preset else {}
    head.append(f"Черга: {names.get(group, group)}")
    if resp.update_timestamp:
        head.append(f"Оновлено ДТЕК: {resp.update_timestamp}")

    labels = resp.preset.time_zone if resp.preset else {}
    if resp.fact is None:
        return "\n".join(head + ["\nФактичний графік не опубліковано."]), {"_status": "no-fact"}

    today_ts = resp.fact.today_ts
    sig: dict[str, str] = {"_group": group}
    sections: list[str] = []
    have_tomorrow = False
    for ts_str in sorted(resp.fact.days, key=int):
        slots = resp.fact.days[ts_str].get(group)
        if not slots:
            continue
        ts = int(ts_str)
        date = datetime.datetime.fromtimestamp(ts, KYIV).date()
        if ts == today_ts:
            name = "Сьогодні"
        elif ts == today_ts + 86400:
            name, have_tomorrow = "Завтра", True
        else:
            name = "Графік"
        text = format_slots(slots, labels)
        sections.append(f"\n<b>{name}</b> ({date:%d.%m}):\n{text}")
        sig[date.isoformat()] = text
    if not have_tomorrow:
        sections.append("\n<b>Завтра:</b>\nще не опубліковано")
    if len(sig) == 1:
        sig["_status"] = "empty"
    return "\n".join(head + sections), sig


async def fetch_home_num(site: str, city: str, street: str) -> HomeNumResponse:
    """Fetch the schedule with retries.

    DTEK_MODE: "http" (plain requests), "browser" (real Chromium), or "auto" (default):
    start with plain HTTP and switch to the browser if the anti-bot challenge appears.
    """
    mode = os.environ.get("DTEK_MODE", "auto").lower()
    attempts = max(1, int(os.environ.get("DTEK_ATTEMPTS", "3")))
    pause = int(os.environ.get("DTEK_RETRY_PAUSE", "45"))
    use_browser = mode == "browser"
    last: Exception | None = None
    for attempt in range(1, attempts + 1):
        try:
            client = await make_client(site, browser=use_browser)
            async with client:
                return await client.get_home_num(city, street)
        except ImportError:
            raise  # Playwright is missing: retrying will not help
        except Exception as exc:  # noqa: BLE001
            last = exc
            label = "browser" if use_browser else "http"
            print(f"Attempt {attempt}/{attempts} ({label}) failed: {type(exc).__name__}: {exc}", flush=True)
            switching = mode == "auto" and not use_browser and isinstance(exc, DtekBlockedError)
            if switching:
                use_browser = True
                print("Switching to the real-browser mode.", flush=True)
            if attempt < attempts and not switching:
                await asyncio.sleep(pause)
    assert last is not None
    raise last


async def main() -> int:
    logging.basicConfig(level=logging.DEBUG if flag("DTEK_DEBUG") else logging.INFO)
    site, city, street, house = (
        env("DTEK_SITE"),
        env("DTEK_CITY"),
        env("DTEK_STREET"),
        env("DTEK_HOUSE"),
    )
    dry_run = flag("DRY_RUN")

    resp = await fetch_home_num(site, city, street)  # ONE request: houses + preset + fact

    if flag("DTEK_DEBUG"):
        print("update_timestamp:", resp.update_timestamp)
        if resp.fact:
            print("fact today_ts:", resp.fact.today_ts, "days:", list(resp.fact.days))
        if resp.preset:
            print("time_zone sample:", dict(list(resp.preset.time_zone.items())[:4]))

    gas_url = os.environ.get("GAS_WEBAPP_URL", "")
    if gas_url:  # Google Sheet mode: the sheet's own script detects changes and notifies
        payload = build_gas_payload(resp, env("GAS_SECRET"))
        if dry_run:
            safe = {**payload, "secret": "***"}
            print(json.dumps(safe, ensure_ascii=False, indent=1)[:3000])
            print("[dry-run] nothing sent to Apps Script")
            return 0
        push_to_gas(gas_url, payload)
        groups = ", ".join(sorted(payload["data"]))
        print(f"Sent to Apps Script. Groups: {groups}")
        return 0

    text, sig = build_message(resp, city, street, house)
    state = load_state()
    old_sig = state.get("sig") or {}
    needs_send = flag("FORCE_SEND") or not old_sig or schedule_changed(old_sig, sig)

    if dry_run:
        print(text)
        print(f"[dry-run] would send: {needs_send} (state untouched)")
        return 0

    if not needs_send:
        print("No changes in the schedule - nothing to send.")
        if state.pop("error", None) is not None:
            save_state(state)
        return 0

    tg_send(env("TELEGRAM_BOT_TOKEN"), env("TELEGRAM_CHAT_ID"), text)
    state["sig"] = sig
    state.pop("error", None)
    save_state(state)  # saved only after a successful send
    print("Message sent.")
    return 0


def _report_failure(text: str) -> None:
    """Send a short error notice (at most once per cooldown for the same error)."""
    token, chat = os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    if flag("DRY_RUN") or not token or not chat:
        return
    text = text[:300]
    state = load_state()
    last = state.get("error") or {}
    if last.get("text") == text and time.time() - float(last.get("ts", 0)) < ERROR_COOLDOWN_SEC:
        return
    try:
        tg_send(token, chat, f"⚠️ dtek-notify: {text}")
        state["error"] = {"text": text, "ts": time.time()}
        save_state(state)
    except Exception:  # noqa: BLE001
        pass


def run() -> int:
    try:
        return asyncio.run(main())
    except SystemExit as exc:
        # SystemExit(0)/None is a normal exit; only real failures are reported.
        if exc.code not in (0, None):
            _report_failure(str(exc.code))
        raise
    except Exception as exc:  # noqa: BLE001
        _report_failure(f"{type(exc).__name__}: {exc}")
        raise


if __name__ == "__main__":
    sys.exit(run())
