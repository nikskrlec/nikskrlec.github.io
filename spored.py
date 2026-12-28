"""Spored postaj za televizor: python tv/spored.py [datoteka]

Prebere javne sporede postaj in jih zapiše v eno datoteko (tv/splet/spored.json).
Na GitHubu jo večkrat na dan požene .github/workflows/spored.yml, zato računalnik
ni potreben. Rabi samo Python, brez dodatkov.

{"narejeno": čas, "postaje": {"val-202": [[začetek, konec, "Oddaja", "tema"], ...]}}
Časi so v sekundah od leta 1970; konec 0 pomeni, da ga postaja ni objavila.
"""

import html
import json
import re
import sys
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

KEEP_S = 36 * 3600                      # how far ahead: the TV has a schedule even if GitHub is late
NEWS = re.compile(r"(Novice|Poročila|Obvestila|Vijesti|Kratke vijesti)$")


def fetch(url: str) -> str:
    request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (radio schedule)"})
    with urllib.request.urlopen(request, timeout=20) as r:
        return r.read().decode("utf-8", "replace")


def clean(text, limit: int = 110) -> str:
    text = re.sub(r"<[^>]+>", " ", html.unescape(html.unescape(str(text or ""))))
    text = re.sub(r"\s+", " ", text).strip(" -–|")
    return text if len(text) <= limit else text[:limit].rsplit(" ", 1)[0].rstrip(" ,.;:-–") + " …"


def at(zone: str, day: datetime, clock: str) -> int:
    """Local time of the station, e.g. '17:30', as seconds since 1970."""
    h, m = (int(x) for x in clock.split(":")[:2])
    return int((datetime(day.year, day.month, day.day, tzinfo=ZoneInfo(zone)) + timedelta(hours=h, minutes=m)).timestamp())


def iso(text: str) -> int:
    return int(datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp())


# Every source gets the days wanted and returns (start, end or 0, title, topic).

def radiofrance(days):
    for day in days:
        page = fetch(f"https://www.radiofrance.fr/franceinter/grille-programmes?date={day:%d-%m-%Y}")
        for start, text, title in re.findall(
                r'startTimeUnix:(\d+),titleProps:\{.{0,400}?text:("(?:[^"\\]|\\.)*"),title:("(?:[^"\\]|\\.)*")', page):
            yield int(start), 0, json.loads(title), json.loads(text)


def rai(days):
    for day in days:
        data = json.loads(fetch(f"https://www.raiplaysound.it/palinsesto/app/rai-radio-3/{day:%d-%m-%Y}.json"))
        for e in data["events"]:
            start = at("Europe/Rome", datetime.strptime(e["date"], "%d/%m/%Y"), e["hour"])
            h, m, s = (int(x) for x in e["duration"].split(":"))
            yield start, start + h * 3600 + m * 60 + s, e["title"], e.get("episode_title")


def sverigesradio(days):
    for day in days:
        data = json.loads(fetch(f"https://api.sr.se/api/v2/scheduledepisodes?channelid=701&format=json&pagination=false&date={day:%Y-%m-%d}"))
        for e in data["schedule"]:
            start, end = (int(re.search(r"\d+", e[k])[0]) // 1000 for k in ("starttimeutc", "endtimeutc"))
            yield start, end, e["title"], e.get("description")


def bbc(service):
    def read(days):
        for day in days:
            page = fetch(f"https://www.bbc.co.uk/sounds/schedules/{service}/{day:%Y-%m-%d}")
            data = json.loads(re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', page, re.S)[1])
            for e in broadcasts(data):
                titles = e.get("titles") or {}
                topic = titles.get("secondary") or ""
                if re.fullmatch(r"[\d/]+", topic):                      # only the date of the show
                    topic = (e.get("synopses") or {}).get("short")
                yield iso(e["start"]), iso(e["end"]), titles.get("primary"), topic
    return read


def broadcasts(node):
    if isinstance(node, dict):
        if node.get("type") == "broadcast_summary":
            yield node
        else:
            for x in node.values():
                yield from broadcasts(x)
    elif isinstance(node, list):
        for x in node:
            yield from broadcasts(x)


def hrt(days):
    page = fetch("https://raspored.hrt.hr/format/xmltv.xml?mreza=30")
    for start, stop, body in re.findall(r'<programme [^>]*start="(\d{14})[^"]*" stop="(\d{14})[^"]*">(.*?)</programme>', page, re.S):
        # Marked +000, but these are Croatian times.
        a, b = (int(datetime.strptime(x, "%Y%m%d%H%M%S").replace(tzinfo=ZoneInfo("Europe/Zagreb")).timestamp()) for x in (start, stop))
        topic = re.search(r"<(?:sub-title|desc)[^>]*>(.*?)</", body, re.S)
        yield a, b, re.search(r"<title[^>]*>(.*?)</title>", body, re.S)[1], topic and topic[1]


def rtvslo(name):
    def read(days):
        for day in days:
            page = fetch(f"https://www.rtvslo.si/radio/spored/{name}/{day:%Y-%m-%d}")
            for clock, title in re.findall(r'schedule-toggler-title[^>]*aria-label="[^"]* ob (\d\d:\d\d) - ([^"]*) \([^()"]*\)"', page):
                title, _, topic = clean(title, 300).partition(": ")
                if title == "Ponovitev" and topic:
                    title, _, topic = topic.partition(": ")
                    topic = (topic + " (ponovitev)").strip()
                start = at("Europe/Ljubljana", day, clock)
                yield start, start + 600 if NEWS.match(title) else 0, title, topic
    return read


def tsf(days):
    page = fetch("https://www.tsfjazz.com/la-grille")
    panels = dict(re.findall(r'data-day-panel="(\w+)"(.*?)(?=data-day-panel=|</main>|$)', page, re.S))
    names = ["lundi", "mardi", "mercredi", "jeudi", "vendredi", "samedi", "dimanche"]
    for day in days:
        for block in re.findall(r"<article.*?</article>", panels[names[day.weekday()]], re.S):
            part = lambda tag, kind="": (re.search(rf"<{tag}{kind}>(.*?)</{tag}>", block, re.S) or ["", ""])[1]
            first, _, last = clean(part("p", ' class="horaires"')).partition("-")
            if not re.fullmatch(r"\d\d:\d\d", first):
                continue
            start = at("Europe/Paris", day, first)
            end = at("Europe/Paris", day, last) if last else 0
            yield start, end + 86400 if last and end <= start else end, part("h2"), part("p", ' class="subtitle"')


SOURCES = {
    "france-inter": radiofrance, "rai-radio-3": rai, "p4-stockholm": sverigesradio,
    "bbc-radio-3": bbc("bbc_radio_three"), "bbc-radio-london": bbc("bbc_london"),
    "radio-pula": hrt, "tsf-jazz": tsf, "val-202": rtvslo("val202"), "radio-prvi": rtvslo("prvi"),
}


def tidy(items, now: float) -> list[list]:
    """In order, without overlaps and repeats, only what is on now or comes soon."""
    out = []
    for start, end, title, topic in sorted({(s, e, clean(t, 70), clean(p)) for s, e, t, p in items if clean(t)}):
        topic = re.sub("^" + re.escape(title) + r"\s*[:–-]\s*", "", topic)
        if topic.lower().startswith(title.lower()):                     # says nothing new
            topic = ""
        if out and out[-1][0] == start:
            continue
        if out and out[-1][2] == title and (not out[-1][1] or start - out[-1][1] <= 60) and topic in ("", out[-1][3]):
            out[-1][1] = end                                            # one show in several pieces
            continue
        if out and out[-1][1] > start:
            out[-1][1] = start
        out.append([start, end, title, topic])
    return current(out, now)


def current(items: list, now: float) -> list:
    """From the show on air (the last one that has started) on."""
    started = [i for i, x in enumerate(items) if x[0] <= now]
    return [x for x in items[max(0, started[-1] - 1) if started else 0:] if x[0] < now + KEEP_S]


def collect(old: dict, now: float) -> tuple[dict, list[str]]:
    today = datetime.fromtimestamp(now, ZoneInfo("Europe/Paris")).replace(tzinfo=None)
    days = [today + timedelta(days=d) for d in (-1, 0, 1)]

    def one(name):
        try:
            items = tidy(list(SOURCES[name](days)), now)
            if any(x[0] > now for x in items):
                return name, items, ""
            return name, None, "ni prihodnjih oddaj"
        except Exception as e:                                          # noqa: BLE001 - one broken page must not stop the others
            return name, None, f"{type(e).__name__}: {e}"

    out, troubles = {}, []
    with ThreadPoolExecutor(len(SOURCES)) as pool:
        for name, items, why in pool.map(one, SOURCES):
            if items is None:
                troubles.append(f"{name}: {why}")
                items = current(old.get(name, []), now)                 # the previous copy is better than nothing
            out[name] = items
    return out, troubles


def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    target = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(__file__).parent / "splet" / "spored.json"
    old = json.loads(target.read_text(encoding="utf-8"))["postaje"] if target.exists() else {}
    stations, troubles = collect(old, time.time())
    lines = ",\n".join(f"{json.dumps(k)}: {json.dumps(v, ensure_ascii=False, separators=(',', ':'))}" for k, v in stations.items())
    target.write_text(f'{{"narejeno": {int(time.time())}, "postaje": {{\n{lines}\n}}}}\n', encoding="utf-8", newline="\n")
    for name, items in stations.items():
        print(f"{name}: {len(items)} oddaj")
    for t in troubles:
        print("NI USPELO", t)
    if len(troubles) == len(SOURCES):
        raise SystemExit("Noben spored ni dosegljiv.")


if __name__ == "__main__":
    main()
