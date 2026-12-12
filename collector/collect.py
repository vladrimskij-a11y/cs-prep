#!/usr/bin/env python3
"""
Сборщик данных для CS Prep (Telegram Mini App для комментатора).

Что делает за один запуск:
  1. Берёт ближайшие матчи CS2 тир-1 (S и A) и составы из PandaScore.
  2. Для матчей в ближайшие DETAIL_HOURS часов собирает из bo3.gg
     форму команд, личные встречи и статистику по картам (со счётом по раундам).
  3. Ищет новости про игроков и команды за NEWS_DAYS дней
     (Google News на русском и английском + RSS HLTV и Cybersport.ru),
     отсеивает лишнее по правилам и переводит заголовки на русский.
  4. Складывает всё в docs/data/*.json — их читает Mini App.

Работает только на стандартной библиотеке Python, ничего ставить не нужно.

Переменные окружения:
  PANDASCORE_TOKEN  — токен PandaScore (обязателен)
  TIERS             — уровни турниров, по умолчанию "s" (только тир-1)
  DAYS_AHEAD        — на сколько дней вперёд показывать матчи (7)
  DETAIL_HOURS      — для матчей в ближайшие N часов собирать подробности (72)
  NEWS_DAYS         — глубина новостей в днях (7)
"""

from __future__ import annotations

import email.utils
import gzip
import hashlib
import html as _html
import json
import collections
import math
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import vrs_model as VM  # noqa: E402  модель VRS Valve (полный пересчёт, как прогноз HLTV)

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "docs" / "data"
CACHE = ROOT / "cache"

PANDA = "https://api.pandascore.co"
BO3 = "https://api.bo3.gg/api/v1"
TOKEN = os.environ.get("PANDASCORE_TOKEN", "").strip()
TIERS = {t.strip().lower() for t in os.environ.get("TIERS", "s,a").split(",") if t.strip()}  # тир-1 (s) и тир-2 (a)
STATS = os.environ.get("STATS_ONLY") == "1"   # быстрый сбор статистики: без HLTV, Liquipedia и нейросети
DAYS_AHEAD = int(os.environ.get("DAYS_AHEAD", "21"))  # расписание: BLAST и др. публикуют заранее
DETAIL_HOURS = int(os.environ.get("DETAIL_HOURS", "72"))
NEWS_DAYS = int(os.environ.get("NEWS_DAYS", "7"))
NEWS_PER_TEAM = 60  # новостей на команду в подборке матча (за NEWS_DAYS дней)
MAPS_WINDOW_DAYS = 90  # статистика карт — за 3 месяца, как и остальная

# Ленты профильных сайтов. Любую можно убрать или добавить свою.
# Новостные Telegram-каналы про CS (лента на главном экране + новости в карточках матчей).
TG_NEWS_CHANNELS = ["cs3news", "retakenews", "raiznews", "newcsgo", "m0NESYGG"]
TG_PAGES = 20                # до ~400 постов на канал: листаем назад, пока не дойдём до постов старше NEWS_DAYS

RSS_FEEDS = [
    ("HLTV", "https://www.hltv.org/rss/news"),
    ("Cybersport.ru", "https://www.cybersport.ru/rss/materials"),
]

# Зарубежные новости (владелец 26.11: про Монголию, Китай, Южную и Северную Америку в наших каналах почти ничего):
# английский dust2.us (новости HLTV) и бразильский Dust2.com.br; в ленте RSS только 10 последних — копим в кэше за NEWS_DAYS.
# Заголовок переводится, статья пересказывается по-русски (article_info). HLTV напрямую не трогаем — это те же новости.
WEB_NEWS_FEEDS = [("dust2.us", "https://www.dust2.us/rss"), ("Dust2.com.br", "https://www.dust2.com.br/rss")]
UA = "Mozilla/5.0 (compatible; cs-prep-bot/1.0; +https://github.com)"
NOW = datetime.now(timezone.utc)

try:
    sys.stdout.reconfigure(line_buffering=True)  # строки в логе — сразу, с отметкой времени GitHub: видно, на что уходит время
except Exception:
    pass
_t0 = time.time()
_tsrc: dict = {}   # хост → секунды ожидания ответа (сводка «Время» в конце сбора)


def _urlopen(req, timeout=30, **kw):
    host = urllib.parse.urlsplit(req.full_url if hasattr(req, "full_url") else str(req)).hostname or "?"
    host = re.sub(r"^(www|api)\.", "", host)
    t = time.time()
    try:
        return urllib.request.urlopen(req, timeout=timeout, **kw)
    finally:
        _tsrc[host] = _tsrc.get(host, 0.0) + time.time() - t


def time_report() -> str:
    top = sorted(_tsrc.items(), key=lambda x: -x[1])[:8]
    return f"Время: всего {(time.time() - _t0) / 60:.1f} мин; ожидание ответов — " + ", ".join(f"{h} {v / 60:.1f} мин" for h, v in top)


stats = {"panda_requests": 0, "bo3_requests": 0, "liquipedia_requests": 0, "translations": 0, "warnings": []}


def warn(msg: str) -> None:
    print("WARN:", msg, file=sys.stderr)
    if len(stats["warnings"]) < 40:
        stats["warnings"].append(msg)


# ---------------------------------------------------------------- HTTP

def http_get(url: str, headers: dict | None = None, timeout: int = 30, retry429: bool = True) -> bytes:
    h = {"User-Agent": UA, "Accept": "*/*", "Accept-Encoding": "gzip"}
    h.update(headers or {})
    req = urllib.request.Request(url, headers=h)
    last: Exception | None = None
    for attempt in range(3):
        try:
            with _urlopen(req, timeout=timeout) as r:
                body = r.read()
                if r.headers.get("Content-Encoding") == "gzip":
                    body = gzip.decompress(body)
                return body
        except urllib.error.HTTPError as e:
            if e.code in ((429,) if retry429 else ()) + (500, 502, 503, 504) and attempt < 2:
                time.sleep(4 * (attempt + 1))
                last = e
                continue
            raise
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            last = e
            time.sleep(2 * (attempt + 1))
    raise last  # type: ignore[misc]


class PandaForbidden(Exception):
    """Эндпоинт недоступен на текущем тарифе."""


def panda(path: str, params: dict | None = None):
    q = urllib.parse.urlencode(params or {}, safe="[],:")
    url = f"{PANDA}{path}" + (f"?{q}" if q else "")
    stats["panda_requests"] += 1
    try:
        raw = http_get(url, {"Authorization": f"Bearer {TOKEN}", "Accept": "application/json"})
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            raise PandaForbidden(f"{e.code} {path}") from e
        raise
    return json.loads(raw)


def bo3(path: str, params: dict | None = None):
    q = urllib.parse.urlencode(params or {})
    url = f"{BO3}{path}" + (f"?{q}" if q else "")
    stats["bo3_requests"] += 1
    time.sleep(0.25)
    return json.loads(http_get(url, {"Accept": "application/json"}))


# ---------------------------------------------------------------- cache

def load_json(path: Path, default):
    try:
        return json.loads(path.read_text("utf-8"))
    except Exception:
        return default


NAME_RU = {  # русские имена, которые владелец поправил вручную (важнее нейросети): ник → «Имя Фамилия»
    "xantares": "Исмаилджан Дёрткардеш",
    "pr": "Олдрич Новый",
    "xertion": "Дориан Берман",
    "sycrone": "Деннис Нильсен",
    "xelex": "Адриан Винце",
    "saadzin": "Гильерме Пачеку",  # 26.11: нейросеть дала «Гиларме»
    "matheos": "Матео Пришлин",  # 27.11: хорват Mateo Prišlin, нейросеть дала «Матей»
    "horvy": "Жуан Орват",  # 27.11: бразилец João Horvath, владелец — как в оригинале (H не читается)
    # 27.11: перепроверка Gemini испортила — монгольские буквы ү/ө, лишние звуки; вернули как говорят в эфире
    "blitz": "Гаридмагнай Бямбасурэн",
    "fury5k": "Даваасурэн Ганбаатар",
    "sk0r": "Тэнгис Батжаргал",
    "coachi": "Элдер Саншу",
    "dev1ce": "Николай Ритс",  # владелец 27.11: как в оригинале (датское долгое «ee» ≈ «и»)
    "rain": "Ховар Нюгор",  # владелец 27.11: как в оригинале (норв. Håvard — «d» немое)
    # 27.11: разбор проверки «по звучанию» — промахи Gemini
    "demqq": "Сергий Демченко",  # как Kiy0o
    "headtr1ck": "Даниил Валитов",  # Gemini дал «Даныыл»
    "s1zzi": "Данило Винник",
    "yoki": "Данило Истомин",
    "dawy": "Давид Бибик",
    "nikitea": "Микита Чаховский",  # украинское -ський, не польское -ски
    "tauson": "Себастьян Линделёф",  # датское ø — «ё»
    "imd": "Адриан Пипер",  # немецкое ie — «и»
    "mopoz": "Алехандро Фернандес",  # Gemini добавил вторую фамилию
    "w0nderful": "Игорь Жданов",  # владелец 27.11: привычное в эфире
    "b1ad3": "Андрей Городенский",  # владелец 27.11: привычное в эфире
    "anlelele": "Антон Хюинь",  # 28.11: датчанин вьетнамского происхождения (Huỳnh)
    "emiliaqaq": "Тан Цзюньцзе",  # 29.11: в карточке матча имени не было (порядок имени у PandaScore другой)
    # 27.11: разбор повторной проверки Gemini — откаты и единый вид (как в оригинале, без монгольских ү/ө)
    "aquars": "Александр Ковалёв",
    "blitz": "Гаридмагнай Бямбасурэн",
    "nin9": "Есунтумур Гантулга",
    "fury5k": "Даваасурэн Ганбаатар",
    "sk0r": "Тэнгис Батжаргал",
    "splawik": "Лукаш Янс",
    "jambo": "Дмитро Семера",
    "dem0n": "Дмитро Мирошниченко",
    "monarrrh": "Дмитро Шах",
    "kiy0o": "Сергий Савицкий",
    "owner": "Михайло Лимар",
    "jackasmo": "Микита Скиба",
    "susp": "Тим Онгстрём",
    "adamb": "Адам Онгстрём",
    "lnz": "Линус Хольтенг",
    "insani": "Фелипе Южи",
    "lux": "Лукас Менегини",
    "gafolo": "Виктор Андради",
    "adr": "Алан Риверос",
    "ksloks": "Италу Мейнберг",
    "dumau": "Эдуарду Волкмер",
    "krazy": "Адониш Нобре",
    "coachi": "Элдер Саншу",
    "dev1ce": "Николай Ритс",  # владелец 27.11: как в оригинале (датское долгое «ee» ≈ «и»)
    "rain": "Ховар Нюгор",  # владелец 27.11: как в оригинале (норв. Håvard — «d» немое)
    # 27.11: разбор проверки «по звучанию» — промахи Gemini
    "demqq": "Сергий Демченко",  # как Kiy0o
    "headtr1ck": "Даниил Валитов",  # Gemini дал «Даныыл»
    "s1zzi": "Данило Винник",
    "yoki": "Данило Истомин",
    "dawy": "Давид Бибик",
    "nikitea": "Микита Чаховский",  # украинское -ський, не польское -ски
    "tauson": "Себастьян Линделёф",  # датское ø — «ё»
    "imd": "Адриан Пипер",  # немецкое ie — «и»
    "mopoz": "Алехандро Фернандес",  # Gemini добавил вторую фамилию
    "w0nderful": "Игорь Жданов",  # владелец 27.11: привычное в эфире
    "b1ad3": "Андрей Городенский",  # владелец 27.11: привычное в эфире
    "anlelele": "Антон Хюинь",  # 28.11: датчанин вьетнамского происхождения (Huỳnh)
    "emiliaqaq": "Тан Цзюньцзе",  # 29.11: в карточке матча имени не было (порядок имени у PandaScore другой)
}
ROLE_FIX = {  # ручные роли (важнее Liquipedia): ник → {"igl": True/False}; владелец 26.11: у Chinggis Warriors капитан fury5k (HLTV), не cool4st
    "cool4st": {"igl": False},
    "fury5k": {"igl": True},
}
FIRST_RU = {  # имена, которые нейросеть передаёт неверно: оригинал → как по-русски (владелец 26.11)
    "guilherme": "Гильерме",
}


def apply_name_ru(x) -> None:
    """Ручные русские имена — везде, где в данных встречается человек с ником (игроки, тренеры, статистика)."""
    if isinstance(x, dict):
        k = norm(x.get("nick")) if isinstance(x.get("nick"), str) else ""
        if k in NAME_RU and ("name_ru" in x or "first_name" in x or "name" in x or "role" in x):
            x["name_ru"] = NAME_RU[k]
        elif isinstance(x.get("name_ru"), str) and x["name_ru"]:
            fn = norm((x.get("first_name") or (x.get("name") or "").split(" ")[0] or ""))
            if fn in FIRST_RU and not x["name_ru"].startswith(FIRST_RU[fn]):
                x["name_ru"] = FIRST_RU[fn] + (" " + x["name_ru"].split(" ", 1)[1] if " " in x["name_ru"] else "")
        for v in x.values():
            if isinstance(v, (dict, list)):
                apply_name_ru(v)
    elif isinstance(x, list):
        for v in x:
            apply_name_ru(v)


def save_json(path: Path, data, pretty: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.parent.name in ("match", "team") or path.name == "matches.json":
        apply_name_ru(data)
    if pretty:
        txt = json.dumps(data, ensure_ascii=False, indent=1, default=str)
    else:
        txt = json.dumps(data, ensure_ascii=False, separators=(",", ":"), default=str)  # что-то непривычное — текстом, а не падение сбора
    path.write_text(txt, "utf-8")


GAMES_CACHE_F = CACHE / "bo3_games_v2.json"   # карты по завершённым матчам bo3, как отдаёт bo3 (не меняются)
DETAILS_CACHE_F = CACHE / "bo3_game_details_v2.json"  # раунды и статистика игроков по каждой карте
TEAMS_CACHE_F = CACHE / "bo3_teams.json"     # PandaScore id → bo3 id
TR_CACHE_F = CACHE / "translations.json"     # переводы заголовков
ROSTER_CACHE_F = CACHE / "liquipedia_rosters_v3.json"  # тренер, роли, даты рождения с Liquipedia
PRON_CACHE_F = CACHE / "pronunciation_v2.json"       # имена и ники по-русски с ударением
games_cache: dict = load_json(GAMES_CACHE_F, {})
details_cache: dict = load_json(DETAILS_CACHE_F, {})
DETAILS_NEW_LIMIT = int(os.environ.get("DETAILS_NEW_LIMIT", "1500" if os.environ.get("STATS_ONLY") == "1" else "3500"))  # bo3 — открытый API; 450 не хватало, мелкие команды оставались без статистики игроков  # новых карт с раундами за запуск
_details_new = [0]
teams_map: dict = load_json(TEAMS_CACHE_F, {})
_bo3_miss: dict = teams_map.setdefault("_miss", {})  # PandaScore id → когда bo3 не нашёл команду (сохраняется с teams_map)
tr_cache: dict = load_json(TR_CACHE_F, {})
roster_cache: dict = load_json(ROSTER_CACHE_F, {})


# ---------------------------------------------------------------- helpers

def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(s: str | None) -> datetime | None:
    if not s:
        return None
    try:
        d = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def norm(s: str | None) -> str:
    return re.sub(r"[^a-z0-9а-я]", "", (s or "").lower())


def team_brief(t: dict) -> dict:
    return {
        "id": t.get("id"),
        "name": t.get("name"),
        "acronym": t.get("acronym"),
        "slug": t.get("slug"),
        "image": t.get("image_url"),
        "location": t.get("location"),
    }


def tournament_label(m: dict) -> str:
    league = (m.get("league") or {}).get("name") or ""
    serie = (m.get("serie") or {}).get("full_name") or (m.get("serie") or {}).get("name") or ""
    return " ".join(p for p in (league, serie) if p).strip()


def stage_label(m: dict) -> str:
    name = m.get("name") or ""
    stage = name.split(":")[0].strip() if ":" in name else ""
    group = (m.get("tournament") or {}).get("name") or ""
    return " · ".join(p for p in (group, stage) if p)


def match_brief(m: dict) -> dict:
    opps = [team_brief(o["opponent"]) for o in m.get("opponents") or [] if o.get("opponent")]
    streams = m.get("streams_list") or []
    main = next((s for s in streams if s.get("main")), streams[0] if streams else None)
    ru = next((s for s in streams if (s.get("language") or "").lower() == "ru"), None)
    return {
        "id": m["id"],
        "begin_at": m.get("begin_at") or m.get("scheduled_at"),
        "status": m.get("status"),
        "bo": m.get("number_of_games"),
        "name": m.get("name"),
        "tournament": tournament_label(m),
        "stage": stage_label(m),
        "tier": ((m.get("tournament") or {}).get("tier") or "").lower(),
        "serie": {
            "id": (m.get("serie") or {}).get("id"),
            "begin": (m.get("serie") or {}).get("begin_at"),
            "end": (m.get("serie") or {}).get("end_at"),
            "image": (m.get("league") or {}).get("image_url"),
            "prize": (m.get("tournament") or {}).get("prizepool"),
        },
        "teams": opps,
        "stream": (ru or main or {}).get("raw_url"),
    }


# ---------------------------------------------------------------- тир-2: только турниры, где не меньше половины команд — уровня тир-1
TIER1_TOP = int(os.environ.get("TIER1_TOP", "25"))     # «уровень тир-1» = топ-25 рейтинга Valve
TIER2_SHARE = float(os.environ.get("TIER2_SHARE", "0.5"))
_top_teams: list = []


def top_teams() -> list[str]:
    if not _top_teams:
        rk = ((load_json(OUT / "ranking.json", {}) or {}).get("vrs") or {}).get("teams") or []
        _top_teams.extend(norm(t.get("name")) for t in rk if (t.get("rank") or 999) <= TIER1_TOP and t.get("name"))
    return _top_teams


def is_top(name: str | None) -> bool:
    n = norm(name)
    return bool(n) and any(n == k or (min(len(n), len(k)) >= 3 and (n in k or k in n)) for k in top_teams())


def tier2_ok(teams) -> bool:
    """Турнир тир-2 показываем, если хотя бы половина участников — из топ-25 рейтинга Valve."""
    names = {norm(t) for t in teams or [] if norm(t)}
    if not top_teams():
        return True   # рейтинга ещё нет — ничего не прячем
    if not names:
        return False  # участники неизвестны — подождём, пока объявят
    return sum(1 for n in names if is_top(n)) / len(names) >= TIER2_SHARE


# ---------------------------------------------------------------- PandaScore: матчи и составы

def fetch_upcoming() -> list[dict]:
    end = NOW + timedelta(days=DAYS_AHEAD)
    out: dict[int, dict] = {}
    for path in ("/csgo/matches/running", "/csgo/matches/upcoming"):
        for page in (1, 2, 3):
            params = {"sort": "begin_at", "per_page": 100, "page": page}
            if path.endswith("upcoming"):
                params["range[begin_at]"] = f"{iso(NOW - timedelta(hours=6))},{iso(end)}"
            try:
                batch = panda(path, params)
            except PandaForbidden as e:
                warn(f"Нет доступа к {path}: {e}")
                break
            for m in batch:
                tier = ((m.get("tournament") or {}).get("tier") or "").lower()
                if TIERS and tier not in TIERS:
                    continue
                out[m["id"]] = m
            if len(batch) < 100:
                break
    res = sorted(out.values(), key=lambda m: m.get("begin_at") or m.get("scheduled_at") or "")
    print(f"Матчей тир-{'/'.join(sorted(TIERS)).upper()}: {len(res)}")
    return res


TOURS_MONTHS_AHEAD = 3


_future_cache: list = []


def fetch_future_tournaments() -> list[dict]:
    """Идущие и будущие турниры тир-1 на TOURS_MONTHS_AHEAD месяцев вперёд, сгруппированные по серии (событию)."""
    if not _future_cache:
        _future_cache.append(_fetch_future_tournaments())
    return [dict(x) for x in _future_cache[0]]


def _fetch_future_tournaments() -> list[dict]:
    end = NOW + timedelta(days=31 * TOURS_MONTHS_AHEAD)
    stages: list[dict] = []
    for path in ("/csgo/tournaments/running", "/csgo/tournaments/upcoming"):
        for page in (1, 2, 3):
            params = {"per_page": 100, "page": page, "sort": "begin_at"}
            if path.endswith("upcoming"):
                params["range[begin_at]"] = f"{iso(NOW - timedelta(days=1))},{iso(end)}"
            try:
                batch = panda(path, params)
            except Exception as e:
                warn(f"Турниры {path}: {e!r}")
                break
            stages += [t for t in batch if (t.get("tier") or "").lower() in TIERS]
            if len(batch) < 100:
                break
    series: dict = {}
    for t in stages:
        se = t.get("serie") or {}
        lg = t.get("league") or {}
        sid = str(se.get("id") or t.get("serie_id") or t["id"])
        name = " ".join(x for x in (lg.get("name"), se.get("full_name") or se.get("name")) if x).strip()
        cur = series.setdefault(sid, {"id": sid, "name": name, "tier": (t.get("tier") or "").lower(), "image": lg.get("image_url"),
                                      "begin": se.get("begin_at") or t.get("begin_at"), "end": se.get("end_at") or t.get("end_at"),
                                      "prize": t.get("prizepool"), "matches": 0, "next": None, "live": 0, "teams": []})
        cur["teams"] += [x.get("name") for x in t.get("teams") or [] if x.get("name") and x.get("name") not in cur["teams"]]
        for k, f in (("begin", min), ("end", max)):
            vals = [x for x in (cur.get(k), t.get("begin_at" if k == "begin" else "end_at")) if x]
            cur[k] = f(vals) if vals else None
        if (t.get("tier") or "").lower() == "s":
            cur["tier"] = "s"
        cur["prize"] = cur.get("prize") or t.get("prizepool")
    return list(series.values())


def tour_norm(name: str) -> str:
    n = (name or "").lower().replace("intel extreme masters", "iem").replace("esl pro league", "epl")
    return " ".join(re.findall(r"[a-z0-9]+", n))


def tour_same(a: str, b_norm: str) -> bool:
    ta, tb = set(tour_norm(a).split()), set(b_norm.split())
    return bool(ta) and len(ta & tb) / len(ta | tb) >= 0.6


def bo3_tour_teams(t: dict) -> list[str]:
    """Участники турнира bo3.gg (из карточки турнира)."""
    try:
        d = bo3(f"/tournaments/{t['slug']}")
    except Exception as e:
        warn(f"bo3 участники {t.get('slug')}: {e!r}")
        return []
    out = []
    for x in d.get("teams") or []:
        x = x.get("team") if isinstance(x.get("team"), dict) else x
        if x.get("name"):
            out.append(x["name"])
    return out


def fetch_bo3_tournaments() -> list[dict]:
    """Ближайшие турниры тир-1 с bo3.gg — подстраховка, если PandaScore ещё не завёл турнир (например, мейджор)."""
    end = iso(NOW + timedelta(days=31 * TOURS_MONTHS_AHEAD))
    out = []
    try:
        j = bo3("/tournaments", {"page[limit]": 30, "sort": "start_date", "filter[tournaments.tier][in]": ",".join(sorted(TIERS)),
                                 "filter[tournaments.status][in]": "upcoming,current"})
    except Exception as e:
        warn(f"bo3 турниры: {e!r}")
        return out
    for t in j.get("results") or []:
        if (t.get("tier") or "").lower() not in TIERS or (t.get("start_date") or "") > end:
            continue
        if (t.get("tier") or "").lower() != "s" and not tier2_ok(bo3_tour_teams(t)):
            continue
        # bo3 заводит будущий турнир с датой «сейчас» (момент создания, с секундами) и без конца — 26.11 BLAST Open
        # Spring 2027 (на деле март 2027) «начинался 26 ноября». Такую дату не берём: турнир придёт с HLTV/PandaScore.
        sd = parse_iso(t.get("start_date"))
        if sd and not t.get("end_date") and (sd.second or sd.microsecond or sd.minute % 5):
            continue
        name = (t.get("name") or "").replace("Intel Extreme Masters", "IEM")
        out.append({"id": "bo3-" + str(t["id"]), "name": name, "tier": (t.get("tier") or "").lower(), "image": t.get("image_url"),
                    "begin": (parse_iso(t.get("start_date")) and iso(parse_iso(t["start_date"]))),
                    "end": (parse_iso(t.get("end_date")) and iso(parse_iso(t["end_date"]))),
                    "prize": None, "prize_usd": t.get("prize"), "matches": 0, "next": None, "live": 0})
    return out


_team_cache: dict[int, dict] = {}


def fetch_team(team_id: int) -> dict:
    if team_id not in _team_cache:
        try:
            _team_cache[team_id] = panda(f"/teams/{team_id}")
        except Exception as e:
            warn(f"Команда {team_id}: {e}")
            _team_cache[team_id] = {}
    return _team_cache[team_id]


def player_brief(p: dict) -> dict:
    age = p.get("age")
    if not age and p.get("birthday"):
        bd = parse_iso(p["birthday"][:10] + "T00:00:00Z")
        if bd:
            age = int((NOW - bd).days // 365.25)
    return {
        "id": p.get("id"),
        "nick": p.get("name"),
        "first_name": p.get("first_name"),
        "last_name": p.get("last_name"),
        "nationality": p.get("nationality"),
        "age": age,
        "role": p.get("role"),
        "image": p.get("image_url"),
    }



# ---------------------------------------------------------------- Liquipedia: тренер и роли

LP_API = "https://liquipedia.net/counterstrike/api.php"
LP_UA = "cs-prep/1.0 (https://github.com/vladrimskij-a11y/cs-prep; cs-prep-bot@users.noreply.github.com)"
ROSTER_TTL_DAYS = 3
_lp_last = [0.0]


_lp_blocked = [False]
# старые сохранённые составы — запасной вариант, если Liquipedia не отвечает
_roster_fallback: dict = {}
for _f in ("liquipedia_rosters_v2.json", "liquipedia_rosters.json"):
    for _k, _v in load_json(CACHE / _f, {}).items():
        if _v.get("data") and _k not in _roster_fallback:
            _roster_fallback[_k] = _v


_lp_mem: dict = {}      # название → вики-текст (за этот запуск)
_lp_none: set = set()   # названия, которых на Liquipedia нет


def lp_pages(titles: list[str]) -> dict[str, str]:
    """Вики-текст страниц Liquipedia: {запрошенное название: текст}. Уже запрошенное — из памяти;
    новое — пачками до 50 страниц одним запросом (API это позволяет), не чаще запроса в 4 с."""
    titles = [t for t in dict.fromkeys(titles) if t]
    need = [t for t in titles if t not in _lp_mem and t not in _lp_none]
    for i in range(0, len(need), 50):
        part = need[i:i + 50]
        got = _lp_pages_net(part)
        for t in part:
            if t in got:
                _lp_mem[t] = got[t]
            else:
                _lp_none.add(t)
    return {t: _lp_mem[t] for t in titles if t in _lp_mem}


def _lp_pages_net(titles: list[str]) -> dict[str, str]:
    if _lp_blocked[0]:
        raise RuntimeError("Liquipedia ограничила запросы в этом запуске")
    url = LP_API + "?" + urllib.parse.urlencode({
        "action": "query", "prop": "revisions", "rvprop": "content", "rvslots": "main",
        "titles": "|".join(titles), "redirects": 1, "format": "json"})
    for attempt in (0, 1):
        wait = 4.0 - (time.time() - _lp_last[0])  # бережнее правил Liquipedia (2 с) — составов за сбор стало больше
        if wait > 0:
            time.sleep(wait)
        _lp_last[0] = time.time()
        stats["liquipedia_requests"] += 1
        try:
            data = json.loads(http_get(url, {"User-Agent": LP_UA, "Accept": "application/json"}, retry429=False))
            break
        except urllib.error.HTTPError as e:
            if e.code == 429 and attempt == 0:
                warn("Liquipedia: «слишком часто» — жду 90 с и пробую ещё раз")
                time.sleep(90)
                continue
            if e.code == 429:
                _lp_blocked[0] = True  # повторно — больше не стучимся до следующего запуска
            raise
    q = data.get("query") or {}
    alias = {}
    for k in ("normalized", "redirects"):
        for r in q.get(k) or []:
            alias[r["from"]] = r["to"]
    by_title = {}
    for pg in (q.get("pages") or {}).values():
        try:
            by_title[pg["title"]] = pg["revisions"][0]["slots"]["main"]["*"]
        except (KeyError, IndexError):
            pass
    out = {}
    for t in titles:
        cur, seen = t, set()
        while cur in alias and cur not in seen:
            seen.add(cur)
            cur = alias[cur]
        if cur in by_title:
            out[t] = by_title[cur]
    return out


def lp_search(name: str) -> str | None:
    """Поиск страницы команды по названию (The Mongolz → The MongolZ, 9z → 9z Team)."""
    if _lp_blocked[0]:
        return None
    wait = 2.5 - (time.time() - _lp_last[0])
    if wait > 0:
        time.sleep(wait)
    _lp_last[0] = time.time()
    stats["liquipedia_requests"] += 1
    url = LP_API + "?" + urllib.parse.urlencode({"action": "opensearch", "search": name, "limit": 5, "format": "json"})
    try:
        res = json.loads(http_get(url, {"User-Agent": LP_UA, "Accept": "application/json"}))
    except Exception as e:
        warn(f"Liquipedia поиск {name}: {e!r}")
        return None
    for title in (res[1] if len(res) > 1 else []):
        if "/" not in title and "academy" not in title.lower():
            return title
    return None


LP_PRIZE_F = CACHE / "lp_prize.json"
lp_prize_cache: dict = load_json(LP_PRIZE_F, {})  # турнир (название bo3) → {"t", "title", "slots": [$ по местам]}
_lp_prize_new = [0]
LP_EVENT_NEW = int(os.environ.get("LP_EVENT_NEW", "20"))  # новых турниров с Liquipedia за полный сбор (≈2 запроса на турнир)


def lp_opensearch(q: str) -> list[str]:
    if _lp_blocked[0]:
        return []
    wait = 2.5 - (time.time() - _lp_last[0])
    if wait > 0:
        time.sleep(wait)
    _lp_last[0] = time.time()
    stats["liquipedia_requests"] += 1
    url = LP_API + "?" + urllib.parse.urlencode({"action": "opensearch", "search": q, "limit": 10, "format": "json"})
    try:
        res = json.loads(http_get(url, {"User-Agent": LP_UA, "Accept": "application/json"}))
        return res[1] if len(res) > 1 else []
    except Exception as e:
        warn(f"Liquipedia поиск {q}: {e!r}")
        return []


def lp_prize_slots(name: str) -> list[float]:
    """Призовые по местам с Liquipedia ({{PrizePool}} → {{Slot|usdprize=25,000|count=2}}): [$ за 1-е, 2-е, …].
    Команд в слотах нет (их подставляет сетка) — места берём из сетки bo3. Владелец 24.11: «призовые — с Liquipedia».
    Найденное хранится навсегда, не найденное — повтор через 3 дня; до 8 новых турниров за сбор."""
    c = lp_prize_cache.get(name)
    if c and "lan" in c and (c.get("slots") or (NOW - (parse_iso(c.get("t")) or NOW)) < timedelta(days=3)):
        return c.get("slots") or []
    if _lp_prize_new[0] >= LP_EVENT_NEW or _lp_blocked[0] or STATS or os.environ.get("NEWS_ONLY") == "1":
        return (c or {}).get("slots") or []  # Liquipedia — только в полном сборе
    _lp_prize_new[0] += 1
    words = re.findall(r"[A-Za-z0-9]+", name)
    nn = tour_norm(name)
    best = None
    nums = set(re.findall(r"\d+", name))  # номера должны совпасть: Episode 6 ≠ Episode 5, Series 13 ≠ Series 2
    yr = next((x for x in nums if len(x) == 4), "")
    for q in dict.fromkeys([" ".join(words[:2]), (words[0] + "/" + yr) if words and yr else "", words[0] if words else ""]):
        if not q:
            continue
        for t in lp_opensearch(q):
            if re.search(r"(?i)qualifier|/open|/closed", t) or set(re.findall(r"\d+", t)) != nums:
                continue
            tn = tour_norm(t.replace("/", " "))
            if tour_same(t.replace("/", " "), nn) or tour_same(name, tn) or len(nums) >= 1:
                best = t
                break
        if best:
            break
    slots: list[float] = []
    lan = None
    if best:
        pg = lp_pages([best]).get(best, "")
        ty = re.search(r"^\|\s*type\s*=\s*(\w+)", pg or "", re.M | re.I)  # Offline / Online — для «побед на LAN» VRS
        lan = (ty.group(1).lower() == "offline") if ty else None
        blk = pg[pg.find("PrizePool"):] if "PrizePool" in pg else ""
        blk = blk[:blk.find("==") if "==" in blk else len(blk)]
        for usd, cnt in re.findall(r"\{\{Slot\|usdprize=([\d,.]+)(?:\|count=(\d+))?", blk):
            slots += [float(usd.replace(",", ""))] * int(cnt or 1)
    lp_prize_cache[name] = {"t": iso(NOW), "title": best, "slots": slots, "lan": lan}
    return slots


def lp_date(line: str, key: str) -> str | None:
    """Дата из параметра шаблона Liquipedia, в т.ч. «joindate={{Abbr|2023-07-29|Was on trial…}}» (24.11: у MOUZ NXT так
    записаны Neityu и Nexius — lp_param видел только «{{Abbr», и в тиммейтах sirah их не было)."""
    m = re.search(r"\|\s*" + key + r"\s*=\s*(?:\{\{Abbr\|)?\s*(\d{4}-[0-9?]{2}-[0-9?]{2})", line)
    return m.group(1) if m else None


def lp_param(line: str, key: str) -> str | None:
    m = re.search(r"\|\s*" + key + r"\s*=\s*([^|}<\n]*)", line)
    return m.group(1).strip() if m and m.group(1).strip() else None


def infobox(wikitext: str) -> str:
    """Текст инфобокса игрока: от «{{Infobox player» до его закрывающих скобок (с учётом вложенных шаблонов)."""
    i = wikitext.find("{{Infobox")
    if i < 0:
        return wikitext[:6000]
    depth, j = 0, i
    while j < len(wikitext) - 1:
        two = wikitext[j:j + 2]
        if two == "{{":
            depth += 1
            j += 2
            continue
        if two == "}}":
            depth -= 1
            j += 2
            if depth == 0:
                return wikitext[i:j]
            continue
        j += 1
    return wikitext[i:i + 8000]


def loan_owner(wikitext: str, cur: set) -> str | None:
    """Клуб, из которого игрок в аренде: в истории команд — другая запись «по сей день» (обычно с пометкой Inactive)."""
    for start, team, note in re.findall(r"\{\{TH\|\s*([^|}]*?)\s*[—-]+\s*'*Present'*\s*\|\s*([^|}]+?)\s*(?:\|\s*([^|}]*))?\}\}", wikitext):
        k = norm(team)
        if (note or "").strip().lower() == "loan" or not k or k in cur or any(len(c) >= 3 and (c in k or k in c) for c in cur):
            continue
        return team.strip()
    return None


def infobox_team(wikitext: str) -> str | None:
    """Команда игрока по инфобоксу (|team=…) — для аренды это клуб, которому принадлежит контракт."""
    m = re.search(r"\|\s*team\s*=\s*([^\n|}]*)", infobox(wikitext))
    v = m.group(1).strip() if m else ""
    return v or None


def player_roles(wikitext: str) -> tuple[list[str], bool]:
    """Текущие роли из инфобокса игрока (roles=igl,entry / role=…). Возвращает (роли, igl)."""
    box = infobox(wikitext)
    raw: list[str] = []
    for m in re.finditer(r"\|\s*roles?\d?\s*=\s*([^\n|}]*)", box, re.IGNORECASE):
        raw += [x.strip().lower() for x in re.split(r"[,/;]", m.group(1)) if x.strip()]
    igl = any(re.search(r"\bigl\b|leader", r) for r in raw)
    awp = any(re.search(r"awp|sniper", r) for r in raw)
    rifle_kind = None
    for rx, ru in ((r"entry", "энтри"), (r"lurk", "люркер"), (r"support", "саппорт"), (r"anchor", "опорник")):
        if any(re.search(rx, r) for r in raw):
            rifle_kind = ru
            break
    rifle = rifle_kind is not None or any(re.search(r"rifl", r) for r in raw)
    res = []
    if awp and rifle:
        res.append("Рифл + AWPer")
    elif awp:
        res.append("AWP")
    elif rifle:
        res.append("Рифлер" + (f" · {rifle_kind}" if rifle_kind else ""))
    return res, igl


COUNTRY_CC = {
    "ukraine": "UA", "russia": "RU", "belarus": "BY", "kazakhstan": "KZ", "uzbekistan": "UZ", "kyrgyzstan": "KG", "latvia": "LV",
    "lithuania": "LT", "estonia": "EE", "poland": "PL", "czech republic": "CZ", "czechia": "CZ", "slovakia": "SK", "hungary": "HU",
    "romania": "RO", "bulgaria": "BG", "serbia": "RS", "croatia": "HR", "bosnia and herzegovina": "BA", "slovenia": "SI",
    "montenegro": "ME", "north macedonia": "MK", "macedonia": "MK", "albania": "AL", "kosovo": "XK", "greece": "GR", "turkey": "TR", "türkiye": "TR",
    "israel": "IL", "georgia": "GE", "armenia": "AM", "azerbaijan": "AZ", "moldova": "MD", "germany": "DE", "austria": "AT",
    "switzerland": "CH", "france": "FR", "belgium": "BE", "netherlands": "NL", "luxembourg": "LU", "united kingdom": "GB", "uk": "GB",
    "england": "GB", "scotland": "GB", "wales": "GB", "ireland": "IE", "denmark": "DK", "sweden": "SE", "norway": "NO", "finland": "FI",
    "iceland": "IS", "spain": "ES", "portugal": "PT", "italy": "IT", "malta": "MT", "cyprus": "CY", "united states": "US", "usa": "US",
    "canada": "CA", "mexico": "MX", "brazil": "BR", "argentina": "AR", "chile": "CL", "uruguay": "UY", "peru": "PE", "colombia": "CO",
    "venezuela": "VE", "ecuador": "EC", "paraguay": "PY", "bolivia": "BO", "guatemala": "GT", "china": "CN", "hong kong": "HK",
    "taiwan": "TW", "mongolia": "MN", "japan": "JP", "south korea": "KR", "korea": "KR", "india": "IN", "pakistan": "PK",
    "indonesia": "ID", "malaysia": "MY", "singapore": "SG", "thailand": "TH", "vietnam": "VN", "philippines": "PH",
    "australia": "AU", "new zealand": "NZ", "south africa": "ZA", "egypt": "EG", "morocco": "MA", "tunisia": "TN", "algeria": "DZ",
    "saudi arabia": "SA", "united arab emirates": "AE", "jordan": "JO", "lebanon": "LB", "iran": "IR", "iraq": "IQ", "syria": "SY",
}


def cc_of(v: str | None) -> str | None:
    """Флаг Liquipedia → код страны: «ua» → UA, «Ukraine» → UA (раньше брались первые две буквы: «ukraine» → UK → GB)."""
    v = re.sub(r"\s+", " ", (v or "").strip().lower())
    if not v or v in ("xx", "none", "unknown"):
        return None
    if v in COUNTRY_CC:
        return COUNTRY_CC[v]
    return v.upper() if re.fullmatch(r"[a-z]{2}", v) else None


def infobox_cc(wikitext: str) -> str | None:
    """Страна из инфобокса игрока Liquipedia (|country=Ukraine) — если в составе команды флаг не указан."""
    for k in ("country", "nationality", "flag"):
        m = re.search(r"^\|\s*" + k + r"\s*=\s*([^\n|}]+)", wikitext or "", re.M)
        c = cc_of(m.group(1)) if m else None
        if c:
            return c
    return None


def birth_date(wikitext: str) -> str | None:
    """Дата рождения из инфобокса: |birth_date={{Birth date and age|2005|5|1}} или |birth_date=2005-05-01."""
    m = re.search(r"\|\s*birth_date\s*=\s*([^\n]*)", infobox(wikitext))
    if not m:
        return None
    v = m.group(1)
    d = re.search(r"(\d{4})\s*[|-]\s*(\d{1,2})\s*[|-]\s*(\d{1,2})", v)
    if d:
        return f"{int(d.group(1)):04d}-{int(d.group(2)):02d}-{int(d.group(3)):02d}"
    y = re.search(r"(19|20)\d{2}", v)
    return y.group(0) if y else None


def age_from(birth: str | None) -> int | None:
    if not birth:
        return None
    try:
        if len(birth) == 4:
            return NOW.year - int(birth)
        b = datetime.fromisoformat(birth).replace(tzinfo=timezone.utc)
        return NOW.year - b.year - ((NOW.month, NOW.day) < (b.month, b.day))
    except Exception:
        return None


def lp_fresh(key: str) -> bool:
    """Состав в кэше ещё свежий: полный — ROSTER_TTL_DAYS; с заменой/арендой/просмотром или неполный (нет ролей
    или тренера — у многих команд их на Liquipedia просто нет) — сутки. Раньше неполные перепроверялись каждые 3 ч,
    и десятки таких команд в каждом сборе упирались в лимит Liquipedia."""
    cached = roster_cache.get(key)
    if not cached:
        return False
    age = NOW - (parse_iso(cached.get("t")) or NOW)
    d = cached.get("data") or {}
    if (d.get("players") or []) and ("hist" not in d["players"][0] or "img" not in d["players"][0] or "moves" not in d or any("page" not in m for m in d["moves"][:1]) or (d.get("v") or 0) < LP_VER
                                     or any((p.get("flag") or "") in ("XX", "UK") for p in (d.get("players") or []) + (d.get("coach") or []))):
        return False  # записано до 11.11 — без истории команд и прежних ников: перечитать (пачкой в lp_prefetch)
    shaky = not d or any(not p.get("roles") for p in d.get("players") or []) or not d.get("coach") \
        or any(p.get("note") for p in d.get("players") or [])
    return age < (timedelta(days=1) if shaky else timedelta(days=ROSTER_TTL_DAYS))


def lp_names(t: dict) -> list[str]:
    names = []
    base = re.sub(r"\s+(esports|e-sports|gaming|team|clan|club|cs2?|counter-strike)$", "", t.get("name") or "", flags=re.IGNORECASE).strip()
    for nm in (t.get("name"), re.sub(r"(?<=[a-z])(?=[A-Z])", " ", t.get("name") or ""), t.get("acronym"), base or None,  # «DENDELE CS» → DENDELE
               "Team " + base if base else None, base + " Esports" if base else None,  # на Liquipedia: «Team Spirit», «FUT Esports»
               base + " Gaming" if base else None):  # 24.11: «Aurora Gaming», «paiN Gaming», «Nexus Gaming» — у них не было тренера
        if nm and nm not in names:
            names.append(nm)
    return names


def lp_prefetch(teams: list[dict]) -> None:
    """Страницы команд, которым нужен свежий состав, и страницы их игроков — пачками по 50 за запрос
    (вместо двух запросов на каждую команду). Потом lp_roster берёт всё из памяти."""
    need = [t for t in teams if t.get("name") and not lp_fresh(str(t["id"]))]
    if not need or _lp_blocked[0]:
        return
    try:
        pages = lp_pages([n for t in need for n in lp_names(t)])
        people = []
        for t in need:
            text = next((pages[n] for n in lp_names(t) if n in pages and "Squad|status=active" in pages[n]), None)
            i = text.find("Squad|status=active") if text else -1
            while i >= 0:
                for line in text[i: text.find("\n}}", i)].split("\n"):
                    if "{{Person" in line and lp_param(line, "id"):
                        people.append(lp_param(line, "link") or lp_param(line, "id"))
                i = text.find("Squad|status=active", i + 10)
        lp_pages(people)
        print(f"Liquipedia: предзагрузка {len(need)} команд, {len(people)} игроков")
    except Exception as e:
        warn(f"Liquipedia предзагрузка: {e!r}")


LP_VER = 4  # 24.11: родня со страниц игроков (`rel`); версия разбора составов Liquipedia: выросла — все составы перечитываются пачкой (18.11: имена и флаги из инфобокса)
NICK_AKA: dict = {}  # norm(ник) → {прежние/другие ники} (Liquipedia |ids=): Techno4K ↔ Techno на HLTV и dust2


def lp_aka(text: str) -> list[str]:
    """Другие ники игрока из инфобокса Liquipedia (|ids=Techno)."""
    m = re.search(r"^\|\s*ids\s*=([^\n]*)", text or "", re.M)
    return [x.strip() for x in re.split(r"[,;/]", m.group(1)) if x.strip()] if m else []


REL_EN = [(r"twin brother", "брат-близнец"), (r"twin sister", "сестра-близнец"), (r"twin", "близнец"), (r"(?:older|younger|little|big)?\s*brother", "брат"),
          (r"(?:older|younger|little|big)?\s*sister", "сестра"), (r"cousin", "двоюродный брат"), (r"father", "отец"), (r"\bson\b", "сын"),
          (r"uncle", "дядя"), (r"nephew", "племянник"), (r"(?:wife|husband|girlfriend|boyfriend|partner)", "пара")]


def lp_rel(text: str) -> list[dict]:
    """Родня со страницы игрока Liquipedia: «He is the twin brother of [[Xyz]]» → [{k: брат-близнец, nick: Xyz}]."""
    out = []
    for sent in re.split(r"(?<=[.!?])\s+|\n", text or ""):
        if not re.search(r"\b(twin|brother|sister|cousin|father|son|uncle|nephew|wife|husband|girlfriend|boyfriend)\b", sent, re.I):
            continue
        for rx, ru in REL_EN:
            m = re.search(r"\b" + rx + r"\b[^.\[\]]{0,25}?\[\[([^\]|#]+)(?:\|([^\]]+))?\]\]", sent, re.I)
            if m:
                nick = (m.group(2) or m.group(1)).strip()
                if nick and not any(o["nick"].lower() == nick.lower() for o in out):
                    out.append({"k": ru, "nick": nick})
                break
    return out[:4]


def lp_history(text: str) -> list[dict]:
    """История команд игрока из инфобокса Liquipedia: {{TH|2020-09-12 — 2022-03-06|Команда|Loan}} → [{team, from, to, note}]."""
    out = []
    for a, b, team, note in re.findall(r"\{\{TH\|\s*([0-9?]{4}-[0-9?]{2}-[0-9?]{2})\s*[—–-]+\s*([^|]*?)\s*\|\s*([^|}]+?)\s*(?:\|\s*([^|}]*?)\s*)?\}\}", text or ""):
        b = re.sub(r"'+", "", b).strip()
        team = re.sub(r"\s*\((?:[^)]*\b(?:team|esports|gaming|squad|club)\b[^)]*)\)\s*$", "", team.strip(), flags=re.I)  # «Checkmate (Mongolian team)» → Checkmate
        def fixd(x):  # «2015-0?-01», «200?-01-01», «2013-??-??» → допустимая дата или None
            if not re.match(r"\d{4}-", x or ""):
                return None
            y, mo, dd = (x.split("-") + ["01", "01"])[:3]
            mo = "01" if "?" in mo or mo in ("", "00") else mo
            dd = "01" if "?" in dd or dd in ("", "00") else dd[:2]
            return f"{y}-{mo}-{dd}" if "?" not in y else None
        fa, tb = fixd(a), (None if re.match(r"(?i)present", b) else fixd(b))
        if fa and tb and tb < fa:  # на Liquipedia бывает перепутан порядок
            fa, tb = tb, fa
        if not team or team.lower() in ("undefined", "none", "null", "?", "unknown", "tbd", "-"):
            continue  # 26.11: у gla1ve в истории была команда «undefined» (так записано на Liquipedia)
        out.append({"team": team, "from": fa, "to": tb, "note": (note or "").strip().lower() or None})
    return [x for x in out if x["from"]]


def remember_aka(nick: str, aka: list | None) -> None:
    k = norm(nick)
    for a in aka or []:
        if norm(a) and norm(a) != k:
            NICK_AKA.setdefault(k, set()).add(norm(a))
            NICK_AKA.setdefault(norm(a), set()).add(k)


def nick_keys(nick: str) -> list[str]:
    """Ключи для поиска игрока: сам ник, «без цифр» (dev1ce → device) и прежние ники с Liquipedia."""
    k = norm(nick)
    keys = [k, leet(k)] + sorted(NICK_AKA.get(k) or [])
    return [x for x in dict.fromkeys(keys) if x]


def nick_find(nick: str, pool) -> str | None:
    """Ключ из pool для ника: точно, «без цифр», прежний ник, иначе единственный вариант с отличием только в хвосте
    (Techno ↔ Techno4K: короткий ≥4 букв, хвост ≤3 знаков)."""
    if not nick:
        return None
    for k in nick_keys(nick):
        if k in pool:
            return k
    k = norm(nick)
    lk = {leet(x): x for x in pool}
    if leet(k) in lk:
        return lk[leet(k)]
    c = [x for x in pool if x and min(len(x), len(k)) >= 4 and abs(len(x) - len(k)) <= 3 and (x.startswith(k) or k.startswith(x))]
    return c[0] if len(c) == 1 else None


def lp_moves(text: str) -> list[dict]:
    """Изменения состава за всё время со страницы команды Liquipedia (все блоки {{Squad|status=…}}: действующие, неактивные,
    бывшие): пришёл (joindate), ушёл (leavedate → newteam), стал неактивным (inactivedate). Роль: игрок / тренер / аналитик…"""
    out, seen = [], set()
    for m in re.finditer(r"\{\{Squad\|status=(\w+)", text or ""):
        st = m.group(1).lower()
        blk = text[m.start(): text.find("\n}}", m.start())]
        for ln in blk.split("\n"):
            if "{{Person" not in ln:
                continue
            pid = lp_param(ln, "id")
            if not pid:
                continue
            role = (lp_param(ln, "role") or "").strip().lower() or None
            def d(k):
                v = lp_date(ln, k) or ""
                return v.replace("??", "01") if re.match(r"\d{4}-", v) else None
            jd, ld, idt = d("joindate"), d("leavedate"), d("inactivedate")
            nt = re.sub(r"\[\[|\]\]", "", lp_param(ln, "newteam") or "").split("|")[-1].strip() or None
            for kind, dt, extra in (("in", jd, None), ("out", ld, nt), ("inactive", idt if st != "former" or not ld else None, None)):
                if dt and (kind, pid, dt) not in seen:
                    seen.add((kind, pid, dt))
                    out.append({"d": dt, "k": kind, "nick": pid, "page": lp_param(ln, "link") or pid, "role": role, **({"to": extra} if extra else {})})
    out.sort(key=lambda x: (x["d"], {"out": 0, "inactive": 1, "in": 2}[x["k"]]), reverse=True)
    return out[:300]


PHIST_F = CACHE / "lp_player_hist.json"  # история команд игроков из изменений состава: страница → TH-список (обновляем раз в 60 дн.)
phist_cache: dict = load_json(PHIST_F, {})
_phist_budget = [int(os.environ.get("PHIST_NEW", "250"))]  # новых страниц игроков за сбор (50 за запрос Liquipedia)


def moves_teams(moves: list, t: dict, title: str | None) -> None:
    """Откуда пришёл и куда ушёл (если в составе Liquipedia newteam пусто) — по истории команд самого игрока.
    Владелец 18.11: в списке трансферов писать, откуда пришёл и куда ушёл."""
    pages = [m.get("page") or m["nick"] for m in moves if m["k"] in ("in", "out")]
    stale = lambda pg: not phist_cache.get(pg) or (parse_iso(phist_cache[pg].get("t")) or NOW) < NOW - timedelta(days=60)
    need = [pg for pg in dict.fromkeys(pages) if stale(pg)][: max(0, _phist_budget[0])]
    if need:
        try:
            got = lp_pages(need)
        except Exception as e:
            warn(f"Liquipedia история игроков: {e!r}")
            _phist_budget[0] = 0
            got = None
        if got is not None:
            _phist_budget[0] -= len(need)
            for pg in need:  # страницы нет — помним пустую историю (не спрашиваем каждый сбор)
                phist_cache[pg] = {"t": iso(NOW), "h": lp_history(got.get(pg, ""))}
    me = {norm(x) for x in (t.get("name"), t.get("acronym"), title) if x} - {""}
    def mine(team):
        n = norm(team)
        return n in me or any(len(c) >= 4 and (c in n or n in c) for c in me)
    def day(x):
        try:
            return datetime.fromisoformat(str(x)[:10].replace("-00", "-01")).replace(tzinfo=timezone.utc)
        except Exception:
            return None
    for m in moves:
        h = (phist_cache.get(m.get("page") or m["nick"]) or {}).get("h") or []
        d0 = day(m["d"])
        if not h or not d0:
            continue
        if m["k"] == "in" and not m.get("from"):
            best = None
            for e in h:
                end = day(e.get("to")) if e.get("to") else None
                if mine(e["team"]) or not end or "inactive" in (e.get("note") or ""):
                    continue
                gap = (d0 - end).days
                if -10 <= gap <= 120 and (best is None or abs(gap) < best[0]):
                    best = (abs(gap), e["team"])
            if best:
                m["from"] = best[1]
            elif not any(day(e.get("from")) and day(e.get("from")) < d0 - timedelta(days=10) for e in h):
                m["from"] = "—"  # до этого команд не было: дебют
        elif m["k"] == "out" and not m.get("to"):
            best = None
            for e in h:
                st = day(e.get("from"))
                if mine(e["team"]) or not st:
                    continue
                gap = (st - d0).days
                if -10 <= gap <= 120 and (best is None or abs(gap) < best[0]):
                    best = (abs(gap), e["team"] + (" (тренер)" if "coach" in (e.get("note") or "") else ""))
            if best:
                m["to"] = best[1]


SQUAD_F = CACHE / "lp_team_squads.json"  # составы команд за всё время (Liquipedia): страница → [{n, j, l, r}] — для тиммейтов
squad_cache: dict = load_json(SQUAD_F, {})
SQUAD_NEW = int(os.environ.get("SQUAD_NEW", "500"))  # новых страниц команд за полный сбор (по 50 за запрос)


def lp_squad_people(text: str) -> list[dict]:
    """Все люди из блоков {{Squad|status=…}} страницы команды: ник, пришёл, ушёл (или стал неактивным), роль."""
    out, seen = [], set()
    def d(v):
        v = re.sub(r"[^0-9?-]", "", (v or "")[:10])
        if not re.match(r"\d{4}-", v):
            return None
        y, mo, dd = (v.split("-") + ["01", "01"])[:3]
        mo = "01" if "?" in mo or not mo.strip("0") else mo
        dd = "01" if "?" in dd or not dd.strip("0") else dd[:2]
        return None if "?" in y else f"{y}-{mo}-{dd}"
    for m in re.finditer(r"\{\{Squad\|status=(\w+)", text or ""):
        st = m.group(1).lower()
        blk = text[m.start(): text.find("\n}}", m.start())]
        for ln in blk.split("\n"):
            if "{{Person" not in ln:
                continue
            pid = lp_param(ln, "id")
            j = d(lp_date(ln, "joindate"))
            if not pid or not j:
                continue
            l = d(lp_date(ln, "leavedate")) or (d(lp_date(ln, "inactivedate")) if st != "active" else None)
            if st == "former" and not l:
                continue  # бывший без даты ухода — не знаем, когда ушёл
            r = (lp_param(ln, "role") or "").strip().lower() or None
            k = (norm(pid), j)
            if k not in seen:
                seen.add(k)
                out.append({"n": pid, "j": j, "l": l, "r": r})
    return out


def squads_enrich(files: list) -> None:
    """Тиммейты (владелец 24.11): у каждой записи истории команд игрока (`hist`) — кто был в той же команде одновременно
    с ним (`mates`: [ник, «2016–2017», роль]). Составы — со страниц команд Liquipedia (кэш; новые — только в полном сборе)."""
    docs, need = [], {}
    for f in files:
        d = load_json(f, None)
        if not d:
            continue
        people = []
        for t in ([d] if "roster" in d else []) + (d.get("teams") or []):
            people += (t.get("roster") or []) + (t.get("players") or []) + (t.get("coach") or [])
        hs = [(p, h) for p in people if isinstance(p, dict) for h in p.get("hist") or [] if h.get("team")]
        if not hs:
            continue
        docs.append((f, d, hs))
        for _, h in hs:
            c = squad_cache.get(h["team"])
            ttl = 7 if not h.get("to") else 90
            if not c or c.get("v") != 2 or (parse_iso(c.get("t")) or NOW) < NOW - timedelta(days=ttl):  # v2: даты в {{Abbr}}
                need[h["team"]] = need.get(h["team"], 0) + 1
    if need and not STATS and not _lp_blocked[0]:
        ask = sorted(need, key=lambda k: (k in squad_cache, (squad_cache.get(k) or {}).get("v") == 2, -need[k]))[:SQUAD_NEW]
        try:
            got = lp_pages(ask)
            for k in ask:
                squad_cache[k] = {"t": iso(NOW), "v": 2, "sq": lp_squad_people(got.get(k, ""))}
        except Exception as e:
            warn(f"Liquipedia составы для тиммейтов: {e!r}")
    def day(x):
        return str(x)[:10] if x else iso(NOW)[:10]
    n_doc = 0
    for f, d, hs in docs:
        ch = False
        for p, h in hs:
            sq = (squad_cache.get(h["team"]) or {}).get("sq")
            if sq is None:
                continue
            me = set(nick_keys(p.get("nick") or "")) | {norm(a) for a in p.get("aka") or []}
            a0, b0 = day(h.get("from")), day(h.get("to"))
            mates = []
            for x in sq:
                if norm(x["n"]) in me:
                    continue
                a, b = max(a0, x["j"]), min(b0, day(x["l"]))
                if a > b or (datetime.fromisoformat(b) - datetime.fromisoformat(a)).days < 14:
                    continue
                ya, yb = a[:4], (b[:4] if x["l"] or h.get("to") else "н.в.")
                mates.append([x["n"], ya if ya == yb else f"{ya}–{yb}", x["r"], a])
            mates.sort(key=lambda m: (bool(m[2]), m[3]))
            mates = [m[:3] if m[2] else m[:2] for m in mates][:30]
            if h.get("mates") != mates:
                h["mates"] = mates
                ch = True
        if ch:
            save_json(f, d)
            n_doc += 1
    print(f"Тиммейты: обновлено файлов {n_doc}, страниц команд в кэше {len(squad_cache)}, не хватает {len([k for k in need if k not in squad_cache])}")


def moves_now(files: list) -> None:
    """Изменения состава: где игрок сейчас (`now`) — по нынешним составам наших страниц команд, иначе по истории
    Liquipedia (кэш). На сайте ник ведёт на страницу этой команды (владелец 24.11)."""
    idx = {}
    for f in files:
        d = load_json(f, None) or {}
        for p in (d.get("roster") or []) + (d.get("coach") or []):
            if isinstance(p, dict) and p.get("nick") and d.get("name"):
                for k in nick_keys(p["nick"]):
                    idx.setdefault(k, d["name"])
    n = 0
    for f in files:
        d = load_json(f, None) or {}
        mv = d.get("moves") or []
        if not mv:
            continue
        ch = False
        for m in mv:
            now = next((idx[k] for k in nick_keys(m.get("nick") or "") if k in idx), None)
            if not now:
                h = [e for e in (phist_cache.get(m.get("page") or m.get("nick")) or {}).get("h") or []
                     if not e.get("to") and "inactive" not in (e.get("note") or "")]
                now = max(h, key=lambda e: e.get("from") or "")["team"] if h else None
            if now and norm(now) == norm(d.get("name")):
                now = None  # сейчас в этой же команде — ссылка не нужна
            if m.get("now") != now:
                if now:
                    m["now"] = now
                else:
                    m.pop("now", None)
                ch = True
        if ch:
            save_json(f, d)
            n += 1
    print(f"Изменения состава: где игроки сейчас — обновлено страниц {n}")


def lp_roster(t: dict) -> dict | None:
    """Активный состав с Liquipedia: тренер, капитан, роли. Кэш (см. lp_fresh)."""
    key = str(t["id"])
    cached = roster_cache.get(key)
    cd = (cached or {}).get("data") or {}
    if cached and lp_fresh(key):
        for p in (cd.get("players") or []) + (cd.get("coach") or []):
            remember_aka(p.get("nick"), p.get("aka"))
        mv = cd.get("moves") or []
        if _phist_budget[0] > 0 and any((m["k"] == "in" and not m.get("from")) or (m["k"] == "out" and not m.get("to")) for m in mv):
            try:
                moves_teams(mv, t, None)  # дописываем откуда/куда по мере того, как подгружаются страницы игроков
            except Exception as e:
                warn(f"Откуда/куда в изменениях состава {t.get('name')}: {e!r}")
        return cached.get("data")
    names = lp_names(t)
    data = None
    try:
        pages = lp_pages(names)
        text = next((pages[n] for n in names if n in pages and "Squad|status=active" in pages[n]), None)
        if text is None:  # страница игрока/разводящая: «{{for|the Serbian organization|Aurora Gaming}}», «* [[Nexus Gaming]], a … organization»
            alt = []
            for v in pages.values():
                alt += re.findall(r"\{\{for\|[^|}]*organi[sz]ation[^|}]*\|([^|}]+)\}\}", v or "", re.I)
                alt += re.findall(r"\*\s*\[\[([^\]|]+)\]\][^\n]*(?:Counter-Strike 2|CS2)[^\n]*organi[sz]ation", v or "", re.I)
            alt = [a.strip() for a in dict.fromkeys(alt) if a.strip() not in pages][:3]
            if alt:
                more = lp_pages(alt)
                text = next((more[n] for n in alt if n in more and "Squad|status=active" in more[n]), None)
        if text is None:
            found = lp_search(re.sub(r"(?<=[a-z])(?=[A-Z])", " ", t.get("name") or ""))
            if found:
                text = lp_pages([found]).get(found)
                if text and "Squad|status=active" not in text:
                    text = None
        if text is None:
            warn(f"Liquipedia: нет страницы команды {t.get('name')}")
        else:
            # активный состав бывает несколькими блоками: игроки и отдельно штаб (type=staff — тренеры); запасные (inactive) не берём
            blocks, i = [], text.find("Squad|status=active")
            while i >= 0:
                blocks.append(text[i: text.find("\n}}", i)])
                i = text.find("Squad|status=active", i + 10)
            block = "\n".join(blocks)
            people = []
            for line in block.split("\n"):
                if "{{Person" not in line:
                    continue
                pid = lp_param(line, "id")
                if not pid:
                    continue
                role = (lp_param(line, "role") or "").lower()
                people.append({
                    "nick": pid,
                    "page": lp_param(line, "link") or pid,
                    "name": lp_param(line, "name"),
                    "flag": cc_of(lp_param(line, "flag")),
                    "igl": lp_param(line, "igl") == "y",
                    "coach": "coach" in role,
                    "note": None if "coach" in role or not role else role,
                    "loan_from": lp_param(line, "team"),
                })
            players = [p for p in people if not p["coach"]]
            # замена: кого заменяет — шаблон {{Stand-in|id=…|for=…}}, иначе неактивный, выбывший в день прихода замены,
            # иначе единственный неактивный игрок
            inactive = []
            j = text.find("Squad|status=inactive")
            if j >= 0:
                for line in text[j: text.find("\n}}", j)].split("\n"):
                    if "{{Person" in line and lp_param(line, "id") and "coach" not in (lp_param(line, "role") or "").lower():
                        inactive.append({"nick": lp_param(line, "id"), "date": (lp_param(line, "inactivedate") or "")[:10]})
            for p in players:
                if not (p.get("note") or "").startswith("stand-in"):
                    continue
                f = next((lp_param(x, "for") for x in re.findall(r"\{\{Stand-in\|[^\n]*", text)
                          if norm(lp_param(x, "id")) == norm(p["nick"]) and lp_param(x, "for")), None)
                if not f:
                    jd = next((lp_param(ln, "joindate") or "" for ln in block.split("\n") if "{{Person" in ln and norm(lp_param(ln, "id")) == norm(p["nick"])), "")[:10]
                    f = next((x["nick"] for x in inactive if jd and x["date"] == jd), None) or (inactive[0]["nick"] if len(inactive) == 1 else None)
                p["stand_for"] = f
            moves = lp_moves(text)
            try:
                title = next((n for n in names if pages.get(n) is text), None)
                moves_teams(moves, t, title)
            except Exception as e:
                warn(f"Откуда/куда в изменениях состава {t.get('name')}: {e!r}")
            ppages = lp_pages([p["page"] for p in people]) if people else {}
            for p in people:
                p["birth"] = birth_date(ppages.get(p["page"], ""))
                if p.get("note") and "loan" in p["note"]:
                    owner = p.get("loan_from") or infobox_team(ppages.get(p["page"], ""))
                    cur = {norm(t.get("name")), norm(t.get("acronym"))} - {""}
                    if not owner or norm(owner) in cur or any(len(c) >= 3 and c in norm(owner) for c in cur):
                        owner = loan_owner(ppages.get(p["page"], ""), cur) or owner
                    if owner and norm(owner) not in (norm(t.get("name")), norm(t.get("acronym"))):
                        p["loan_from"] = owner
                    else:
                        p["loan_from"] = None
            for p in people:
                pg = ppages.get(p["page"], "")
                p["flag"] = p["flag"] or infobox_cc(pg)  # 13.11: у тренера B8 Maddened флага в составе не было
                if not p.get("name"):  # 18.11: у команд без игроков PandaScore (Pure, Acend…) не было имён — берём из инфобокса
                    mm = re.search(r"^\|\s*(?:romanized_name|name)\s*=\s*([^\n|}]+)", pg or "", re.M)
                    p["name"] = mm.group(1).strip() if mm else None
                p["aka"] = lp_aka(pg)
                p["hist"] = lp_history(pg)
                p["rel"] = lp_rel(pg) or None
                ib_ = infobox(pg) if pg else ""
                p["img"] = (lp_param(ib_, "image") or "").strip() or None  # фото игрока (окно «📷» во вкладке «Игроки», владелец 26.11)
                remember_aka(p["nick"], p["aka"])
            any_igl = any(p["igl"] for p in players)
            for p in players:
                roles, igl = player_roles(ppages.get(p["page"], ""))
                p["roles"] = roles
                if not any_igl and igl:
                    p["igl"] = True  # в составе капитан не отмечен — берём со страницы игрока
            data = {
                "coach": [{"nick": p["nick"], "name": p["name"], "flag": p["flag"], "birth": p["birth"], "aka": p["aka"], "hist": p["hist"], "rel": p.get("rel"), "img": p.get("img")} for p in people if p["coach"]],
                "players": [{k: p.get(k) for k in ("nick", "name", "flag", "igl", "roles", "note", "birth", "loan_from", "stand_for", "aka", "hist", "rel", "img")} for p in players],
                "moves": moves, "v": LP_VER,
            }
    except Exception as e:
        warn(f"Liquipedia {t.get('name')}: {e!r}")
        if cached:
            return cached.get("data")
        fb = _roster_fallback.get(key)
        return fb.get("data") if fb else None
    roster_cache[key] = {"t": iso(NOW), "data": data}
    return data


NAME_FIX = {"im": ("Mihai", "Ivan", "Михай Иван")}   # порядок имени и фамилии, где источники путают


def fix_names(people: list[dict]) -> None:
    for p in people:
        f = NAME_FIX.get(norm(p.get("nick")))
        if f:
            p["first_name"], p["last_name"], p["name_ru"] = f[0], f[1], f[2]
            p.pop("_pk", None)


def merge_roster(panda_players: list[dict], lp: dict | None) -> tuple[list[dict], list[dict]]:
    """Состав: берём активный состав Liquipedia (он точнее), дополняем данными PandaScore."""
    if not lp or not lp.get("players"):
        return panda_players, []
    by_nick = {norm(p.get("nick")): p for p in panda_players}
    res = []
    for lp_p in lp["players"]:
        pp = by_nick.get(nick_find(lp_p["nick"], by_nick) or norm(lp_p["nick"]), {})
        rf = ROLE_FIX.get(norm(lp_p.get("nick"))) or {}
        igl = rf["igl"] if "igl" in rf else lp_p.get("igl")
        tags = list(dict.fromkeys((["Капитан"] if igl else []) + list(lp_p.get("roles") or [])))
        if lp_p.get("note") and lp_p["note"] not in ("player",):
            note = lp_p["note"]
            if "loan" in note:
                tags.append("В аренде из " + lp_p["loan_from"] if lp_p.get("loan_from") else "В аренде")
            else:
                tag = {"stand-in": "Замена", "inactive": "Неактивен"}.get(note, note)
                if note == "stand-in" and lp_p.get("stand_for"):
                    tag = "Замена вместо " + lp_p["stand_for"]
                tags.append(tag)
        first, last = pp.get("first_name"), pp.get("last_name")
        if not (first or last) and lp_p.get("name"):
            first, last = lp_p["name"], None
        res.append({
            "id": pp.get("id"),
            "nick": lp_p["nick"],
            "first_name": first,
            "last_name": last,
            "nationality": pp.get("nationality") or lp_p.get("flag"),
            "age": age_from(lp_p.get("birth")) or pp.get("age"),
            "birth": lp_p.get("birth"),
            "image": pp.get("image"),
            "lp_img": lp_p.get("img"),
            "tags": tags,
            "aka": lp_p.get("aka") or None,
            "hist": lp_p.get("hist") or None,
            "rel": lp_p.get("rel") or None,
        })
    coach = [{**c, "age": age_from(c.get("birth"))} for c in lp.get("coach") or []]
    return res, coach

# ---------------------------------------------------------------- bo3.gg: история, карты

def team_name_cands(name: str | None, players: list[dict]) -> list[str]:
    """Другие названия команды по истории игроков Liquipedia: нынешняя команда большинства (GOSH у PandaScore = BC.Game Esports)
    и прежнее название, если ≥3 игрока перешли в нынешнюю одновременно (переименование: Sharks → DENDELE)."""
    cur, prev = collections.Counter(), collections.Counter()
    for p in players or []:
        H = [h for h in (p.get("hist") or []) if h.get("from")]
        now = [h for h in H if not h.get("to") and not re.search(r"loan|stand-in|inactive|trial", h.get("note") or "")]
        if not now:
            continue
        c = max(now, key=lambda h: h["from"])
        cur[c["team"]] += 1
        for h in H:
            if h.get("to") and abs(_span_days(h["to"], c["from"])) <= 20 and h["team"] != c["team"]:
                prev[h["team"]] += 1
    out = [n for n, k in cur.most_common() if k >= 3] + [n for n, k in prev.most_common() if k >= 3]
    return [n for n in dict.fromkeys(out) if norm(n) != norm(name)]


def bo3_by_roster(names: list[str], players: list[dict]) -> int | None:
    """Команда bo3 по составу: из найденных по названиям берём ту, где ≥3 игрока совпадают с нашим составом
    (18.11: GOSH = BC.Game; у bo3 «GOSH» — новая пустая команда, а под «BC.Game» — другая бразильская)."""
    nicks = {norm(p.get("nick")) for p in players or []} - {""}
    if len(nicks) < 3:
        return None
    key = "r:" + "|".join(sorted(nicks))
    if key in teams_map:
        return teams_map[key]
    best, bn = None, 0
    for nm in names:
        bare = re.sub(r"\s+(esports|e-sports|gaming|team|clan|club)$", "", nm, flags=re.IGNORECASE).strip()
        for q in dict.fromkeys([nm, bare]):
            try:
                res = bo3("/teams", {"filter[teams.name][eq]": q, "with": "players"}).get("results") or []
            except Exception as e:
                warn(f"bo3 состав {q}: {e!r}")
                continue
            for r in res:
                n = sum(1 for x in r.get("players") or [] if nick_find(x.get("nickname") or "", nicks))
                if n > bn:
                    best, bn = r.get("id"), n
    teams_map[key] = best if bn >= 3 else None
    return teams_map[key]


def bo3_roster_ok(bid: int | None, hist: list, players: list[dict]) -> bool:
    """Найденная на bo3 команда — та же, что у нас: ≥2 общих игрока (или нам не с чем сравнить)."""
    nicks = {norm(p.get("nick")) for p in players or []} - {""}
    if not bid or len(nicks) < 3:
        return bool(bid)
    if not hist:
        return False
    bp = bo3_team_players(bid, hist)
    return not bp or sum(1 for n in bp.values() if nick_find(n, nicks)) >= 2


def bo3_team_id(t: dict) -> int | None:
    """Ищет команду PandaScore на bo3.gg: по ps_id, слагу, названию."""
    key = str(t["id"])
    if teams_map.get(key):
        return teams_map[key]
    # 27.11: не найденную команду (bo3 отвечал 500 на «33») не ищем заново 12 ч — было 8 лишних запросов за каждый сбор
    miss = _bo3_miss.get(key)
    if miss and miss > iso(NOW - timedelta(hours=12)):
        return None
    found = None
    tries = []
    if t.get("slug"):
        tries.append({"filter[teams.slug][eq]": t["slug"]})
    if t.get("name"):
        spaced = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", t["name"])  # TheMongolz → The Mongolz
        bare = re.sub(r"\s+(esports|e-sports|gaming|team|clan|club|cs2?|counter-strike)$", "", t["name"], flags=re.IGNORECASE).strip()  # FUT Esports → FUT
        for nm in dict.fromkeys([t["name"], spaced, bare]):
            tries.append({"filter[teams.name][eq]": nm})
            tries.append({"filter[teams.slug][eq]": re.sub(r"[^a-z0-9]+", "-", nm.lower()).strip("-")})
    if t.get("acronym"):
        tries.append({"filter[teams.acronym][eq]": t["acronym"]})
    for params in tries:
        try:
            res = (bo3("/teams", params).get("results") or [])
        except Exception as e:
            warn(f"bo3 поиск {t.get('name')}: {e}")
            continue
        exact = [r for r in res if r.get("ps_id") == t["id"]]
        pick = exact[0] if exact else (res[0] if len(res) == 1 else None)
        if pick:
            found = pick["id"]
            add_alias(found, pick.get("name"), pick.get("slug"), pick.get("acronym"))
            break
    if found is None:
        warn(f"bo3: не нашёл команду {t.get('name')}")
        _bo3_miss[key] = iso(NOW)
    else:
        teams_map[key] = found
    return found


_bo3_hist: dict[int, list] = {}


def bo3_team_matches(bid, params: dict) -> list[dict]:
    """Матчи команды bo3 с фильтром статуса. 24.11: фильтр team_ids[overlap] не видел новые матчи мейджора
    (Liquid–Wildcard есть по team1_id, но не по overlap) — коэффициенты не подтягивались, шанс шёл от VRS.
    Спрашиваем все три фильтра и сливаем."""
    seen, out = set(), []
    sts = (params.get("filter[matches.status][in]") or "").split(",") or [""]
    for f in ("filter[matches.team_ids][overlap]", "filter[matches.team1_id][eq]", "filter[matches.team2_id][eq]"):
      for st in sts:  # статусы по одному: перечисление через запятую bo3 вместе с фильтром команды отдаёт пусто
        pr = {**params, f: bid}
        if st:
            pr["filter[matches.status][in]"] = st
        try:
            res = bo3("/matches", pr).get("results") or []
        except Exception as e:
            warn(f"bo3 матчи {bid}: {e!r}")
            continue
        for m in res:
            if m.get("id") not in seen:
                seen.add(m.get("id"))
                out.append(m)
    out.sort(key=lambda m: m.get("start_date") or "")
    return out


def bo3_upcoming(bid: int, limit: int = 10) -> list[dict]:
    """Ближайшие матчи команды (bo3.gg): дата, соперник, турнир, формат — для страницы команды."""
    j = {"results": bo3_team_matches(bid, {"page[limit]": limit, "sort": "start_date", "filter[matches.status][in]": "upcoming,current",
                                           "with": "teams,tournament"})[:limit]}
    out = []
    for m in j.get("results") or []:
        me1 = m.get("team1_id") == bid
        opp = (m.get("team2") if me1 else m.get("team1")) or {}
        out.append({"sid": str(m.get("id")), "date": m.get("start_date"), "opponent_name": opp.get("name") or "TBD", "logo": opp.get("image_url"),
                    "tournament": tour_name(m), "bo": m.get("bo_type"), "live": m.get("status") == "current"})
    return out


def bo3_history(bid: int, pages: int = 2) -> list[dict]:
    if bid in _bo3_hist:
        return _bo3_hist[bid]
    res: list[dict] = []
    for page in range(pages):
        try:
            j = bo3("/matches", {
                "page[limit]": 50, "page[offset]": page * 50, "sort": "-start_date",
                "filter[matches.status][in]": "finished",
                "filter[matches.team_ids][overlap]": bid,
                "with": "teams,tournament",
            })
        except Exception as e:
            warn(f"bo3 история {bid}: {e}")
            break
        batch = j.get("results") or []
        res.extend(batch)
        if len(batch) < 50:
            break
    _bo3_hist[bid] = res
    return res


MAP_NAMES = {"dust2": "Dust2", "de_dust2": "Dust2"}


def map_title(raw: str | None) -> str | None:
    if not raw:
        return None
    r = raw.lower()
    if r in MAP_NAMES:
        return MAP_NAMES[r]
    r = r.replace("de_", "").replace("cs_", "")
    return r[:1].upper() + r[1:]


GAMES_NEW_LIMIT = int(os.environ.get("GAMES_NEW_LIMIT", "2000"))  # bo3 — открытый API
_games_new = [0]


def bo3_games(m: dict) -> list[dict]:
    """Карты матча как есть: [{'map','n','wn','ln','ws','ls'}] (кто выиграл — по клан-тегу). Кэш навсегда."""
    key = str(m["id"])
    if key in games_cache:
        return games_cache[key]
    if _games_new[0] >= GAMES_NEW_LIMIT:
        return []  # лимит новых запросов за запуск — догрузим в следующий раз
    _games_new[0] += 1
    try:
        games = bo3("/games", {"filter[games.match_id][eq]": m["id"]}).get("results") or []
    except Exception as e:
        warn(f"bo3 карты {m['id']}: {e}")
        return []
    res = []
    for g in sorted(games, key=lambda g: g.get("number") or 0):
        if g.get("status") != "finished":
            continue
        res.append({"id": g.get("id"), "map": map_title(g.get("map_name")), "n": g.get("number"),
                    "wn": g.get("winner_clan_name"), "ln": g.get("loser_clan_name"),
                    "ws": g.get("winner_clan_score"), "ls": g.get("loser_clan_score")})
    if m.get("status") == "finished":
        games_cache[key] = res
    return res


def game_detail(gid: int | None, prio: bool = False) -> dict | None:
    """Раунды (кто выиграл, за какую сторону) и статистика игроков на карте. Кэш навсегда."""
    if not gid:
        return None
    key = str(gid)
    c = details_cache.get(key)
    if c is not None and (c.get("players") or c.get("final")):
        if c.get("rounds") and "why" not in c and (prio or _why_new[0] < WHY_NEW_LIMIT):  # prio — карты серий в итогах турниров
            _why_new[0] += 1  # 25.11: история раундов — как закончился раунд (у старых записей кэша её нет, дочитываем понемногу)
            try:
                g = bo3(f"/games/{gid}")
                c["why"] = "".join(round_why(r.get("end_reason")) for r in sorted(g.get("game_rounds") or [], key=lambda r: r.get("round_number") or 0))
            except Exception as e:
                warn(f"bo3 раунды {gid}: {e!r}")
        # 26.11 (владелец): ход раундов у только что сыгранной карты — статистика у bo3 бывает раньше раундов, и запись без
        # раундов застревала навсегда. Без раундов — перечитываем раунды раз в 10 мин, через 3 дня (40 попыток) — хватит
        if (c.get("players") and not c.get("rounds") and not c.get("rfinal") and (prio or _why_new[0] < WHY_NEW_LIMIT)
                and (c.get("rchk") or "") < iso(NOW - timedelta(minutes=10))):
            _why_new[0] += 1
            try:
                g = bo3(f"/games/{gid}")
                wtc, ltc = g.get("winner_team_clan") or {}, g.get("loser_team_clan") or {}
                c2t = {wtc.get("clan_name"): wtc.get("team_id"), ltc.get("clan_name"): ltc.get("team_id")}
                rr = sorted(g.get("game_rounds") or [], key=lambda r: r.get("round_number") or 0)
                if rr:
                    c["rounds"] = [[r.get("round_number"), c2t.get(r.get("winner_clan_name")), (r.get("winner_clan_side") or "")[:2]] for r in rr]
                    c["why"] = "".join(round_why(r.get("end_reason")) for r in rr)
                    c["wt"], c["lt"] = c.get("wt") or wtc.get("team_id"), c.get("lt") or ltc.get("team_id")
                c["rchk"] = iso(NOW)
                c["rn"] = (c.get("rn") or 0) + 1
                if c["rn"] >= 40:
                    c["rfinal"] = True
            except Exception as e:
                warn(f"bo3 раунды {gid}: {e!r}")
        return c
    if c is not None and (c.get("chk") or "") > iso(NOW - timedelta(minutes=20)):
        return c  # без статистики — перепроверяем не чаще раза в 20 минут
    if _details_new[0] >= DETAILS_NEW_LIMIT:
        return None
    _details_new[0] += 1
    try:
        g = bo3(f"/games/{gid}")  # здесь и раунды, и какой клан какой команде принадлежит
        ps = bo3(f"/games/{gid}/players_stats")
    except Exception as e:
        warn(f"bo3 карта {gid}: {e!r}")
        return None
    wtc, ltc = g.get("winner_team_clan") or {}, g.get("loser_team_clan") or {}
    clan2team = {wtc.get("clan_name"): wtc.get("team_id"), ltc.get("clan_name"): ltc.get("team_id")}
    rounds = []
    for r in sorted(g.get("game_rounds") or [], key=lambda r: r.get("round_number") or 0):
        tid = clan2team.get(r.get("winner_clan_name"))
        rounds.append([r.get("round_number"), tid, (r.get("winner_clan_side") or "")[:2]])
    players = []
    for x in ps if isinstance(ps, list) else []:
        sp = x.get("steam_profile") or {}
        players.append({
            "tid": (x.get("team_clan") or {}).get("team_id") or clan2team.get(x.get("clan_name")),
            "nick": sp.get("nickname"), "pid": sp.get("player_id"),
            "k": x.get("kills"), "d": x.get("death"), "a": x.get("assists"), "adr": x.get("adr"),
            "kast": x.get("kast"), "r": x.get("player_rating"), "fk": x.get("first_kills"), "fd": x.get("first_death"),
            "cl": x.get("clutches"), "hs": x.get("headshots"),
        })
    why = "".join(round_why(r.get("end_reason")) for r in sorted(g.get("game_rounds") or [], key=lambda r: r.get("round_number") or 0))
    d = {"wt": wtc.get("team_id"), "lt": ltc.get("team_id"), "rounds": rounds, "why": why, "players": players}
    if g.get("status") == "finished":
        # статистика игроков у bo3 появляется позже итога карты: без неё — перепроверяем; через 3 дня считаем, что её не будет
        bg = parse_iso(g.get("begin_at") or "")
        if not players:
            d["chk"] = iso(NOW)
            d["n"] = ((c or {}).get("n") or 0) + 1
            if (bg and bg < NOW - timedelta(days=3)) or d["n"] >= 30:
                d["final"] = True
        details_cache[key] = d
    return d


# Все известные названия команды: официальное, аббревиатура, слаг — с PandaScore и bo3.
team_aliases: dict[int, set] = {}


def add_alias(bid: int | None, *names: str | None) -> None:
    if not bid:
        return
    st = team_aliases.setdefault(bid, set())
    for n in names:
        if n and norm(n):
            st.add(norm(n))
            # «The MongolZ» → «mongolz», «Team Falcons» → «falcons»
            st.add(norm(re.sub(r"^(the|team)\s+|\s+(team|esports|gaming|clan)$", "", n, flags=re.IGNORECASE)))
    st.discard("")


def clan_is(clan: str | None, names: set) -> bool:
    c = norm(clan)
    if not c or not names:
        return False
    if c in names:
        return True
    return any(len(n) >= 3 and len(c) >= 3 and (c in n or n in c) for n in names)


def map_results(m: dict, bid: int) -> list[dict]:
    """Карты матча с точки зрения команды bid: [{'map','won': True/False/None,'score'}].
    Победитель карты определяется по клан-тегу и сверяется со счётом серии; если не сходится — None."""
    games = bo3_games(m)
    if not games:
        return []
    s = side_of(m, bid)
    ours = set(team_aliases.get(bid, set()))
    me_obj = (m.get("team1") if s == 1 else m.get("team2")) or {}
    opp_obj = opp_of(m, bid)
    add_alias(bid, me_obj.get("name"), me_obj.get("slug"))
    ours |= team_aliases.get(bid, set())
    theirs = {norm(opp_obj.get("name")), norm(opp_obj.get("slug")), norm(opp_obj.get("acronym"))} - {""}
    theirs -= ours
    out = []
    for g in games:
        det = details_cache.get(str(g.get("id"))) if g.get("id") else None
        if det and det.get("wt"):
            won = det["wt"] == bid
            out.append({"map": g["map"], "won": won, "ws": g["ws"], "ls": g["ls"]})
            continue
        votes = set()
        if clan_is(g["wn"], ours): votes.add(True)
        if clan_is(g["ln"], ours): votes.add(False)
        if clan_is(g["wn"], theirs): votes.add(False)
        if clan_is(g["ln"], theirs): votes.add(True)
        won = votes.pop() if len(votes) == 1 else None
        out.append({"map": g["map"], "won": won, "ws": g["ws"], "ls": g["ls"]})
    my = m.get("team1_score") if s == 1 else m.get("team2_score")
    their = m.get("team2_score") if s == 1 else m.get("team1_score")
    if isinstance(my, int) and isinstance(their, int):
        kw = sum(1 for r in out if r["won"] is True)
        kl = sum(1 for r in out if r["won"] is False)
        if kw > my or kl > their:
            for r in out:
                r["won"] = None  # клан-теги не сходятся со счётом серии — не угадываем
        elif len(out) == my + their:
            unknown = [r for r in out if r["won"] is None]
            if unknown and my - kw == 0:
                for r in unknown: r["won"] = False
            elif unknown and their - kl == 0:
                for r in unknown: r["won"] = True
    for r in out:
        ws, ls = r.pop("ws"), r.pop("ls")
        if r["won"] is None or ws is None or ls is None:
            r["score"] = None
        else:
            r["score"] = f"{ws}:{ls}" if r["won"] else f"{ls}:{ws}"
    return out


def side_of(m: dict, bid: int) -> int:
    return 1 if m.get("team1_id") == bid else 2


def opp_of(m: dict, bid: int) -> dict:
    return (m.get("team2") if m.get("team1_id") == bid else m.get("team1")) or {}


def tour_name(m: dict) -> str:
    return ((m.get("tournament") or {}).get("name") or "").strip()


def build_form(bid: int, hist: list[dict], n: int = 10) -> list[dict]:
    res = []
    for m in hist[:n]:
        s = side_of(m, bid)
        my = m.get("team1_score") if s == 1 else m.get("team2_score")
        their = m.get("team2_score") if s == 1 else m.get("team1_score")
        opp = opp_of(m, bid)
        res.append({
            "date": m.get("start_date"),
            "opponent": opp.get("acronym") or opp.get("name"),
            "opponent_name": opp.get("name"), "logo": opp.get("image_url"),
            "score": my, "opp_score": their,
            "won": m.get("winner_team_id") == bid,
            "tournament": tour_name(m),
            "tier": (m.get("tier") or "").lower(),
            "sid": m.get("id"),
        })
    return res


H2H_DAYS = 365


def bo3_h2h_matches(a: int, b: int) -> list[dict]:
    """Все завершённые матчи между двумя командами — точным запросом (обе расстановки team1/team2)."""
    res = {}
    for t1, t2 in ((a, b), (b, a)):
        try:
            j = bo3("/matches", {"page[limit]": 50, "sort": "-start_date",
                                 "filter[matches.status][in]": "finished",
                                 "filter[matches.team1_id][eq]": t1, "filter[matches.team2_id][eq]": t2,
                                 "with": "teams,tournament"})
            for m in j.get("results") or []:
                if {m.get("team1_id"), m.get("team2_id")} == {a, b}:
                    res[m["id"]] = m
        except Exception as e:
            warn(f"bo3 личные встречи {a}/{b}: {e!r}")
    return sorted(res.values(), key=lambda m: m.get("start_date") or "", reverse=True)


_h2h_matches: dict = {}


def build_h2h(a: int, b: int, hist_a: list[dict]) -> list[dict]:
    since = datetime(NOW.year, 1, 1, tzinfo=timezone.utc)  # «за год» — текущий календарный год
    exact = bo3_h2h_matches(a, b)
    if exact:
        hist_a = exact
    res = []
    for m in hist_a:
        if {m.get("team1_id"), m.get("team2_id")} != {a, b}:
            continue
        d = parse_iso(m.get("start_date"))
        if d and d < since:
            break
        sa = side_of(m, a)
        games = bo3_games(m)
        maps = []
        for i, r in enumerate(map_results(m, a)):
            win = None if r["won"] is None else (0 if r["won"] else 1)
            sides = None
            if i < len(games) and games[i].get("id") and win is not None:  # раунды за CT/T — для квадратов карт, как в сыгранных сериях
                det = details_cache.get(str(games[i]["id"])) or game_detail(games[i]["id"])
                sides = map_sides(det, win)
            maps.append({"map": r["map"], "winner": win, "score": r["score"], "sides": sides})
        _h2h_matches[str(m.get("id"))] = m
        res.append({
            "sid": str(m.get("id")),  # по нажатию открывается серия со статистикой и вето
            "date": m.get("start_date"),
            "tournament": tour_name(m),
            "bo": m.get("bo_type"),
            "score": [m.get("team1_score") if sa == 1 else m.get("team2_score"),
                      m.get("team2_score") if sa == 1 else m.get("team1_score")],
            "winner": 0 if m.get("winner_team_id") == a else 1 if m.get("winner_team_id") == b else None,
            "maps": maps,
        })
    return res


def build_maps(bids: list[int | None], hists: list[list[dict]], max_matches: int = 40) -> dict:
    since = NOW - timedelta(days=MAPS_WINDOW_DAYS)
    table: dict[str, dict] = {}
    recent: dict[str, list] = {}
    for idx, (bid, hist) in enumerate(zip(bids, hists)):
        if not bid:
            continue
        for m in hist[:max_matches]:
            d = parse_iso(m.get("start_date"))
            if d and d < since:
                break
            opp = opp_of(m, bid)
            for r in map_results(m, bid):
                name = r.get("map")
                if not name or r["won"] is None:
                    continue
                row = table.setdefault(name, {"map": name, "teams": [{"played": 0, "won": 0}, {"played": 0, "won": 0}]})
                row["teams"][idx]["played"] += 1
                row["teams"][idx]["won"] += int(r["won"])
                recent.setdefault(name, []).append({
                    "team": idx, "date": m.get("start_date"), "vs": opp.get("acronym") or opp.get("name"), "logo": opp.get("image_url"),
                    "won": r["won"], "score": r["score"], "tournament": tour_name(m), "sid": m.get("id")})
    for name in recent:
        recent[name].sort(key=lambda r: r["date"] or "", reverse=True)
    rows = sorted(table.values(), key=lambda r: -(r["teams"][0]["played"] + r["teams"][1]["played"]))
    return {"available": bool(rows), "window_days": MAPS_WINDOW_DAYS, "table": rows, "recent": recent}


STATS_WINDOW_DAYS = 90


def team_games(bid: int, hist: list[dict], max_matches: int = 30):
    """Карты команды за STATS_WINDOW_DAYS: (матч, карта, детали)."""
    since = NOW - timedelta(days=STATS_WINDOW_DAYS)
    for m in hist[:max_matches]:
        d = parse_iso(m.get("start_date"))
        if d and d < since:
            break
        for g in bo3_games(m):
            det = game_detail(g.get("id"))
            if det:
                yield m, g, det


def build_sides(bids: list[int | None], hists: list[list[dict]]) -> dict:
    """По каждой карте и в целом: % выигранных раундов за CT и T, % пистолеток (раунды 1 и 13)."""
    res: dict = {"window_days": STATS_WINDOW_DAYS, "maps": {}, "total": [None, None]}
    for idx, (bid, hist) in enumerate(zip(bids, hists)):
        if not bid:
            continue
        agg: dict = {}
        for m, g, det in team_games(bid, hist):
            if not det.get("rounds"):
                continue
            for key in (g.get("map") or "?", "__all"):
                a = agg.setdefault(key, {"ct": [0, 0], "t": [0, 0], "pistol": [0, 0], "maps": 0})
                a["maps"] += 1
                for n, tid, side in det["rounds"]:
                    if not side or tid is None:
                        continue
                    ours = tid == bid
                    my_side = side if ours else ("T" if side == "CT" else "CT")
                    k = "ct" if my_side == "CT" else "t"
                    a[k][1] += 1
                    a[k][0] += int(ours)
                    if n in (1, 13):
                        a["pistol"][1] += 1
                        a["pistol"][0] += int(ours)
        for key, a in agg.items():
            pct = {k: (round(100 * a[k][0] / a[k][1]) if a[k][1] else None) for k in ("ct", "t", "pistol")}
            row = {**pct, "maps": a["maps"], "pistol_n": a["pistol"]}
            if key == "__all":
                res["total"][idx] = row
            else:
                res["maps"].setdefault(key, [None, None])[idx] = row
    return res


BO3_PLAYERS_F = CACHE / "bo3_players.json"
bo3_players: dict = load_json(BO3_PLAYERS_F, {})   # id игрока bo3 → основной ник


def bo3_player_nick(pid) -> str | None:
    if not pid:
        return None
    k = str(pid)
    if k in bo3_players:
        return bo3_players[k]
    try:
        res = bo3("/players", {"filter[players.id][eq]": pid}).get("results") or []
        nick = next((r.get("nickname") for r in res if str(r.get("id")) == k), None)
    except Exception as e:
        warn(f"bo3 игрок {pid}: {e!r}")
        return None
    bo3_players[k] = nick
    return nick


_bo3_team_players: dict = {}


def bo3_team_players(bid: int, hist: list[dict]) -> dict:
    """id игрока bo3 → ник по составу команды на bo3.gg (запрос команды вместе с игроками)."""
    if bid in _bo3_team_players:
        return _bo3_team_players[bid]
    slug = None
    for m in hist[:10]:
        for side in ("team1", "team2"):
            t = m.get(side) or {}
            if t.get("id") == bid and t.get("slug"):
                slug = t["slug"]
                break
        if slug:
            break
    res = {}
    if slug:
        try:
            for t in bo3("/teams", {"filter[teams.slug][eq]": slug, "with": "players"}).get("results") or []:
                if t.get("id") == bid:
                    for p in t.get("players") or []:
                        if p.get("id") and p.get("nickname"):
                            res[str(p["id"])] = p["nickname"]
        except Exception as e:
            warn(f"bo3 состав {slug}: {e!r}")
    _bo3_team_players[bid] = res
    return res


def match_roster(x: dict, roster: dict, team_ids: dict | None = None) -> str | None:
    """Ключ игрока из состава для строки статистики: по нику в Steam, по частичному совпадению, по id игрока на bo3."""
    k = norm(x.get("nick"))
    if k in roster:
        return k
    for r in roster:
        if len(r) >= 3 and (r in k or (len(k) >= 3 and k in r)):
            return r
    canon = norm((team_ids or {}).get(str(x.get("pid"))) or "")
    if canon in roster:
        return canon
    import difflib
    best = max(roster, key=lambda r: difflib.SequenceMatcher(None, r, k).ratio(), default=None)
    if best and difflib.SequenceMatcher(None, best, k).ratio() >= 0.8:
        return best  # опечатки в нике Steam: Martineez → Martinez
    return None


def build_player_stats(team: dict, bid: int | None, hist: list[dict]) -> list[dict]:
    """Статистика игроков состава за STATS_WINDOW_DAYS: сначала по архиву dust2 (Rating 3.0 HLTV, владелец 06.11),
    если там у команды мало карт — по картам bo3.gg, как раньше."""
    try:
        d2 = d2_player_stats(team, STATS_WINDOW_DAYS) if (team.get("name") or team.get("acronym")) else []
    except Exception as e:
        warn(f"dust2 статистика игроков {team.get('name')}: {e!r}")
        d2 = []
    if len([x for x in d2 if x["maps"] >= 3]) >= 3:
        return d2
    if not bid:
        return []
    roster = {norm(p.get("nick")): p.get("nick") for p in team.get("players") or []}
    team_ids = bo3_team_players(bid, hist)
    agg: dict = {}
    for m, g, det in team_games(bid, hist):
        for x in det.get("players") or []:
            if x.get("tid") != bid or not x.get("nick"):
                continue
            key = match_roster(x, roster, team_ids) if roster else norm(x["nick"])
            if not key:
                continue
            a = agg.setdefault(key, {"nick": roster.get(key, x["nick"]), "maps": 0, "k": 0, "d": 0, "adr": 0.0, "kast": 0.0,
                                     "r": 0.0, "fk": 0, "fd": 0, "cl": 0, "per_map": {}})
            a["maps"] += 1
            a["k"] += x.get("k") or 0
            a["d"] += x.get("d") or 0
            a["adr"] += x.get("adr") or 0
            a["kast"] += x.get("kast") or 0
            a["r"] += x.get("r") or 0
            a["fk"] += x.get("fk") or 0
            a["fd"] += x.get("fd") or 0
            a["cl"] += x.get("cl") or 0
            pm = a["per_map"].setdefault(g.get("map") or "?", [0, 0.0])
            pm[0] += 1
            pm[1] += x.get("r") or 0
    out = []
    for a in agg.values():
        n = a["maps"] or 1
        best = sorted(((mp, v[1] / v[0], v[0]) for mp, v in a["per_map"].items() if v[0] >= 3), key=lambda t: -t[1])
        out.append({
            "nick": a["nick"], "maps": a["maps"],
            "rating": round(a["r"] / n, 2), "kd": round(a["k"] / a["d"], 2) if a["d"] else None,
            "adr": round(a["adr"] / n, 1), "kast": round(100 * a["kast"] / n), "opening": a["fk"] - a["fd"],
            "clutches": a["cl"], "best_map": best[0][0] if best else None, "worst_map": best[-1][0] if len(best) > 1 else None,
        })
    for x in out:
        hs = hltv_player_stats(x["nick"])
        x["hltv"] = hs
    # игроки состава без карт на bo3, но со статистикой HLTV
    have = {norm(x["nick"]) for x in out}
    for p in team.get("players") or []:
        if norm(p.get("nick")) not in have:
            hs = hltv_player_stats(p.get("nick") or "")
            if hs:
                out.append({"nick": p["nick"], "hltv": hs, "best_map": None})
    out.sort(key=lambda x: -((x.get("hltv") or {}).get("rating") or 0))
    return out



# ---------------------------------------------------------------- подробности серии: карты, счёт, статистика игроков

_nick_new = [0]


def series_players(rows: list[dict], tid, names: dict) -> list[list]:
    """Строки статистики одной команды: [ник, убийства, смерти, ADR, KAST %, рейтинг] — по рейтингу."""
    agg: dict = {}
    for x in rows:
        if x.get("tid") != tid:
            continue
        pid = str(x.get("pid") or "")
        nick = names.get(pid) or bo3_players.get(pid) or x.get("nick") or "?"
        if pid and pid not in names and pid not in bo3_players and _nick_new[0] < 120:
            _nick_new[0] += 1
            nick = bo3_player_nick(pid) or nick
        a = agg.setdefault(pid or nick, {"nick": nick, "n": 0, "k": 0, "d": 0, "adr": 0.0, "kast": 0.0, "r": 0.0})
        a["n"] += 1
        a["k"] += x.get("k") or 0
        a["d"] += x.get("d") or 0
        a["adr"] += x.get("adr") or 0
        a["kast"] += x.get("kast") or 0
        a["r"] += x.get("r") or 0
    out = []
    for a in agg.values():
        n = a["n"] or 1
        out.append([a["nick"], a["k"], a["d"], round(a["adr"] / n, 1), round(100 * a["kast"] / n), round(a["r"] / n, 2)])
    out.sort(key=lambda r: -r[5])
    return out


WHY_NEW_LIMIT = 400  # старых карт за сбор, у которых дочитываем, как закончились раунды
_why_new = [0]


def round_why(r: str | None) -> str:
    """Как закончился раунд (bo3 end_reason): e — все убиты, b — бомба взорвана, d — разминирована, t — время вышло."""
    x = (r or "").lower()
    return "d" if "defus" in x else "b" if "bomb" in x else "t" if "saved" in x or "time" in x else "e" if "win" in x else "?"  # BombDefused — раньше «bomb»


def map_rounds(det: dict | None, win: int | None) -> list | None:
    """История раундов карты: ["0Tb", "1Ce", …] — кто взял раунд (0/1 — команда серии), за какую сторону, как."""
    if not det or win not in (0, 1) or not det.get("rounds"):
        return None
    why = det.get("why") or ""
    out = []
    for j, (_, tid, side) in enumerate(det["rounds"]):
        if tid is None or not side:
            out.append("")
            continue
        i = win if tid == det.get("wt") else 1 - win
        out.append(f"{i}{'C' if side.upper().startswith('CT') else 'T'}{why[j] if j < len(why) else '?'}")
    return out


def map_sides(det: dict | None, win: int | None) -> list | None:
    """Раунды по сторонам на карте: [[CT, T] команды 1, [CT, T] команды 2]. win — индекс победителя карты (0/1)."""
    if not det or win not in (0, 1) or not det.get("rounds"):
        return None
    out = [[0, 0], [0, 0]]
    for _, tid, side in det["rounds"]:
        if tid is None or not side:
            continue
        i = win if tid == det.get("wt") else 1 - win
        out[i][0 if side.upper().startswith("CT") else 1] += 1
    return out if sum(map(sum, out)) else None


def series_detail(m: dict) -> dict | None:
    """Завершённая серия bo3: карты со счётом и статистика игроков (по серии и по каждой карте)."""
    t1, t2 = m.get("team1_id"), m.get("team2_id")
    if not t1 or not t2:
        return None
    games = bo3_games(m)
    names = {}
    names.update(_bo3_team_players.get(t1) or {})
    names.update(_bo3_team_players.get(t2) or {})
    maps, every = [], []
    for g in games:
        det = game_detail(g.get("id"), prio=True) or {}
        win = 0 if det.get("wt") == t1 else 1 if det.get("wt") == t2 else None
        ws, ls = g.get("ws"), g.get("ls")
        score = ([ws, ls] if win == 0 else [ls, ws]) if win is not None and ws is not None and ls is not None else None
        rows = det.get("players") or []
        every += rows
        maps.append({"map": g.get("map"), "score": score, "winner": win, "sides": map_sides(det, win), "rounds": map_rounds(det, win),
                     "players": [series_players(rows, t1, names), series_players(rows, t2, names)] if rows else None})
    tm1, tm2 = m.get("team1") or {}, m.get("team2") or {}
    out = {
        "id": m["id"], "date": m.get("start_date"), "bo": m.get("bo_type"),
        "tournament": tour_name(m) or None,
        "teams": [{"name": tm1.get("name"), "acronym": tm1.get("acronym"), "score": m.get("team1_score"), "logo": tm1.get("image_url")},
                  {"name": tm2.get("name"), "acronym": tm2.get("acronym"), "score": m.get("team2_score"), "logo": tm2.get("image_url")}],
        "winner": 0 if m.get("winner_team_id") == t1 else 1 if m.get("winner_team_id") == t2 else None,
        "maps": maps,
        "players": [series_players(every, t1, names), series_players(every, t2, names)] if every else None,
    }
    try:
        d2_enrich(out)  # статистика игроков — HLTV Rating 3.0 с dust2, где матч есть в архиве
    except Exception as e:
        warn(f"dust2 в серии {m.get('id')}: {e!r}")
    return out


ROUND_RU = [(r"grand final", "гранд-финал"), (r"upper bracket", "верхняя сетка"), (r"lower bracket", "нижняя сетка"),
            (r"quarter-?finals?", "четвертьфинал"), (r"semi-?finals?", "полуфинал"), (r"\bfinals?\b", "финал"),
            (r"\bround\b", "раунд"), (r"\bgroup\b", "группа"), (r"opening( matches?)?", "стартовые матчи"),
            (r"decider( matches?)?", "решающий матч"), (r"elimination( matches?)?", "матч на вылет"), (r"\bstage\b", "стадия"),
            (r"playoffs?", "плей-офф"), (r"swiss", "швейцарка")]


def round_ru(s: str | None) -> str | None:
    if not s:
        return None
    t = s
    for rx, ru in ROUND_RU:
        t = re.sub(rx, ru, t, flags=re.IGNORECASE)
    return t[:1].upper() + t[1:]


_bo3_tours: dict = {}


def bo3_tour_bg(name: str) -> str | None:
    """Фон карточки турнира: широкий баннер bo3.gg, если есть, иначе обложка турнира."""
    if _bo3_tours.get("list") is None:
        bo3_tournament_for("")  # загрузит список турниров
    nn = tour_norm(name)
    for t in _bo3_tours.get("list") or []:
        tn = (t.get("name") or "").replace("Intel Extreme Masters", "IEM")
        if tour_same(tn, nn) or tour_same(name, tour_norm(tn)):
            return t.get("banner_image_url") or t.get("image_url")
    return None


def bo3_tournament_for(name: str) -> dict | None:
    """Турнир bo3.gg (со стадиями, раундами и матчами) по нашему названию."""
    if _bo3_tours.get("list") is None:
        try:
            _bo3_tours["list"] = bo3("/tournaments", {"page[limit]": 40, "sort": "-start_date", "filter[tournaments.tier][in]": ",".join(sorted(TIERS)),
                                                      "filter[tournaments.status][in]": "upcoming,current,finished"}).get("results") or []
        except Exception as e:
            warn(f"bo3 турниры (итоги): {e!r}")
            _bo3_tours["list"] = []
    res = _bo3_tours["list"]
    if not name:
        return None
    nn = tour_norm(name)
    same = lambda t: tour_same((t.get("name") or "").replace("Intel Extreme Masters", "IEM"), nn) or \
        tour_same(name, tour_norm((t.get("name") or "").replace("Intel Extreme Masters", "IEM")))
    STG = re.compile(r"\s+(Stage\s*\d+|Play-?in|Opening Stage|Elimination Stage)\s*$", re.I)
    cands = [t for t in res if same(t)]
    pick = next((t for t in cands if not STG.search(t.get("name") or "")), cands[0] if cands else None)
    if not pick:
        return None
    try:
        T = bo3(f"/tournaments/{pick['slug']}")
    except Exception as e:
        warn(f"bo3 турнир {pick.get('slug')}: {e!r}")
        return None
    # 24.11: bo3 вынес Stage 1 и Stage 2 мейджора в отдельные турниры («PGL Major Singapore 2026 Stage 1») — пропали из обзора.
    # Собираем их обратно в один турнир: стадии по дате начала, перед стадиями основного.
    base = STG.sub("", pick.get("name") or "").strip().lower()
    kids = sorted([t for t in res if t is not pick and STG.search(t.get("name") or "") and STG.sub("", t["name"]).strip().lower() == base],
                  key=lambda t: t.get("start_date") or "")
    pre = []
    for k in kids:
        try:
            K = bo3(f"/tournaments/{k['slug']}")
        except Exception as e:
            warn(f"bo3 стадия {k.get('slug')}: {e!r}")
            continue
        for st in K.get("stages") or []:
            title = re.sub(re.escape(K.get("name") or "") + r"\s*", "", st.get("title") or "").strip() or STG.search(k["name"]).group(1)
            pre.append({**st, "title": title})
    if pre:
        main = sorted(T.get("stages") or [], key=lambda x: x.get("sequence_number") or 0)
        T = {**T, "stages": [{**st, "sequence_number": i} for i, st in enumerate(pre + main)]}
    return T


_refill_n = [0]


def results_stages(T: dict) -> list:
    """Сетка/швейцарка турнира bo3 для «Обзора» (стадии → раунды → матчи со счётом)."""
    stages = []
    for st in sorted(T.get("stages") or [], key=lambda x: x.get("sequence_number") or 0):
        stage = re.sub(re.escape(T.get("name") or "") + r"\s*", "", st.get("title") or "").strip() or None
        rounds = []
        for rd in sorted(st.get("rounds") or [], key=lambda x: ({"upper": 0, "lower": 1}.get(x.get("bracket_type") or "", 2), x.get("round_index") or 0)):
            ms = []
            for m in sorted(rd.get("matches") or [], key=lambda x: x.get("position") or 0):
                t1, t2 = m.get("team1") or {}, m.get("team2") or {}
                ms.append({"id": m.get("id"), "a": t1.get("name"), "b": t2.get("name"), "la": t1.get("image_url"), "lb": t2.get("image_url"),
                           "sa": m.get("team1_score"), "sb": m.get("team2_score"),
                           "st": m.get("status"), "date": m.get("start_date"), "bo": m.get("bo_type"),
                           "w": 0 if m.get("winner_team_id") and m.get("winner_team_id") == m.get("team1_id") else 1 if m.get("winner_team_id") and m.get("winner_team_id") == m.get("team2_id") else None})
            rounds.append({"name": round_ru(rd.get("name")), "bracket": rd.get("bracket_type"), "matches": ms})
        stages.append({"title": round_ru(stage) or "Стадия", "format": st.get("format_type"), "status": st.get("status"), "rounds": rounds})
    return stages


def quick_stages_sync(L: dict) -> None:
    """Быстрый проход (раз в 5 мин): сетка/швейцарка идущих турниров тир-1 в «Обзоре» — счёт сыгранного матча
    на сайте через 5–10 мин, а не со сбором статистики (владелец 25.11). Матчи со статистикой — по-прежнему stats/full."""
    n = 0
    for tr in L.get("tournaments") or []:
        b, e = parse_iso(tr.get("begin")), parse_iso(tr.get("end"))
        if tr.get("tier") != "s" or not b or not (b - timedelta(hours=6) <= NOW <= (e or b) + timedelta(hours=12)):
            continue
        path = OUT / "results" / (re.sub(r"[^\w-]", "-", str(tr["id"])) + ".json")
        rj = load_json(path, None)
        if rj is None:
            continue
        try:
            T = bo3_tournament_for(tr["name"])
            st = results_stages(T) if T else []
        except Exception as ex:
            warn(f"Сетка быстро {tr['name']}: {ex!r}")
            continue
        if st and json.dumps(st, sort_keys=True) != json.dumps(rj.get("stages"), sort_keys=True):
            rj["stages"], rj["stages_t"] = st, iso(NOW)
            save_json(path, rj)
            n += 1
    print(f"Сетки идущих турниров: обновлено {n}")


def build_results(tr: dict) -> dict | None:
    """Сыгранные матчи турнира со статистикой — для вкладки «Завершённые»."""
    T = bo3_tournament_for(tr["name"])
    if not T:
        return None
    prev_res = load_json(OUT / "results" / (re.sub(r"[^\w-]", "-", str(tr["id"])) + ".json"), {}) or {}
    prev_veto = {str(x.get("id")): x["veto"] for x in prev_res.get("matches") or [] if x.get("veto")}  # найденное вето не теряем
    out, stages = [], results_stages(T)
    for st in T.get("stages") or []:
        stage = re.sub(re.escape(T.get("name") or "") + r"\s*", "", st.get("title") or "").strip() or None
        for rd in st.get("rounds") or []:
            for m in rd.get("matches") or []:
                if m.get("status") != "finished":
                    continue
                m = {**m, "tournament": {"name": T.get("name")}}
                for side in ("team1", "team2"):
                    t = m.get(side) or {}
                    add_alias(t.get("id"), t.get("name"), t.get("slug"), t.get("acronym"))
                try:
                    d = series_detail(m)
                except Exception as e:
                    warn(f"Итог матча {m.get('id')}: {e!r}")
                    d = None
                if d:
                    if prev_veto.get(str(d.get("id"))):
                        d["veto"] = prev_veto[str(d.get("id"))]
                    try:
                        attach_veto(d)
                    except Exception as e:
                        warn(f"Вето итога: {e!r}")
                    d["stage"] = round_ru(stage)
                    d["round"] = round_ru(rd.get("name"))
                    d["tournament"] = tr["name"]
                    out.append(d)
    out.sort(key=lambda x: x.get("date") or "", reverse=True)
    return {"updated": iso(NOW), "tournament": tr["name"], "matches": out, "stages": stages}


# ---------------------------------------------------------------- рейтинг Valve (VRS) и призовые места

VRS_REGION = {"europe": "Европа", "americas": "Америка", "eu": "Европа", "am": "Америка", "na": "Америка", "sa": "Америка", "as": "Азия", "asia": "Азия"}


def parse_ranked(h: str) -> list[dict]:
    """Страница рейтинга HLTV (Valve или собственный): место, название, очки, регион, id команды."""
    logos = {}
    for blk in re.sub(r"\s+", " ", h).split('class="ranked-team standard-box"')[1:]:
        lg = re.search(r'<span class="team-logo"><img alt="([^"]+)" src="([^"]+)"', blk)
        if lg:
            logos[strip_html(lg.group(1))] = _html.unescape(lg.group(2))
    b = hclean(h)
    out = []
    for blk in b.split('<div class="ranked-team standard-box">')[1:]:
        pos = re.search(r'class="position[^"]*">#(\d+)<', blk)
        nm = re.search(r'<span class="name">([^<]+)</span>', blk)
        pts = re.search(r'<span class="points">\((\d+)', blk)
        reg = re.search(r'<span class="region region-([a-z]+)">([^<]*)<', blk)
        tid = re.search(r'href="/team/(\d+)/([^"#?]+)"', blk)
        if not (pos and nm and pts):
            continue
        out.append({"rank": int(pos.group(1)), "name": strip_html(nm.group(1)), "points": int(pts.group(1)),
                    "region": (VRS_REGION.get(reg.group(1)) or VRS_REGION.get(reg.group(2).strip().lower()) or reg.group(2)) if reg else None,
                    "hltv": {"id": int(tid.group(1)), "slug": tid.group(2)} if tid else None,
                    "logo": logos.get(strip_html(nm.group(1)))})
    seen: dict = {}
    for r in out:  # место внутри своего региона
        seen[r.get("region")] = seen.get(r.get("region"), 0) + 1
        r["reg_rank"] = seen[r.get("region")]
    return out


_vrs_adj: dict = {}


def vrs_table() -> list[dict]:
    """Живой рейтинг для показа и прогнозов. Свежий (< 2 ч) — как на HLTV. Если страница рейтинга HLTV давно не
    отвечала (26.11: пауза после отказа, очки не менялись с 13:19, а команды сыграли Round 4 — у LVG и Heroic были
    старые очки), к очкам HLTV прибавляется сдвиг по нашей модели: пересчёт «сейчас» минус пересчёт на момент снимка
    HLTV. Это добавляет только сыгранное после снимка, остальное остаётся как на HLTV."""
    tbl = vrs_table_raw()
    c = hltv_cache.get("vrs3") or {}
    t0 = parse_iso(c.get("t"))
    if not tbl or not t0 or NOW - t0 < timedelta(hours=2) or FAST or _vrs_adj.get("busy"):
        return tbl
    if "tbl" in _vrs_adj:
        return _vrs_adj["tbl"]
    _vrs_adj["busy"] = True
    try:
        L = vrs_live()
        d0 = _days(t0)
        r0 = VM.compute(L.ds, now=d0, matches=[m for m in L.ds["matches"] + L.new if m["t"] <= d0], prizes=L.prizes)["rating"]
        r1 = L.base
        out, n = [], 0
        for r in tbl:
            k = L.key(r["name"])
            if k in r0 and k in r1 and abs(r1[k] - r0[k]) < 150:
                d = r1[k] - r0[k]
                if abs(d) >= 0.5:
                    n += 1
                r = dict(r, points=int(round(r["points"] + d)))
            out.append(r)
        out.sort(key=lambda r: -(r.get("points") or 0))
        reg = {}
        for i, r in enumerate(out, 1):
            r["rank"] = i
            if r.get("region"):
                reg[r["region"]] = reg.get(r["region"], 0) + 1
                r["reg_rank"] = reg[r["region"]]
        print(f"VRS: рейтинг HLTV не обновлялся {(NOW - t0).total_seconds() / 3600:.1f} ч — очки сдвинуты по модели у {n} команд")
        _vrs_adj["tbl"] = out
        return out
    except Exception as e:
        warn(f"VRS: сдвиг по модели: {e!r}")
        return tbl
    finally:
        _vrs_adj["busy"] = False


def vrs_table_raw() -> list[dict]:
    """Живой рейтинг Valve с HLTV: место, очки, регион (учитывает и незавершённые турниры)."""
    def fn():
        h = hltv_get("/valve-ranking/teams")
        if h:  # на странице рейтинга есть ссылки на игроков составов — запоминаем их id без лишних запросов
            ids = {norm(sl): {"id": int(i), "slug": sl} for i, sl in re.findall(r'href="/player/(\d+)/([^"/?#]+)"', h)}
            if ids:
                hltv_cache["rkpl"] = {"t": iso(NOW), "data": ids}
        return parse_ranked(h) if h else None
    # живые очки — на каждом полном сборе (раз в 3 ч, один запрос): прогноз «Победа/Поражение» считается от них
    return hltv_cached("vrs3", fn, ttl_h=1) or []


def hltv_world_ranking() -> list[dict]:
    def fn():
        h = hltv_get("/ranking/teams")
        return parse_ranked(h) if h else None
    return hltv_cached("hltvrank", fn) or []


def valve_md_table() -> list[dict]:
    """Официальный рейтинг Valve с GitHub (снимок раз в месяц) — если на HLTV меньше 100 команд."""
    def fn():
        base = "https://api.github.com/repos/ValveSoftware/counter-strike_regional_standings/contents/live/" + str(NOW.year)
        files = sorted(x["name"] for x in json.loads(http_get(base, {"Accept": "application/vnd.github+json"})) if x.get("type") == "file")
        raw = "https://raw.githubusercontent.com/ValveSoftware/counter-strike_regional_standings/main/live/%d/" % NOW.year
        glob = [f for f in files if f.startswith("standings_global")][-1]
        region = {}
        for key, ru in (("europe", "Европа"), ("americas", "Америка"), ("asia", "Азия")):
            fs = [f for f in files if f.startswith("standings_" + key)]
            if fs:
                for line in http_get(raw + fs[-1]).decode("utf-8", "replace").splitlines():
                    c = [x.strip() for x in line.split("|")]
                    if len(c) > 4 and c[1].isdigit():
                        region[c[3]] = (ru, int(c[1]))
        out = []
        for line in http_get(raw + glob).decode("utf-8", "replace").splitlines():
            c = [x.strip() for x in line.split("|")]
            if len(c) > 4 and c[1].isdigit():
                rg = region.get(c[3]) or (None, None)
                out.append({"rank": int(c[1]), "name": c[3], "points": int(c[2]), "region": rg[0], "reg_rank": rg[1], "hltv": None,
                            "roster": [x.strip() for x in c[4].split(",") if x.strip()]})
        return {"date": glob[17:27].replace("_", "-"), "teams": out} if out else None
    return hltv_cached("valvemd", fn) or {}


def vrs_find(t: dict, table: list[dict]) -> dict | None:
    if t.get("_alt") and norm(t.get("name")) in TEAM_TEMP_NAMES:  # временное имя на мейджоре: GOSH — это BC.Game, а не
        return vrs_find({"name": t["_alt"]}, table)                   # другая «GOSH» со 170-го места (24.11: очки 765 вместо 1266)
    keys = []
    for x in (t.get("name"), t.get("acronym"), re.sub(r"(?<=[a-z])(?=[A-Z])", " ", t.get("name") or "")):
        if x:
            keys += [norm(x), norm(re.sub(r"^(the|team)\s+|\s+(team|esports|gaming|clan)$", "", x, flags=re.IGNORECASE))]
    keys = [k for k in dict.fromkeys(keys) if k]
    for r in table:
        if norm(r["name"]) in keys:
            return r
    for r in table:
        n = norm(r["name"])
        if any(len(k) >= 4 and len(n) >= 4 and (k in n or n in k) for k in keys):
            return r
    for r in table:  # сокращение по первым буквам: NIP → Ninjas in Pyjamas
        words = re.findall(r"[A-Za-z0-9]+", r["name"])
        ini = "".join(w[0] for w in words).lower()
        if len(words) >= 3 and ini in keys:
            return r
    if t.get("_alt"):  # то же, но под названием со страницы команды (по составу: PVISION → PARIVISION)
        return vrs_find({"name": t["_alt"]}, table)
    return None


VRS_K = 32  # как в личных встречах модели Valve (сверено с таблицами пересчёта в репозитории Valve)
VALVE_RAW = "https://raw.githubusercontent.com/ValveSoftware/counter-strike_regional_standings/main/live/"


def valve_curve(x: float) -> float:
    """Кривая Valve для «баунти»: 1 / (1 + |log10 x|), сверено с файлами рейтинга."""
    return 1.0 if x >= 1 else 0.0 if x <= 0 else 1 / (1 + abs(math.log10(x)))


def valve_links() -> dict:
    """norm(команда) → путь к файлу с разбором её очков в официальном рейтинге Valve."""
    def fn():
        base = "https://api.github.com/repos/ValveSoftware/counter-strike_regional_standings/contents/live/" + str(NOW.year)
        files = sorted(x["name"] for x in json.loads(http_get(base, {"Accept": "application/vnd.github+json"})) if x.get("type") == "file")
        glob = [f for f in files if f.startswith("standings_global")][-1]
        out = {}
        for line in http_get(VALVE_RAW + f"{NOW.year}/" + glob).decode("utf-8", "replace").splitlines():
            c = [x.strip() for x in line.split("|")]
            m = re.search(r"\((details/[^)]+)\)", line)
            if len(c) > 4 and c[1].isdigit() and m:
                out.setdefault(norm(c[3]), f"{NOW.year}/" + m.group(1))
        return {"date": glob[17:27].replace("_", "-"), "links": out} if out else None
    return hltv_cached("valvelinks2", fn) or {}


def valve_detail(name: str) -> dict | None:
    links = valve_links().get("links") or {}
    path = links.get(norm(name)) or next((v for k, v in links.items() if len(k) >= 3 and (k in norm(name) or norm(name) in k)), None)
    return valve_detail_path(path) if path else None


def valve_detail_path(path: str) -> dict | None:
    def fn():
        t = http_get(VALVE_RAW + path).decode("utf-8", "replace")
        num = lambda rx: float(re.search(rx, t).group(1))
        d = {"offered": num(r"Bounty Offered:\s*([\d.]+)"), "collected": num(r"Bounty Collected:\s*([\d.]+)"),
             "network": num(r"Opponent Network:\s*([\d.]+)"), "lan": num(r"LAN Wins:\s*([\d.]+)"),
             "seed": num(r"Starting Rank Value \(([\d.]+)\)")}
        mm = re.search(r"400 \+ \( \( [\d.]+ - ([\d.]+) \) / \( ([\d.]+) - [\d.]+ \) \)", t)
        d["min"], d["max"] = (float(mm.group(1)), float(mm.group(2))) if mm else (0.0, 1.0)
        bc, net, lan, opp, rows = [], [], [], {}, []
        for line in t.split('id="table1"', 1)[-1].split('id="table2"', 1)[0].splitlines():
            c = [x.strip() for x in line.split("|")]
            if len(c) < 12 or not c[1].isdigit():
                continue
            adj = lambda x: float(re.search(r"\(([\d.]+)\)", x).group(1)) if "(" in x else None
            base = lambda x: float(re.match(r"([\d.]+)", x).group(1)) if re.match(r"[\d.]+", x) else None
            for col, lst in ((8, bc), (9, net), (10, lan)):
                v = adj(c[col])
                if v is not None:
                    lst.append(v)
            if c[5] == "W" and re.match(r"\d{4}-\d\d-\d\d$", c[3]):
                # «сырые» значения победы и вес турнира — чтобы пересчитать вес давности на сегодня (см. valve_aged)
                ew = base(c[7]) if c[7] != "-" else None
                rows.append({"d": c[3], "ew": ew, "bc": base(c[8]) if c[8] != "-" else None,
                             "net": base(c[9]) if c[9] != "-" else None, "lan": base(c[10]) if c[10] != "-" else None})
            # «сырые» баунти и сеть соперника (до весов) — нужны, чтобы посчитать, что даст новая победа над ним
            if c[5] == "W":  # «-» — значение не попало в десятку лучших, его не видно; берём только видимые
                o = opp.setdefault(norm(c[4]), {"date": c[3]})
                for f, col in (("bounty", 8), ("network", 9)):
                    v = base(c[col])
                    if v is not None and f not in o:
                        o[f] = v
        d.update({"bc": bc, "net": net, "lanl": lan, "opp": opp, "rows": rows})
        return d
    return hltv_cached("valvedet3:" + path, fn)


def valve_age(day: str, at: datetime) -> float:
    """Вес давности Valve: 1 за последние 30 дней, дальше линейно до 0 за 180 дней (сверено со всеми снимками 2026)."""
    d = parse_iso(day + "T00:00:00Z")
    if not d:
        return 0.0
    return min(1.0, max(0.0, ((d - at).total_seconds() / 86400 + 180) / 150))


def valve_aged(W: dict, at: datetime) -> dict:
    """Факторы из разбора Valve, пересчитанные на сегодня: разбор — на начало месяца, а старые победы с тех пор
    подешевели. Проверка на снимках 2026 (tools/vrs_backtest.py): ошибка вклада победы меньше на 7–24%."""
    if not W.get("rows"):
        return W
    bc, net, lan = [], [], []
    for r in W["rows"]:
        a = valve_age(r["d"], at)
        if r.get("bc") is not None and r.get("ew") is not None:
            bc.append(r["bc"] * r["ew"] * a)
        if r.get("net") is not None and r.get("ew") is not None:
            net.append(r["net"] * r["ew"] * a)
        if r.get("lan") is not None:
            lan.append(r["lan"] * a)
    return dict(W, bc=bc, net=net, lanl=lan)


def valve_bases() -> dict:
    """norm(команда) → её «сырые» баунти и сеть, как их видят победители (из разборов Valve по топ-60)."""
    links = valve_links()
    key = "vbase2:" + (links.get("date") or "")
    c = hltv_cache.get(key)
    if c:
        return c["data"]
    out = {}
    for path in list(dict.fromkeys((links.get("links") or {}).values()))[:60]:
        try:
            dd = valve_detail_path(path) or {}
        except Exception:
            continue
        for k, v in (dd.get("opp") or {}).items():
            o = out.setdefault(k, {})
            for f in ("bounty", "network"):
                if f in v and (f not in o or v["date"] > o.get(f + "_d", "")):
                    o[f], o[f + "_d"] = v[f], v["date"]
    if out:
        hltv_cache[key] = {"t": iso(NOW), "data": out}
    return out


def valve_inv_curve(y: float) -> float:
    """Обратная кривая: из «Bounty Offered» в разборе (после кривой) — сырое значение, которое получает победитель."""
    return 1.0 if y >= 1 else 0.0 if y <= 0 else 10 ** -(1 / y - 1)


def prize_usd(v) -> float:
    m = re.search(r"([\d][\d,. ]*)", str(v or ""))
    try:
        return float(re.sub(r"[^\d]", "", m.group(1))) if m else 0.0
    except ValueError:
        return 0.0


GLICKO_Q = math.log(10) / 400
GLICKO_RD = 75.0  # Valve: setFixedRD(75) — Glicko с постоянным отклонением
GLICKO_G = 1 / math.sqrt(1 + 3 * GLICKO_Q ** 2 * GLICKO_RD ** 2 / math.pi ** 2)


def glicko_delta(r: float, ro: float, score: float, info: float = 1.0) -> float:
    """Изменение очков за одну встречу — ровно как glicko.js в репозитории Valve."""
    ev = 1 / (1 + 10 ** (GLICKO_G * (r - ro) / -400))
    adj = 1 / (1 / GLICKO_RD ** 2 + GLICKO_Q ** 2 * GLICKO_G ** 2 * ev * (1 - ev) * info * info)
    return GLICKO_Q * adj * GLICKO_G * (score - ev) * info


def vrs_outcomes_valve(a: dict, b: dict, table: list[dict], lan: bool = True, hists: list | None = None,
                       bids: list | None = None, prize=None, since: str = "") -> dict | None:
    """Прогноз как у Valve/HLTV: победитель получает очки за личную встречу (Glicko, RD=75, по текущим очкам)
    и за рост своих факторов: баунти соперника и его сеть (сырые значения × вес турнира), LAN-победа.
    Проигравший — только личную встречу. Факторы — из официального разбора Valve на начало месяца."""
    da, db = valve_detail(a["name"]), valve_detail(b["name"])
    if not da or not db:
        return None
    bases = valve_bases()
    def base_of(name, W):
        x = bases.get(norm(name)) or next((v for k, v in bases.items() if len(k) >= 3 and (k in norm(name) or norm(name) in k)), None)
        x = x or {}
        return x.get("bounty", valve_inv_curve(W["offered"])), x.get("network", W["network"])  # запасной вариант
    ew_cur = valve_curve(min(max(prize_usd(prize), 1.0), 1e6) / 1e6) if prize_usd(prize) else 0.5
    da, db = valve_aged(da, NOW), valve_aged(db, NOW)  # старые победы подешевели с начала месяца
    da, db = dict(da, bc=list(da["bc"]), net=list(da["net"]), lanl=list(da["lanl"])), dict(db, bc=list(db["bc"]), net=list(db["net"]), lanl=list(db["lanl"]))
    def top(vals, v=None):
        return sum(sorted(vals + ([v] if v is not None else []), reverse=True)[:10]) / 10
    def seed_of(W, extra=None):
        bc = valve_curve(top(W["bc"], extra and extra[0]))
        net = top(W["net"], extra and extra[1])
        ln = top(W["lanl"], extra and extra[2])
        avg = (W["offered"] + bc + net + ln) / 4
        return min(2000.0, 400 + (avg - W["min"]) / max(1e-6, W["max"] - W["min"]) * 1600)
    # победы после снимка Valve (например, на идущем турнире) — добавляем, чтобы факторы были как сейчас
    snap = (valve_links().get("date") or "")
    for W, bid, hist in zip((da, db), bids or [None, None], hists or [[], []]):
        if not bid:
            continue
        for m in hist or []:
            if (m.get("start_date") or "")[:10] < snap or m.get("winner_team_id") != bid:
                continue
            on = opp_of(m, bid).get("name") or ""
            od = valve_detail(on)
            if not od:
                continue
            ob, onet = base_of(on, od)
            same = bool(since) and (m.get("start_date") or "")[:10] >= since[:10]  # матч идущего турнира
            ew = ew_cur if same else 0.5
            W["bc"].append(ob * ew); W["net"].append(onet * ew)
            W["lanl"].append(1.0 if (m.get("tier") or "").lower() == "s" else 0.0)
    for W in (da, db):
        W["seed0"] = seed_of(W)
    def gain(W, L, lname):
        ob, onet = base_of(lname, L)
        return max(0.0, seed_of(W, (ob * ew_cur, onet * ew_cur, 1.0 if lan else 0.0)) - W["seed0"])
    pa0, pb0 = float(a["points"]), float(b["points"])
    res = {}
    for win in (0, 1):
        if win == 0:
            dA, dB = gain(da, db, b["name"]) + glicko_delta(pa0, pb0, 1), glicko_delta(pb0, pa0, 0)
        else:
            dA, dB = glicko_delta(pa0, pb0, 0), gain(db, da, a["name"]) + glicko_delta(pb0, pa0, 1)
        dA, dB = round(dA), round(dB)
        pa, pb = a["points"] + dA, b["points"] + dB
        others = [r["points"] for r in table if r["name"] not in (a["name"], b["name"])]
        ra = 1 + sum(1 for p in others + [pb] if p > pa)
        rb = 1 + sum(1 for p in others + [pa] if p > pb)
        res["win" + str(win)] = [{"delta": dA, "points": pa, "rank": ra}, {"delta": dB, "points": pb, "rank": rb}]
    res["model"] = "valve"
    return res


VRS_DS_F = CACHE / "vrs_dataset.json"
# одиночные матчи (история bo3, форма) — не старше 10 дней до снимка: более ранних у HLTV нет (Wildcard 06.11: +11 очков);
# итоги турниров (results) — целиком: турнир, шедший во время снимка, Valve пропустил, а HLTV учитывает
VRS_FORM_DAYS = 10
_vrs_live: dict = {}


def vrs_dataset() -> dict | None:
    """Набор данных модели Valve по последнему снимку: все матчи и призовые из разборов команд (live/<год>/details).
    Строится раз на снимок (раз в месяц): git sparse-clone одной папки, ~380 файлов; дальше — из кэша."""
    day = (valve_links().get("date") or "").replace("-", "_")
    if not day:
        return None
    c = load_json(VRS_DS_F, None)
    if c and c.get("day") == day and c.get("v") == VM.VERSION:
        return c
    import subprocess
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        repo = os.path.join(tmp, "valve")
        url = "https://github.com/ValveSoftware/counter-strike_regional_standings"
        subprocess.run(["git", "clone", "-q", "--depth", "1", "--filter=blob:none", "--sparse", url, repo], check=True, timeout=900)
        subprocess.run(["git", "-C", repo, "sparse-checkout", "set", f"live/{day[:4]}/details/{day}"], check=True, timeout=900)
        ds = VM.prepare(os.path.join(repo, "live", day[:4]), day)
    save_json(VRS_DS_F, ds)
    print(f"VRS: набор данных снимка {day} — команд {sum(1 for d in ds['teams'].values() if d.get('listed'))}, матчей {len(ds['matches'])}")
    return ds


def _days(s) -> float | None:
    d = parse_iso(s) if isinstance(s, str) else s
    return d.timestamp() / 86400 if d else None


def _fill_top_places(places: list, tn: str) -> list:
    """Места 1–4 без команд (HLTV запомнили до финала) — по нашей сетке: гранд-финал → 1/2, матч за 3-е → 3/4."""
    if not any(p.get("count") and not p.get("teams") for p in places):
        return places
    got = {}
    for f in (OUT / "results").glob("*.json"):
        r = load_json(f, {}) or {}
        if r.get("tournament") != tn:
            continue
        for m in r.get("matches") or []:
            tm, w = m.get("teams") or [], m.get("winner")
            if len(tm) != 2 or w not in (0, 1):
                continue
            rn = f"{m.get('stage') or ''} {m.get('round') or ''}"
            if re.search(r"(?i)гранд|grand", rn):
                got["1st"], got["2nd"] = tm[w].get("name"), tm[1 - w].get("name")
            elif re.search(r"(?i)3rd|3-е|третье", rn):
                got["3rd"], got["4th"] = tm[w].get("name"), tm[1 - w].get("name")
    out = []
    for p in places:
        n = got.get(p.get("place"))
        out.append({**p, "teams": [n], "team": n} if n and not p.get("teams") and p.get("count") == 1 else p)
    return out


def _tprize(T: dict) -> float:
    for k in ("teams_prize", "prize", "prize_pool"):
        try:
            v = float(str(T.get(k) or 0).replace(",", "").replace("$", ""))
        except ValueError:
            v = 0.0
        if v > 0:
            return v
    return 0.0


VRS_WARM_TOP = int(os.environ.get("VRS_WARM_TOP", "150"))
# Стадии мейджора у Valve — отдельные «события» со своим весом: в данных снимка 02.11 у IEM Cologne Major 2026
# Stage 1 (2–5 июня) вес 0.624, Stage 2 (6–9 июня) 0.809, Stage 3 и плей-офф 1.0. Гарантированных призовых
# в Stage 1/2 нет (24.11: мы давали $20k за 9–16 место — прогноз Stage 1 был вдвое выше HLTV: CW +77 против +30).
MAJOR_STAGE_EW = {1: 0.2, 2: 0.26}  # 26.11: по 12 прогнозам HLTV Round 4 Stage 1 — 0.3 давал +8% к победам (ошибка 1.5 → 0.4), Stage 2 — пропорционально  # 24.11 подбор по прогнозам HLTV на 8 матчей Stage 1 (было 0.624/0.809 из снимка Cologne): ошибка побед 3.3 → 1.1 очка; Stage 2 — в той же пропорции, не сверено


def major_stage(tn: str, stage_text: str | None) -> int | None:
    if not re.search(r"(?i)major", tn or ""):
        return None
    m = re.search(r"(?i)(?:stage|стадия)\s*(\d)", stage_text or "")
    return int(m.group(1)) if m else None


def vrs_live():
    """«Живой» рейтинг, как на HLTV: снимок Valve + матчи после него (итоги турниров, история bo3, форма команд)
    + гарантированные призовые идущих турниров (выбывшим — их место, остальным сыгравшим — худшее незанятое)."""
    # 24.11: расхождение с HLTV выросло до ~16 (BIG −52, Luminosity −51, Sangal −42): после снимка у команд вне наших
    # турниров не было новых матчей — старые победы «стареют», а новых нет. Добираем историю bo3 у всей таблицы (топ-150),
    # раз за запуск (bo3 не блокирует, ~1 запрос на команду).
    if not _vrs_live.get("warm") and not FAST:
        _vrs_live["warm"] = True
        n0 = len(_bo3_hist)
        try:
            for r in vrs_table_raw()[:VRS_WARM_TOP]:
                bid = team_by_name(r["name"])
                if bid and bid not in _bo3_hist:
                    bo3_history(bid, pages=1)
        except Exception as e:
            warn(f"VRS: история команд таблицы: {e!r}")
        print(f"VRS: история bo3 добрана у {len(_bo3_hist) - n0} команд таблицы")
    sig = len(_bo3_hist)
    if _vrs_live.get("sig") == sig:
        return _vrs_live.get("L")
    ds = vrs_dataset()
    if not ds:
        return None
    L = VM.Live(ds)
    played: dict = {}
    last: dict = {}
    mstage: dict = {}  # (турнир, команда) → дальняя стадия мейджора, до которой дошла
    side_t: dict = {}  # турниры bo3 вне нашего списка, доигранные после снимка: slug → {T, ids, t}
    for f in sorted((OUT / "results").glob("*.json")):
        r = load_json(f, {}) or {}
        tn = r.get("tournament") or ""
        ex = (hltv_cache.get("event3:" + tn) or {}).get("data") or {}
        pool = ex.get("prize") or 0
        for m in r.get("matches") or []:
            t = _days(m.get("date"))
            tm = m.get("teams") or []
            if t is None or m.get("winner") is None or len(tm) != 2:
                continue
            last[tn] = max(last.get(tn, 0), t)
            ew = VM.curve(min(pool, 1e6) / 1e6) if pool else 1.0
            ms = major_stage(tn, m.get("stage"))
            if ms in MAJOR_STAGE_EW:
                ew = MAJOR_STAGE_EW[ms]
            L.add_match(t, tm[0].get("name"), tm[1].get("name"), m["winner"] == 0, ew, True)
            for x in tm:
                played.setdefault(tn, set()).add(L.key(x.get("name")))
                if ms:
                    k_ = (tn, L.key(x.get("name")))
                    mstage[k_] = max(mstage.get(k_, 0), ms)
    # 24.11 (разбор HLTV по составляющим): у BIG «победы на LAN» 382 против наших 311, у Luminosity 404/354 — Stake Ranked
    # (оффлайн, тир-a) мы считали онлайном. Оффлайн/онлайн — из инфобокса Liquipedia (|type=Offline), иначе: тир-s — LAN.
    recent_t = {}
    for hist in list(_bo3_hist.values()):
        for m in hist:
            t = _days(m.get("start_date"))
            nm_ = (m.get("tournament") or {}).get("name")
            if t is not None and nm_ and t >= ds["end"] - VRS_FORM_DAYS:
                recent_t[nm_] = max(recent_t.get(nm_, 0), t)
    for nm_ in sorted(recent_t, key=lambda x: -recent_t[x]):
        if "lan" not in (lp_prize_cache.get(nm_) or {}) and not re.search(r"(?i)qualifier|open qual", nm_):
            try:
                lp_prize_slots(nm_)
            except Exception as e:
                warn(f"VRS: Liquipedia {nm_}: {e!r}")
    def is_lan(T_, s_):
        v = (lp_prize_cache.get(T_.get("name") or "") or {}).get("lan")
        if v is not None:
            return v
        return s_ and not re.search(r"(?i)qualifier", T_.get("name") or "")
    for hist in list(_bo3_hist.values()):
        for m in hist:
            t, w = _days(m.get("start_date")), m.get("winner_team_id")
            a, b = (m.get("team1") or {}).get("name"), (m.get("team2") or {}).get("name")
            if t is None or not w or not a or not b or t < ds["end"] - VRS_FORM_DAYS:
                continue
            T_ = m.get("tournament") or {}
            s_ = (T_.get("tier") or m.get("tier") or "").lower() == "s"
            P_ = _tprize(T_)  # вес турнира у Valve — от призового фонда (как в данных снимка: $25k → 0.38, $100k → 0.5)
            L.add_match(t, a, b, w == m.get("team1_id"), VM.curve(min(P_, 1e6) / 1e6) if P_ else (1.0 if s_ else 0.5), is_lan(T_, s_))
            if t > ds["end"] and T_.get("slug") and T_.get("status") == "finished" and _tprize(T_) > 0:
                x_ = side_t.setdefault(T_["slug"], {"T": T_, "ids": {}, "t": 0})
                x_["ids"][str(m.get("team1_id"))], x_["ids"][str(m.get("team2_id"))] = a, b
                x_["t"] = max(x_["t"], t)
    # 24.11: призовые турниров вне нашего списка (Stake Ranked $100k: BIG, Luminosity, Sangal…) — без них у тир-2
    # «предложенная награда» таяла, и очки были ниже HLTV на 25–47. Места 1–4 — по сетке bo3, доли — типичные
    # (40/20/10/10 %, остальным участникам поровну 20 %): точных сумм по местам у bo3 нет.
    for slug, x_ in side_t.items():
        nm = x_["T"].get("name") or ""
        if nm in played or any(tour_same(nm, tour_norm(p_)) for p_ in played):
            continue
        try:
            pl = bo3_tour_places(slug, any_tier=True)  # и тир-b (RUSH, CCT, NODWIN — у Valve их призовые тоже идут)
        except Exception as e:
            warn(f"VRS: места {slug}: {e!r}")
            continue
        if not pl:
            continue
        P = _tprize(x_["T"])
        rest = [i for i in x_["ids"] if i not in pl]
        try:
            sl = lp_prize_slots(nm)  # суммы по местам с Liquipedia; нет — типичные доли
        except Exception as e:
            warn(f"VRS: призовые Liquipedia {nm}: {e!r}")
            sl = []
        if len(sl) >= 4:
            by = {"1st": sl[0], "2nd": sl[1], "3rd": sl[2], "4th": sl[3], "3-4th": (sl[2] + sl[3]) / 2}
            other = sum(sl[4:]) / max(len(rest), 1) if rest else 0
        else:
            by = {k: P * v for k, v in {"1st": .40, "2nd": .20, "3rd": .10, "3-4th": .10, "4th": .10}.items()}
            other = P * .20 / len(rest) if rest else 0
        for i, n in x_["ids"].items():
            usd = by.get(pl.get(i), 0) if i in pl else other
            if usd > 0:
                L.add_prize(n, usd, math.floor(x_["t"]))
    for f in (OUT / "team").glob("*.json"):
        tj = load_json(f, {}) or {}
        for x in tj.get("form") or []:
            t = _days(x.get("date"))
            if t is not None and t >= ds["end"] - VRS_FORM_DAYS and x.get("won") is not None and tj.get("name"):
                s_ = (x.get("tier") or "").lower() == "s"
                L.add_match(t, tj["name"], x.get("opponent_name"), x["won"], 1.0 if s_ else 0.5, s_)
    now = math.floor(_days(NOW))  # HLTV считает «на сегодня» (полночь UTC): сверено 11.11, ср. ошибка 4.6 → 3.7
    for tn, keys in played.items():
        if last.get(tn, 0) <= ds["end"]:
            continue  # турнир доигран до снимка — его призовые уже у Valve
        places = ((hltv_cache.get("event3:" + tn) or {}).get("data") or {}).get("places")
        if not places:
            continue
        places = _fill_top_places(places, tn)
        done = set()
        for p in places:
            usd = float(p.get("prize") or 0) + float(p.get("club") or 0)
            for n in p.get("teams") or ([p["team"]] if p.get("team") else []):
                L.add_prize(n, usd, now)
                done.add(L.key(n))
        g = VM.worst_open(places)
        for k in keys - done:
            if not k.startswith("~") and mstage.get((tn, k), 3) >= 3:  # в Stage 1/2 мейджора призовых ещё нет
                L.prizes.setdefault(k, []).append((now, g))
    L.played = played
    L.base = L.compute(now)["rating"]
    if not _vrs_live:  # контроль раз за запуск: насколько «живой» пересчёт совпадает с очками HLTV
        try:
            d = [abs(L.base[k] - r["points"]) for r in vrs_table_raw()[:40]
                 for k in [L.key(r["name"])] if k in L.base]
            if d:
                print(f"VRS: живой пересчёт против HLTV, топ-40 — ср. расхождение {sum(d) / len(d):.1f}, макс {max(d):.0f} (команд {len(d)})")
        except Exception as e:
            warn(f"VRS контроль: {e!r}")
    _vrs_live.update(sig=sig, L=L)
    return L


PLAYOFF_RX = re.compile(r"(?i)quarter|semi|final|playoff|1/4|1/2|bracket")


_vrs_base_day: dict = {}
_vrs_calib: dict = {}
VRS_CALIB_N = 8  # последних матчей того же вида (стадия мейджора / прочее)


def vrs_calib(kind: str, tkey: str | None = None) -> tuple[float, float]:
    """Поправка прогноза «Победа/Поражение» по журналу: во сколько раз настоящее изменение очков (живой рейтинг HLTV)
    отличалось от нашего сырого прогноза — отдельно у победителя и проигравшего. Сначала по виду матча (стадия мейджора /
    прочее; Stage 2 без своих данных берёт Stage 1), потом — под конкретный турнир (`tkey`), с опорой на поправку вида.
    Последние VRS_CALIB_N матчей; априори — «один матч совпал с опорой» (после 1–2 матчей поправка почти полная).
    Выбросы (знак не тот, расхождение больше чем в 2.5 раза) не считаются."""
    if not _vrs_calib:
        if not vrs_log:
            vrs_log.update((load_json(VRS_LOG_F, {}) or {}).get("entries") or {})
        es_all = [e for e in sorted(vrs_log.values(), key=lambda e: e.get("begin") or "")
                  if e.get("kind") and e.get("raw") and e.get("act") and e.get("w") in (0, 1)]

        def fit(es, base):
            out = []
            for side in (0, 1):  # 0 — победитель, 1 — проигравший
                sa = sp = n = 0
                for e in es[-VRS_CALIB_N:]:
                    w = e["w"]
                    i = w if side == 0 else 1 - w
                    p, a = e["raw"][w][i], e["act"][i][1]
                    if abs(p) < 3 or p * a <= 0 or not 0.4 <= a / p <= 2.5:
                        continue
                    sa, sp, n = sa + a * p, sp + p * p, n + 1
                c = (sa + base[side] * sp / n) / (sp + sp / n) if n else base[side]
                out.append((round(min(1.6, max(0.6, c)), 3), n))
            return out

        by: dict = {}
        for e in es_all:
            by.setdefault(e["kind"], []).append(e)
        for k, es in sorted(by.items()):  # m1 раньше m2 — m2 опирается на m1
            base = (1.0, 1.0)
            if k == "m2" and "m1" in _vrs_calib:
                base = tuple(x[0] for x in _vrs_calib["m1"])
            _vrs_calib[k] = out = fit(es, base)
            print(f"VRS: поправка «{k}» — победитель ×{out[0][0]} ({out[0][1]} матч.), проигравший ×{out[1][0]} ({out[1][1]} матч.)")
        byt: dict = {}
        for e in es_all:
            if e.get("tkey"):
                byt.setdefault(e["tkey"], []).append(e)
        for k, es in byt.items():
            kd = es[-1]["kind"]
            base = tuple(x[0] for x in _vrs_calib.get(kd) or _vrs_calib.get("m1" if kd == "m2" else "") or [(1.0, 0), (1.0, 0)])
            _vrs_calib["t:" + k] = out = fit(es, base)
            print(f"VRS: поправка турнира «{k}» — победитель ×{out[0][0]}, проигравший ×{out[1][0]} ({out[0][1]}/{out[1][1]} матч.)")
        _vrs_calib.setdefault("_", True)
    c = (_vrs_calib.get("t:" + tkey) if tkey else None) or _vrs_calib.get(kind)
    if not c and kind == "m2":
        c = _vrs_calib.get("m1")
    return (c[0][0], c[1][0]) if c else (1.0, 1.0)


def vrs_outcomes_live(a: dict, b: dict, table: list[dict], brief: dict, lan: bool = True) -> dict | None:
    """Прогноз «как на HLTV»: полный пересчёт модели Valve с добавленным матчем (сверено 06.11 с 6 образцами HLTV:
    из 24 чисел 20 совпали, 4 — ±1). Меняются сид обеих (баунти, сеть, LAN, гарантированные призовые), личные
    встречи всей истории и растяжка шкалы — поэтому проигравший бывает в плюсе, а победитель в минусе."""
    L = vrs_live()
    if not L:
        return None
    if L.key(a["name"]).startswith("~") or L.key(b["name"]).startswith("~"):
        return None
    tn = brief.get("tournament") or ""
    ex = (hltv_cache.get("event3:" + tn) or {}).get("data") or {}
    pool = ex.get("prize") or prize_usd((brief.get("serie") or {}).get("prize"))
    ew = VM.curve(min(max(pool, 1.0), 1e6) / 1e6) if pool else 0.5
    places = ex.get("places")
    both, win = (0.0, 0.0), (0.0, 0.0)
    ms = major_stage(tn, brief.get("stage"))
    if ms in MAJOR_STAGE_EW:
        ew, places = MAJOR_STAGE_EW[ms], None  # Stage 1/2 мейджора: свой вес, без гарантированных призовых
    if places:
        g = VM.worst_open(places)
        pl = L.played.get(tn) or set()
        both = tuple(0.0 if L.key(x["name"]) in pl else g for x in (a, b))  # «минимум призовых — после первого матча»
        if PLAYOFF_RX.search((brief.get("stage") or "") + " " + (brief.get("name") or "")):
            wp = max(0.0, VM.playoff_win_prize(places, (brief.get("stage") or "") + " " + (brief.get("name") or "")) - g)
            win = (wp, wp)
    # 24.11: как HLTV — на день матча и относительно рейтинга того же дня (старые результаты за ночь чуть «стареют»):
    # по 8 матчам Stage 1 ошибка поражений 1.6 → 0.6 очка
    day = max(math.floor(_days(NOW)), math.floor(_days(brief.get("begin_at")) or _days(NOW)))
    if day not in _vrs_base_day:
        _vrs_base_day[day] = L.base if day == math.floor(_days(NOW)) else L.compute(day)["rating"]
    f = L.forecast(a["name"], b["name"], day, ew=ew, lan=lan, win_prize=win, both_prize=both, base=_vrs_base_day[day])
    if not f:
        return None
    # Места — по всей пересчитанной таблице, как у HLTV: матч сдвигает очки и других команд (Vitality при победе FURIA
    # над BetBoom теряет очки, FURIA выходит на №2). Разница очков ±1 к HLTV неустранима: дробной части их очков нет.
    keys = [L.key(r["name"]) for r in table]
    kind = f"m{ms}" if ms in MAJOR_STAGE_EW else "x"
    tkey = tn + (f"|{kind}" if ms else "")
    cw, cl = vrs_calib(kind, tkey)  # 26.11 (владелец): подстройка по своим же итогам — «за пару матчей выравнивается»
    res = {"kind": kind, "tkey": tkey, "raw": [], "k": [cw, cl]}
    for win_i, lab in ((0, "a_win"), (1, "b_win")):
        sh = f[lab + "_all"]
        res["raw"].append([round(f[lab][0], 1), round(f[lab][1], 1)])
        kA, kB = (cw, cl) if win_i == 0 else (cl, cw)
        dA, dB = round(f[lab][0] * kA), round(f[lab][1] * kB)
        pa, pb = a["points"] + dA, b["points"] + dB
        others = [r["points"] + round(sh.get(k, 0.0)) for k, r in zip(keys, table) if r["name"] not in (a["name"], b["name"])]
        ra = 1 + sum(1 for p in others + [pb] if p > pa)
        rb = 1 + sum(1 for p in others + [pa] if p > pb)
        res["win" + str(win_i)] = [{"delta": dA, "points": pa, "rank": ra}, {"delta": dB, "points": pb, "rank": rb}]
    res["model"] = "valve2"
    return res


def vrs_outcomes(a: dict, b: dict, table: list[dict]) -> dict:
    """Оценка: сколько очков VRS и какое место будет у команд при победе каждой (только поправка за личную встречу)."""
    ea = 1 / (1 + 10 ** ((b["points"] - a["points"]) / 400))
    res = {}
    for win in (0, 1):
        da = round(VRS_K * ((1 if win == 0 else 0) - ea))
        db = -da
        pa, pb = a["points"] + da, b["points"] + db
        others = [r["points"] for r in table if r["name"] not in (a["name"], b["name"])]
        ra = 1 + sum(1 for p in others + [pb] if p > pa)
        rb = 1 + sum(1 for p in others + [pa] if p > pb)
        res["win" + str(win)] = [{"delta": da, "points": pa, "rank": ra}, {"delta": db, "points": pb, "rank": rb}]
    return res


PLACE_TOP = re.compile(r"^(1st|2nd|3rd|3-4th)$")


def team_achievements(hltv_team: dict) -> list[dict]:
    """LAN-достижения команды на HLTV из кэша прошлых сборов: [{'place','event','event_id'}] — от свежих к старым."""
    # на страницах команд HLTV чаще всего и отказывал (05.11 — NAVI, PARIVISION, FURIA, BetBoom). Решение владельца 06.11:
    # HLTV — только MVP, путёвки и рейтинг. Новых запросов к /team/ нет; что уже было в кэше — используем
    c = hltv_cache.get(f"ach:{hltv_team['id']}")
    res = (c or {}).get("data") or []
    for k, v in ((hltv_cache.get(f"tpl:{hltv_team['id']}") or {}).get("data") or {}).items():
        hltv_player_ids.setdefault(k, v)
    return res


BO3_PLACES_F = CACHE / "bo3_places.json"
bo3_places_cache: dict = load_json(BO3_PLACES_F, {})  # slug турнира bo3 → {"t", "places": {id команды: место}}; доигранные — навсегда
BO3_PLACES_NEW = [0]
BO3_PLACES_NEW_LIMIT = 300  # новых турниров за сбор (bo3 не блокирует)


def bo3_tour_places(slug: str, any_tier: bool = False) -> dict:
    """Места 1–4 доигранного турнира bo3.gg по сетке: финал — 1-е и 2-е; матч за 3-е — 3-е;
    иначе проигравшие финалистам в их предыдущем матче: один и тот же (двойная сетка) — 3-е, двое — 3–4-е."""
    c = bo3_places_cache.get(slug)
    ok = lambda c: any_tier or not c.get("tier") or c["tier"] in TIERS  # тир-b — только для VRS, не в трофеи
    if c and (c.get("done") or (NOW - (parse_iso(c.get("t")) or NOW)) < timedelta(hours=12)) and ("tier" in c or not any_tier or c.get("places")):
        return (c.get("places") or {}) if ok(c) else {}
    if BO3_PLACES_NEW[0] >= BO3_PLACES_NEW_LIMIT:
        return ((c or {}).get("places") or {}) if c and ok(c) else {}
    BO3_PLACES_NEW[0] += 1
    T = bo3(f"/tournaments/{slug}")
    tier = str(T.get("tier") or "").lower()
    done = T.get("status") == "finished"
    places: dict = {}
    if done and (any_tier or not tier or tier in TIERS):
        ms, third = [], []
        for st in T.get("stages") or []:
            for rd in st.get("rounds") or []:
                is3 = bool(re.search(r"3rd|third|3-е|bronze", rd.get("name") or "", re.I))
                for m in rd.get("matches") or []:
                    if m.get("status") == "finished" and m.get("winner_team_id") and m.get("team1_id") and m.get("team2_id"):
                        (third if is3 else ms).append(m)
        ms.sort(key=lambda m: m.get("start_date") or "")
        if ms:
            gf = ms[-1]
            w = gf["winner_team_id"]
            l = gf["team2_id"] if w == gf["team1_id"] else gf["team1_id"]
            places[str(w)], places[str(l)] = "1st", "2nd"
            if third:
                m3 = third[-1]
                w3 = m3["winner_team_id"]
                places.setdefault(str(w3), "3rd")
            else:
                semi = set()
                for fin in (w, l):  # предыдущий матч финалиста — кому он проиграл
                    prev = [m for m in ms[:-1] if fin in (m["team1_id"], m["team2_id"]) and m["winner_team_id"] == fin]
                    if prev:
                        p = prev[-1]
                        semi.add(p["team2_id"] if p["team1_id"] == fin else p["team1_id"])
                semi -= {w, l}
                for tid in semi:
                    places.setdefault(str(tid), "3rd" if len(semi) == 1 else "3-4th")
    bo3_places_cache[slug] = {"t": iso(NOW), "done": done, "places": places, "tier": tier}
    if not (any_tier or not tier or tier in TIERS):
        return {}
    return places


def bo3_prize_places(bid: int | None, hist: list[dict]) -> list[dict]:
    """Места 1–4 команды в этом году по сеткам bo3.gg (турниры — из её истории матчей)."""
    if not bid:
        return []
    since = iso(datetime(NOW.year, 1, 1, tzinfo=timezone.utc))
    tours: dict = {}
    for m in hist:
        if (m.get("start_date") or "") < since:
            continue
        tr = m.get("tournament") or {}
        if tr.get("slug") and tr["slug"] not in tours:
            tours[tr["slug"]] = (tr.get("name") or "", m.get("start_date"))
    out = []
    for slug, (name, date) in tours.items():
        try:
            pl = bo3_tour_places(slug).get(str(bid))
        except Exception as e:
            warn(f"bo3 места {slug}: {e!r}")
            continue
        if pl and name and not QUAL_RX.search(name):  # отборочные (Closed Qualifier) — не трофей
            out.append({"place": pl, "event": name, "date": date})
    return out


QUAL_RX = re.compile(r"(?i)qualif|квалиф|\bqual\b|\bstage\s*\d|стади[яи]\s*\d|play-?in")  # отборочные и отдельные стадии турнира (IEM Kraków Stage 1 — не трофей)


def hltv_twin(h: dict, future: list[dict]) -> dict | None:
    """Будущий турнир bo3/PandaScore, который на HLTV назван иначе: та же серия (`tour_brand`), тот же год в названии,
    начало в пределах 45 дней (Bounty Winter и Bounty Summer одного года так не спутать) или то же название."""
    hb, hy = tour_brand(h["name"]), set(re.findall(r"20\d\d", h["name"]))
    hd = parse_iso(h.get("begin"))
    best = None
    for t in future:
        if str(t.get("id", "")).startswith("hltv-") or t.get("finished"):
            continue
        if tour_same(h["name"], tour_norm(t["name"])) or tour_same(t["name"], tour_norm(h["name"])):
            return t
        if not hb or tour_brand(t["name"]) != hb or set(re.findall(r"20\d\d", t["name"])) != hy:
            continue
        td = parse_iso(t.get("begin"))
        if hd and td and abs((hd - td).days) <= 45:
            if best is None or abs((hd - td).days) < abs((hd - parse_iso(best["begin"])).days):
                best = t
    return best


def tour_brand(ev: str) -> str:
    """«BLAST Rivals Spring 2026» и «BLAST Rivals 2026 Season 1» → «blastrivals»: серия турнира без года/сезона."""
    t = re.sub(r"(?i)\b(20\d\d|season|s\d+|spring|summer|fall|autumn|winter|finals?|\d+)\b", " ", ev or "")
    return norm(t)


def prize_places(hltv_team: dict | None, hist: list[dict], days: int = 92, bid: int | None = None) -> list[dict]:
    """Призовые места (1–4) этого года: сначала по сеткам bo3.gg, к ним — места с HLTV, которых у bo3 нет."""
    try:
        out = bo3_prize_places(bid, hist)
    except Exception as e:
        warn(f"bo3 призовые: {e!r}")
        out = []
    try:
        extra = prize_places_hltv(hltv_team, hist)
    except Exception as e:
        warn(f"HLTV призовые: {e!r}")
        extra = []
    same = lambda a, x: tour_same(a["event"], tour_norm(x["event"])) or tour_same(x["event"], tour_norm(a["event"]))
    used = {i for i, x in enumerate(out) for a in extra if same(a, x)}
    for a in extra:
        if QUAL_RX.search(a["event"]) or any(same(a, x) for x in out):
            continue
        # тот же турнир под другим названием (у HLTV «2026 Season 1», у bo3 «Spring 2026»): та же серия, год и место —
        # каждое место bo3 «закрывает» не больше одного такого (06.11: задвоенные BLAST Rivals и BLAST Bounty)
        ya = (re.findall(r"20\d\d", a["event"]) or [""])[-1]
        j = next((i for i, x in enumerate(out) if i not in used and x["place"] == a["place"] and tour_brand(x["event"]) == tour_brand(a["event"])
                  and ya in x["event"] + (x.get("date") or "")[:4]), None)
        if j is not None:
            used.add(j)
            continue
        out.append(a)
    out.sort(key=lambda x: x.get("date") or "", reverse=True)
    return out


def prize_places_hltv(hltv_team: dict | None, hist: list[dict]) -> list[dict]:
    """Места 1–4 с HLTV (страница команды): даты — из истории матчей bo3."""
    if not hltv_team:
        return []
    ach = team_achievements(hltv_team)
    if not ach:
        return []
    since = iso(datetime(NOW.year, 1, 1, tzinfo=timezone.utc))  # с 1 января текущего года
    tours: dict = {}
    for m in hist:
        if (m.get("start_date") or "") < since:
            continue
        n = tour_name(m)
        if n and n not in tours:
            tours[n] = m.get("start_date")
    out = []
    for a in ach:
        if not PLACE_TOP.match(a["place"]):
            continue
        ya = re.findall(r"20\d\d", a["event"])
        hit = next((d for n, d in tours.items() if (tour_same(a["event"], tour_norm(n)) or tour_same(n, tour_norm(a["event"])))
                    and (not ya or not re.findall(r"20\d\d", n) or ya[-1] == re.findall(r"20\d\d", n)[-1])), None)
        if hit:
            out.append({"place": a["place"], "event": a["event"], "date": hit})
        elif ya and ya[-1] == str(NOW.year):  # турнира нет в истории bo3, но по названию он этого года — трофей всё равно засчитываем
            out.append({"place": a["place"], "event": a["event"], "date": f"{NOW.year}-01-01"})
    return out


# ---------------------------------------------------------------- имена по-русски с ударением

pron_cache: dict = load_json(PRON_CACHE_F, {})
PRON_SYSTEM = """Ты помогаешь русскоязычному спортивному комментатору правильно произносить имена киберспортсменов CS2.
Для каждого человека дай:
- "name_ru": имя и фамилию по-русски В ПОРЯДКЕ «Имя Фамилия» (сначала имя, потом фамилия, как во входных данных),
  в той форме, как их принято передавать по-русски для этой страны (украинские имена — в русской традиции: Андрей Городенский,
  Валерий Ваховский), БЕЗ знаков ударения;
- "nick_ru": как произносится ник по-русски кириллицей, ОБЯЗАТЕЛЬНО с одним ударением (m0NESY → мо́нэси, ZywOo → зы́ву,
  w0nderful → ва́ндерфул). Цифры читай как буквы, если так принято (b1t → би́т). Если ник — обычное английское слово, дай привычное произношение.
Ничего не выдумывай про людей, только произношение. Ответ строго JSON:
{"people": [{"nick": "<ник как во входе>", "nick_ru": "...", "name_ru": "..."}]}"""


PRON_CHECK_SYSTEM = """Ты — редактор русской записи иностранных имён для спортивного комментатора, который произносит их в эфире.
Тебе дают людей: ник, имя в оригинале, страну и текущую запись по-русски. Запись должна передавать, КАК ИМЯ ЗВУЧИТ
на родном языке этого человека (как его произносит он сам), а не газетную традицию. Примеры: бразилец João Horvath —
Жуан Орват (H не читается), Felipe Yuji — Фелипе Южи, Victor Andrade — Виктор Андради, Italo — Италу, Guilherme — Гильерме;
португалец Hélder Sancho — Элдер Саншу; испанец Martínez — Мартинес; поляк Pietruszewski — Петрушевски (не «-ский»),
Kuśmierz — Кусьмеж; словак Čerňanský — Чернянски; украинец Dmytro — Дмитро, Mykyta — Микита, Mykhailo — Михайло;
швед Ångström — Онгстрём, Holtäng — Хольтенг; датчанин Storgaard — Сторгор; монгольские имена — обычными
русскими буквами, без «ү» и «ө» (Бямбасурэн). Порядок «Имя Фамилия» не меняй, ударения не ставь.
Верни ТОЛЬКО тех, у кого запись неверна, с исправленной записью.
Ответ строго JSON: {"fix": [{"nick": "<ник как во входе>", "name_ru": "<исправленная запись>"}]}. Если всё верно — {"fix": []}."""
_pron_recheck: dict = {}
PRON_CHK_V = 3  # 27.11: 2 — повтор после потери кэша; 3 — владелец: «как звучит в оригинале», а не газетная традиция


def pron_checked(ent) -> bool:
    c = (ent or {}).get("chk")
    return isinstance(c, int) and c >= PRON_CHK_V


PRON_CHECK_RUN = 600  # имён на проверку за полный сбор (пачками по 40, Gemini; всего ~480)


def pron_recheck() -> None:
    """Владелец 26.11 («Гиларме» вместо «Гильерме»): все русские имена из кэша один раз проверяет Gemini; исправленное
    пишется в кэш (навсегда, флаг chk) и сразу в карточки и страницы команд."""
    if not gem_ok():
        print("Проверка русских имён: Gemini недоступен")
        return
    # все люди с русским именем из карточек и страниц команд (не только те, кого сбор прогнал через add_pronunciation —
    # 26.11 список был пуст, проверка не шла: XANTARES «Исмаилкан» вместо «Исмаилджан»)
    def scan(x):
        if isinstance(x, dict):
            if isinstance(x.get("nick"), str) and x.get("name_ru"):
                full = " ".join(v for v in (x.get("first_name"), x.get("last_name")) if v) or x.get("name") or ""
                key = norm(x["nick"]) + "|" + norm(full)
                ent = pron_cache.get(key)
                if full and ent and ent.get("name_ru") and not pron_checked(ent):
                    _pron_recheck.setdefault(key, {"nick": x["nick"], "full": full, "cc": x.get("nationality") or x.get("flag"), "ru": ent["name_ru"]})
            for vv in x.values():
                if isinstance(vv, (dict, list)):
                    scan(vv)
        elif isinstance(x, list):
            for vv in x:
                scan(vv)
    for f in list((OUT / "team").glob("*.json")) + list((OUT / "match").glob("*.json")):
        scan(load_json(f, None))
    if not _pron_recheck:
        print("Проверка русских имён: проверять нечего")
        return
    items = [(k, v) for k, v in _pron_recheck.items() if not pron_checked(pron_cache.get(k))][:PRON_CHECK_RUN]
    if not items:
        return
    fixed = {}
    for i in range(0, len(items), 40):
        part = items[i:i + 40]
        lines = "\n".join(f"- ник: {v['nick']}; имя: {v['full']}; страна: {v['cc'] or '?'}; сейчас: {v['ru']}" for _, v in part)
        try:
            res = parse_json_loose(gemini_call(PRON_CHECK_SYSTEM, [{"text": lines}], 1500))
        except Exception as e:
            warn(f"Проверка имён: {e!r}")
            break
        if res is None:
            break
        got = {norm(x.get("nick")): (x.get("name_ru") or "").strip() for x in (res or {}).get("fix") or [] if isinstance(x, dict)}
        for key, v in part:
            new = got.get(norm(v["nick"]))
            ent = pron_cache.get(key) or {}
            if new and re.search(r"[үөіїєґәңһұқғ]", new.lower()):
                new = None  # 27.11: «Бямбасүрэн» — не русские буквы, такое исправление не берём
            if new and new != v["ru"].replace("\u0301", "") and len(new.split()) == len(v["ru"].split()):
                ent["name_ru"] = new
                fixed[norm(v["nick"])] = (v["ru"], new)
            ent["chk"] = PRON_CHK_V
            pron_cache[key] = ent
    if fixed:
        def walk(x):
            if isinstance(x, dict):
                k = norm(x.get("nick")) if isinstance(x.get("nick"), str) else ""
                if k in fixed and x.get("name_ru") == fixed[k][0]:
                    x["name_ru"] = fixed[k][1]
                for vv in x.values():
                    if isinstance(vv, (dict, list)):
                        walk(vv)
            elif isinstance(x, list):
                for vv in x:
                    walk(vv)
        for f in list((OUT / "team").glob("*.json")) + list((OUT / "match").glob("*.json")):
            d = load_json(f, None)
            if d is not None:
                b = json.dumps(d, ensure_ascii=False)
                walk(d)
                if json.dumps(d, ensure_ascii=False) != b:
                    save_json(f, d)
    save_json(PRON_CACHE_F, pron_cache)
    print(f"Проверка русских имён (Gemini): проверено {len(items)}, исправлено {len(fixed)}" + (": " + ", ".join(f"{a} → {b}" for a, b in list(fixed.values())) if fixed else ""))


def add_pronunciation(people: list[dict]) -> None:
    """Дописывает nick_ru и name_ru (с ударениями). Одним запросом на команду, результат кэшируется навсегда."""
    todo = []
    for p in people:
        full = " ".join(x for x in (p.get("first_name"), p.get("last_name")) if x) or p.get("name") or ""
        key = norm(p.get("nick")) + "|" + norm(full)
        p["_pk"] = key
        if full and not (pron_cache.get(key) or {}).get("name_ru"):
            # 29.11: PandaScore пишет «Junjie Tang», Liquipedia — «Tang Junjie»: то же имя в другом порядке — берём готовое
            # (у EmiliaQAQ в карточке матча русского имени не было, на странице команды — было)
            toks = sorted(norm(w) for w in full.split())
            twin = next((v for k, v in pron_cache.items() if k != key and k.split("|")[0] == norm(p.get("nick")) and v.get("name_ru")
                         and sorted(norm(w) for w in re.findall(r"[^\s|]+", k.split("|", 1)[1])) == toks), None) if len(toks) > 1 else None
            if twin is None and len(toks) > 1:  # ключ без пробелов: «tangjunjie» — сравниваем склейку в обоих порядках
                cand = {"".join(toks), "".join(reversed([norm(w) for w in full.split()]))}
                twin = next((v for k, v in pron_cache.items() if k != key and k.split("|")[0] == norm(p.get("nick")) and v.get("name_ru")
                             and k.split("|", 1)[1] in cand), None)
            if twin:
                pron_cache[key] = {**(pron_cache.get(key) or {}), "nick_ru": (pron_cache.get(key) or {}).get("nick_ru") or twin.get("nick_ru"),
                                   "name_ru": twin["name_ru"], **({"chk": twin["chk"]} if twin.get("chk") else {})}
        if key in pron_cache:
            p.update(pron_cache[key])
            if pron_cache[key].get("name_ru") and not pron_checked(pron_cache[key]) and full:
                _pron_recheck.setdefault(key, {"nick": p.get("nick"), "full": full, "cc": p.get("nationality") or p.get("flag"), "ru": pron_cache[key]["name_ru"]})
        else:
            todo.append((p, full))
    if todo and (GIGA_KEY and not _giga["off"] or llm_ok()):
        def line(p, full):
            fn, ln = p.get("first_name"), p.get("last_name")
            who = f"имя: {fn}; фамилия: {ln}" if fn and ln else f"полное имя: {full or 'неизвестно'}"
            return f"- ник: {p.get('nick')}; {who}; страна: {p.get('nationality') or p.get('flag') or '?'}"
        lines = "\n".join(line(p, full) for p, full in todo)
        # имена — работа GigaChat Max (Gemini остаётся новостям); если GigaChat недоступен — запасной путь через Gemini
        pm = os.environ.get("GIGACHAT_PRON_MODEL", "GigaChat-2-Max")
        res = parse_json_loose(gigachat_call(PRON_SYSTEM, lines, 1200, model=pm)) or parse_json_loose(giga_chat(PRON_SYSTEM, lines, 1200, model=pm))
        got = {norm(x.get("nick")): x for x in (res or {}).get("people") or [] if isinstance(x, dict)}
        for p, full in todo:
            x = got.get(norm(p.get("nick")))
            if x:
                val = {"nick_ru": (x.get("nick_ru") or "").strip() or None, "name_ru": (x.get("name_ru") or "").strip() or None}
                if not full:
                    val["name_ru"] = None
                pron_cache[p["_pk"]] = val
                p.update(val)
    for p in people:
        p.pop("_pk", None)


# ---------------------------------------------------------------- Telegram-каналы

TG_CACHE_F = CACHE / "telegram_posts_v2.json"
tg_cache: dict = load_json(TG_CACHE_F, {})   # "канал/id" → обработанный пост (заголовок, текст с картинки)
TG_GIGA_LIMIT = int(os.environ.get("TG_GIGA_LIMIT", "80"))
_tg_giga = [0]


def tg_fetch_channel(ch: str) -> tuple[str, list[dict]]:
    """Посты публичного канала за NEWS_DAYS дней через веб-версию t.me/s/<канал>."""
    since = NOW - timedelta(days=NEWS_DAYS)
    posts: list[dict] = []
    title = ch
    before = None
    for _ in range(TG_PAGES):
        url = f"https://t.me/s/{ch}" + (f"?before={before}" if before else "")
        try:
            html = http_get(url, {"Accept": "text/html"}, timeout=25).decode("utf-8", "replace")
        except Exception as e:
            warn(f"Telegram @{ch}: {e!r}")
            break
        m = re.search(r'<meta property="og:title" content="([^"]+)"', html)
        if m:
            title = strip_html(m.group(1))
        blocks = html.split('class="tgme_widget_message_wrap')[1:]
        page = []
        for b in blocks:
            pm = re.search(r'data-post="([^"]+)/(\d+)"', b)
            tm = re.search(r'<time datetime="([^"]+)"', b)
            if not pm or not tm:
                continue
            body = tg_text_html(b)
            text = ""
            if body:
                body = re.sub(r"<(?:blockquote|/blockquote|/p|p)[^>]*>", "<br/>", body)
                text = re.sub(r"<br\s*/?>", " ZZBRZZ ", body)
                text = re.sub(r"\n{3,}", "\n\n", strip_html(text).replace(" ZZBRZZ ", "\n").replace("ZZBRZZ", "\n")).strip()
            photos = re.findall(r"tgme_widget_message_photo_wrap[^>]*background-image:url\('([^']+)'\)", b)
            vthumb = re.findall(r"tgme_widget_message_video_thumb[^>]*background-image:url\('([^']+)'\)", b)
            vsrc = re.search(r'<video[^>]+src="([^"]+)"', b)
            has_video = bool(vsrc or vthumb or "tgme_widget_message_video_player" in b)
            d = parse_iso(tm.group(1))
            page.append({"channel": ch, "id": int(pm.group(2)), "date": d, "text": text,
                         "photo": (photos or vthumb or [None])[0], "photos": photos[:6], "url": f"https://t.me/{ch}/{pm.group(2)}",
                         "video": _html.unescape(vsrc.group(1)) if vsrc else ("tg" if has_video else None)})
        if not page:
            break
        posts += page
        oldest = min(page, key=lambda x: x["id"])
        before = oldest["id"]
        if oldest["date"] and oldest["date"] < since:
            break
        time.sleep(1)
    posts = [p for p in posts if p["date"] and p["date"] >= since]
    return title, posts


def tg_text_html(b: str) -> str | None:
    """Весь текст поста: внутри бывают вложенные блоки (цитаты, эмодзи), поэтому ищем парный закрывающий тег."""
    # у поста-ответа сначала идёт цитата того, на что он отвечает (js-message_reply_text, короткая, с «…») — её пропускаем
    m = re.search(r'<div class="tgme_widget_message_text(?![^"]*reply)[^"]*"[^>]*>', b)
    if not m:
        return None
    depth, i = 1, m.end()
    for t in re.finditer(r"<(/?)div\b[^>]*>", b[i:]):
        depth += -1 if t.group(1) else 1
        if depth == 0:
            return b[i:i + t.start()]
    return b[i:]


def giga_upload(data: bytes, name: str = "image.jpg") -> str | None:
    import uuid
    boundary = "----csprep" + uuid.uuid4().hex
    body = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"purpose\"\r\n\r\ngeneral\r\n"
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"{name}\"\r\n"
            f"Content-Type: image/jpeg\r\n\r\n").encode() + data + f"\r\n--{boundary}--\r\n".encode()
    try:
        req = urllib.request.Request("https://gigachat.devices.sberbank.ru/api/v1/files", data=body, method="POST",
                                     headers={"Authorization": f"Bearer {giga_token()}",
                                              "Content-Type": f"multipart/form-data; boundary={boundary}"})
        with _urlopen(req, timeout=60, context=giga_ctx()) as r:
            return json.loads(r.read()).get("id")
    except Exception as e:
        warn(f"GigaChat загрузка картинки: {e!r}")
        return None


def giga_read_image(url: str) -> str | None:
    """Текст с картинки поста (новостные карточки) через GigaChat с распознаванием изображений."""
    if not llm_ok() or not (gem_ok() or giga_budget_ok("max")):
        return None
    try:
        img = http_get(url, {"Accept": "image/*"}, timeout=25)
    except Exception:
        return None
    if len(img) > 9_000_000:
        return None
    if gem_ok():
        import base64
        txt = gemini_call(None, [{"inline_data": {"mime_type": "image/jpeg", "data": base64.b64encode(img).decode()}},
                                 {"text": "Перепиши весь текст, который написан на картинке, без пояснений. Если текста нет — ответь одним словом: НЕТ."}],
                          600, json_mode=False)
        if txt:
            txt = txt.strip()
            return None if txt.upper().startswith("НЕТ") else txt
    if not GIGA_KEY or _giga["off"] or not giga_budget_ok("max"):
        return None
    fid = giga_upload(img)
    if not fid:
        return None
    body = json.dumps({"model": os.environ.get("GIGACHAT_VISION_MODEL", "GigaChat-2-Max"), "temperature": 0.1, "max_tokens": 500,
                       "messages": [{"role": "user", "attachments": [fid],
                                     "content": "Перепиши весь текст, который написан на картинке, без пояснений. "
                                                "Если текста нет — ответь одним словом: НЕТ."}]}).encode()
    try:
        req = urllib.request.Request("https://gigachat.devices.sberbank.ru/api/v1/chat/completions", data=body, method="POST",
                                     headers={"Authorization": f"Bearer {giga_token()}", "Content-Type": "application/json"})
        with _urlopen(req, timeout=90, context=giga_ctx()) as r:
            j = json.loads(r.read())
        stats["giga_vision"] = stats.get("giga_vision", 0) + 1
        giga_spend("max", (j.get("usage") or {}).get("total_tokens", 0))
        txt = j["choices"][0]["message"]["content"].strip()
        return None if txt.upper().startswith("НЕТ") else txt
    except Exception as e:
        warn(f"GigaChat картинка: {e!r}")
        return None


TG_SYSTEM = """Ты редактор новостей о Counter-Strike 2 для комментатора. Тебе дают пронумерованные посты из Telegram-каналов
(текст поста и, если был, текст с картинки после «[картинка]»). Для КАЖДОГО поста определи категорию — одно слово:
quote — цитата, высказывание, мнение игрока/тренера/персоны (о турнире, сопернике, игре)
interview — интервью
transfer — трансфер, замена, аренда, скамейка, уход, подписание контракта
rumor — слух, инсайд
conflict — конфликт, скандал, наказание, бан, штраф
record — рекорд или антирекорд, «впервые», «лучший/худший за год/в карьере», статистика со сравнением с историей
mvp — гонка за MVP турнира, лучшие игроки турнира по рейтингу
unique_play — по-настоящему уникальный момент: убийство ножом, гранатой, молотовом, зевсом, невероятная стрельба, исторический момент
feature — интересная особенность или забавный факт о человеке или команде (привычки, здоровье, быт)
result — итог матча или турнира, выход дальше, вылет, положение в группе, сетка
stats — обычная статистика игрока или команды после матча без сравнения с историей
highlight — обычный момент: клатч, мультикилл (тройка, квадро, эйс), «посмотрите момент», хайлайт, клип, реакция
schedule — расписание, анонс, превью, прогноз, опрос, «кто победит», напоминание о матче
ad — реклама, промо, скины, обмен скинов, кейсы, ставки, казино, розыгрыш
other — не про CS2 (другая игра) или мем без новости
Заголовок — по-русски до 100 символов, строго по посту, без добавлений. Ники и названия команд латиницей как в оригинале.
Если на картинке цитата с подписью — автор цитаты тот, кто подписан на картинке.
"tour" — турнир, о котором пост (например «PGL Masters Bucharest 2026»), если он назван или очевиден, иначе "".
Ответ строго JSON: {"items": [{"n": 1, "cat": "...", "title": "...", "tour": "..."}]}"""

TG_KEEP = {"quote", "interview", "transfer", "rumor", "conflict", "record", "mvp", "unique_play", "feature", "result"}
TG_CLASSIFY_LIMIT = int(os.environ.get("TG_CLASSIFY_LIMIT", "400"))  # постов на разбор нейросетью за запуск
TG_BATCH = 25  # постов в одном запросе (было 10)
AD = re.compile(r"промокод|реклама|#ad\b|erid|казино|casino|ставк\w*|букмекер|розыгрыш|giveaway|подпишись|cs\.? ?money|csmoney"
                r"|освежи\w* инвент|инвентар\w*|обмен\w* скин\w*|скин\w* (?:на|за) |кейс\w* (?:на|за|с) |фрибет\w*|freebet|бонус\w* (?:за|при|на)"
                r"|депозит\w*|по ссылке|переходи\w*|забирай\w*|скидк\w*|маркетплейс\w*|market\b", re.IGNORECASE)
MOMENT = re.compile(r"клатч\w*|clutch|\b1 ?(?:v|vs|на|в|x|х) ?[2-5]\b|квадр\w*|\bэйс\w*|\bace\b|мультикилл\w*|тройк\w*|\b[345]k\b|флик\w*|"
                    r"переворач\w+ раунд|лучш\w+ (?:карт|перфоманс|раунд)|худш\w+ карт|за карту|на карте|раунд\w*", re.IGNORECASE)
SERIES_RESULT = re.compile(r"плей-?офф|playoff|вылет\w*|покида\w+|выбыва\w+|финал\w*|сетк\w*|чемпион\w*|выигра\w+ (?:турнир|ivent|ивент)|"
                           r"трофе\w*|титул\w*|проход\w+|выход\w* в|вышл\w+|отбор\w*|квалиф\w*|мейджор\w*|major", re.IGNORECASE)
UNIQUE_PLAY = re.compile(r"\bнож\w*|knife|гранат\w*|молотов\w*|зевс\w*|\bzeus\b|тейзер\w*|через смок\w*|wallbang|ноускоп\w*|no-?scope"
                         r"|в прыжке|jump ?shot|впервые в истории|историческ\w+ момент", re.IGNORECASE)


def tg_process(post: dict) -> dict:
    """Текст с картинки (для коротких постов с карточкой). Категорию ставит tg_classify — пачками."""
    key = f"{post['channel']}/{post['id']}"
    info = tg_cache.get(key)
    if info is None:
        info = {"t": iso(NOW)}
        text = post["text"] or ""
        if post.get("photo") and len(text) < 60 and _tg_giga[0] < TG_GIGA_LIMIT and llm_ok():
            _tg_giga[0] += 1
            info["ocr"] = giga_read_image(post["photo"])
        tg_cache[key] = info
    info["title"] = orig_title(post["text"] or "", info.get("ocr") or "")  # заголовок — как в оригинале, без пересказа
    return info


def orig_title(text: str, ocr: str = "") -> str:
    """Первая строка поста (обычно это и есть заголовок канала); длинную режем по концу фразы."""
    for src in (text, ocr):
        line = next((x.strip() for x in (src or "").split("\n") if x.strip()), "")
        if not line:
            continue
        if len(line) <= 160:
            return line
        cut = re.split(r"(?<=[.!?…])\s+", line)
        out = ""
        for c in cut:
            if len(out) + len(c) > 160:
                break
            out = (out + " " + c).strip()
        return out or line[:157].rsplit(" ", 1)[0] + "…"
    return ""


def tg_classify(posts: list[dict]) -> None:
    """Категория, заголовок и турнир для новых постов — по TG_BATCH за запрос (свежие первыми; лимит Google — число запросов)."""
    todo = [p for p in sorted(posts, key=lambda p: p["date"], reverse=True)
            if tg_cache.get(f"{p['channel']}/{p['id']}", {}).get("v") != 3][:TG_CLASSIFY_LIMIT]
    for i in range(0, len(todo), TG_BATCH):
        if not llm_ok() or not (gem_ok() or giga_budget_ok("lite") or alt_ok()):
            return
        chunk = todo[i:i + TG_BATCH]
        lines = []
        for n, p in enumerate(chunk):
            info = tg_cache.get(f"{p['channel']}/{p['id']}") or {}
            body = re.sub(r"\s+", " ", p["text"] or "")[:600]
            if info.get("ocr"):
                body += " [картинка] " + re.sub(r"\s+", " ", info["ocr"])[:400]
            lines.append(f"{n + 1}. {body or '(пусто)'}")
        res = parse_json_loose(giga_chat(TG_SYSTEM, "\n".join(lines), 3000))
        for it in (res or {}).get("items") or []:
            try:
                n = int(it.get("n")) - 1
            except (TypeError, ValueError):
                continue
            if not 0 <= n < len(chunk):
                continue
            p = chunk[n]
            info = tg_cache.setdefault(f"{p['channel']}/{p['id']}", {"t": iso(NOW)})
            info["cat"] = str(it.get("cat") or "").strip().lower()
            if it.get("title"):
                info["ai_title"] = str(it["title"]).strip()[:140]  # только для склейки дублей, на сайте не показываем
            info["tour"] = str(it.get("tour") or "").strip() or None
            info["v"] = 3


_tg_all: list[dict] | None = None
_tg_titles: dict = {}
CURRENT_TOURS: list[str] = []   # турниры из нашего расписания — их итоги матчей оставляем


def tg_precheck(p: dict) -> bool:
    """Стоит ли спрашивать нейросеть про пост: заведомо лишнее отсекаем по словам (то же, что потом отсеет tg_keep)."""
    info = tg_cache.get(f"{p['channel']}/{p['id']}") or {}
    text = (p["text"] or "") + "\n" + (info.get("ocr") or "")
    if AD.search(text[:600]) or SPAM.search((p["text"] or "")[:200]):
        return False
    if is_stale_preview((p["text"] or "").split("\n", 1)[0], p["date"]):
        return False
    if OTHER_GAMES.search(text[:400]) and not CS_STRICT.search(text[:400]):
        return False  # пост про другую игру (Dota, Valorant…), CS не упомянут
    return True


def tg_keep(info: dict, p: dict) -> bool:
    # посты с большим видео оставляем (владелец 05.11): в приложении — обложка и кнопка «Смотреть видео в Telegram»
    text = (info.get("title") or "") + "\n" + (p["text"] or "") + "\n" + (info.get("ocr") or "")
    if AD.search(text[:600]) or SPAM.search(info.get("title") or "") or SPAM.search((p["text"] or "")[:200]):
        return False
    if is_stale_preview(info.get("title"), p["date"]) or is_stale_preview((p["text"] or "").split("\n", 1)[0], p["date"]):
        return False  # превью уже сыгранного матча
    if OTHER_GAMES.search(text[:400]) and not CS_STRICT.search(text[:400]):
        return False  # про другую игру (нейросеть такие посты уже не смотрит — tg_precheck)
    cat = info.get("cat") if info.get("v") == 3 else None
    if cat == "ad":
        cat = "feature"  # «реклама» по мнению нейросети без рекламных слов — не реклама (06.11: тренер BetBoom и кола zorte)
    if cat:
        if cat in ("highlight", "unique_play"):
            return bool(UNIQUE_PLAY.search(text[:400]))  # клатчи, эйсы, квадро — нет; нож, граната, зевс — да
        if cat not in TG_KEEP:
            return False
        rec = re.search(r"рекорд|антирекорд|впервые|худш\w+ (?:в|за) (?:карьер|истори|год)|лучш\w+ (?:в|за) (?:карьер|истори|год)|карьер\w*", text[:400], re.I)
        if MOMENT.search(text[:300]) and not rec and not UNIQUE_PLAY.search(text[:400]) and cat not in ("quote", "interview", "transfer", "rumor", "conflict"):
            return False  # «квадро», «клатч 1v3», «лучшая карта» под видом MVP или итога
        if cat in ("result", "mvp", "record") and is_live_noise(text) and not rec:
            return False  # счёт карты, «размочили счёт», «разгромили на Mirage» — ход матча
        if cat == "result":
            if not SERIES_RESULT.search(text[:400]):
                return False  # итог только серии/турнира: вышли в плей-офф, вылетели, финал
            tour = info.get("tour")
            if not tour:  # турнир не назван нейросетью — смотрим, какой упомянут в тексте
                ms = [m.group(0) for m in re.finditer(r"\b(?:PGL|IEM|BLAST|ESL|StarLadder|Esports World Cup|EWC|FISSURE|CCT|Thunderpick)\b[\w .:-]{0,30}", text[:500])]
                if ms and not any(any(tour_same(x, tour_norm(t)) or tour_same(t, tour_norm(x)) or
                                      any(w in t.lower() for w in re.findall(r"[a-z]{4,}", x.lower()) if w not in ("masters", "major", "league", "season", "world"))
                                      for t in CURRENT_TOURS) for x in ms):
                    return False
                return True
            return not tour or any(tour_same(tour, tour_norm(t)) or tour_same(t, tour_norm(tour)) for t in CURRENT_TOURS)
        return True
    # нейросеть ещё не разобрала — простые правила
    if info.get("news") is False:
        return False
    if UNIQUE_PLAY.search(text[:400]):
        return True
    return not is_live_noise(text) and not (MOMENT.search(text[:300]) and not HAS_SUBSTANCE.search(text[:300]))


def tg_posts() -> list[dict]:
    """Все посты новостных каналов за неделю, уже отобранные и с заголовками (один раз за запуск)."""
    global _tg_all
    if _tg_all is not None:
        return _tg_all
    raw = []
    for ch in TG_NEWS_CHANNELS:
        title, posts = tg_fetch_channel(ch)
        _tg_titles[ch] = title
        for p in posts:
            tg_process(p)
            raw.append(p)
    try:
        # нейросеть — только для постов, которые могут попасть в ленту: явная реклама, спам, превью сыгранного матча,
        # моменты матча и посты про другие игры без CS отсекаются словами, без запроса (владелец 26.11 — экономия лимита)
        tg_classify([p for p in raw if tg_precheck(p)])
    except Exception as e:
        warn(f"Разбор постов: {e!r}")
    res = []
    for p in raw:
        info = tg_cache.get(f"{p['channel']}/{p['id']}") or {}
        if not tg_keep(info, p):
            continue
        body = p["text"] or info.get("ocr") or ""
        res.append({
            "title": orig_title(p["text"] or "", info.get("ocr") or "") or body[:120], "url": p["url"], "source": f"TG · {_tg_titles.get(p['channel'], p['channel'])}",
            "channel": p["channel"], "date": p["date"], "snippet": body[:400], "text": body, "photo": p.get("photo"),
            "photos": p.get("photos") or [], "video": p.get("video"), "tg": True, "cat": info.get("cat"), "tour": info.get("tour"),
        })
    res.sort(key=lambda x: x["date"], reverse=True)
    tg_photo_hashes(res)
    _tg_all = res
    return res


def _dhash(data: bytes) -> str | None:
    """Отпечаток картинки 64 бита: одна и та же картинка в разных каналах (пережатая, другого размера) даёт почти тот же."""
    try:
        from PIL import Image
        import io
        im = Image.open(io.BytesIO(data)).convert("L").resize((9, 8))
        px = list(im.getdata())
        bits = 0
        for y in range(8):
            for x in range(8):
                bits = (bits << 1) | (px[y * 9 + x] > px[y * 9 + x + 1])
        return f"{bits:016x}"
    except Exception:
        return None


def tg_photo_hashes(posts: list[dict]) -> None:
    """Отпечатки фото постов за 2 суток (для склейки одной новости из разных каналов). Считаются один раз на пост."""
    try:
        import PIL  # noqa: F401
    except Exception:
        return
    n = 0
    for p in posts:
        if not p.get("photo") or (NOW - p["date"]) > timedelta(hours=48):  # 26.11: и обложки видео — один «кружок» в 3 каналах
            continue
        key = "/".join(p["url"].split("t.me/")[1].split("/")[:2])
        info = tg_cache.setdefault(key, {"t": iso(NOW)})
        if "ph" not in info and n < 400:
            n += 1
            try:
                info["ph"] = _dhash(http_get(p["photo"], {"Accept": "image/*"}, timeout=20))
            except Exception:
                info["ph"] = None
        if info.get("ph"):
            p["ph"] = info["ph"]


def _ph_close(a: str | None, b: str | None, lim: int = 6) -> bool:
    return bool(a and b) and bin(int(a, 16) ^ int(b, 16)).count("1") <= lim


def tg_text_preview(text: str, limit: int = 420) -> str:
    t = re.sub(r"\n{3,}", "\n\n", (text or "").strip())
    return t if len(t) <= limit else t[:limit].rsplit(" ", 1)[0] + "…"


FEED_DEDUP_SYSTEM = """Ты редактор ленты новостей Counter-Strike 2 из нескольких Telegram-каналов. Каналы часто пишут об одном и том же событии разными словами.
Тебе дают пронумерованные посты: время, канал, заголовок и начало текста.
Найди группы постов, которые сообщают ОБ ОДНОМ И ТОМ ЖЕ событии (одна новость, одна цитата, один трансфер, один итог), даже если формулировки разные.
Разные события про одну команду или игрока — не объединяй (например, «команда проиграла» и «команда сменила состав» — разные).
В "stale" перечисли номера устаревших постов: более ранний пост, которого обогнал более поздний про ту же историю
(«в шаге от MVP» → «получил MVP», «может перейти» → «перешёл»). Устаревшим может быть только более ранний по времени.
Ответ строго JSON: {"groups": [[номера], [номера]], "stale": [номера]}. В groups — только группы из двух и более постов."""


def feed_dedupe(clusters: list[list[dict]]) -> list[list[dict]]:
    """Второй проход по ленте: GigaChat склеивает одну новость из разных каналов. Окна по 40 постов с перекрытием."""
    if not llm_ok() or len(clusters) < 2:
        return clusters
    clusters = sorted(clusters, key=lambda cl: max(x["date"] for x in cl), reverse=True)
    parent = list(range(len(clusters)))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i
    W, STEP = 40, 30
    stale: set = set()
    for start in range(0, 1 if FAST else max(1, min(len(clusters), 110) - 10), STEP):  # быстрый режим — только свежие 40  # свежие ~110 постов: дубли бывают рядом по времени
        idx = list(range(start, min(len(clusters), start + W)))
        if len(idx) < 2:
            break
        lines = []
        for n, i in enumerate(idx):
            p = clusters[i][0]
            body = re.sub(r"\s+", " ", p.get("text") or "")
            if body.startswith(p["title"][:40]):
                body = body[len(p["title"]):].strip()
            body = body[:140]
            lines.append(f"{n + 1}. [{p['date'].strftime('%d.%m %H:%M')}, {p['channel']}] {p['title']} — {body}")
        text = "\n".join(lines)
        sig = hashlib.sha1(text.encode()).hexdigest()[:16]
        res = (dedup_cache.get("feed:" + sig) or {}).get("res")
        if res is None and FAST and _ago_min((dedup_cache.get("feed:_last") or {}).get("t")) < 30:
            continue  # экономия: в быстром проходе новые окна ленты проверяем не чаще раза в 30 мин
        if res is None:
            dedup_cache["feed:_last"] = {"t": iso(NOW)}
            res = parse_json_loose(giga_chat(FEED_DEDUP_SYSTEM, text, 1400))
            if res is None:
                continue
            dedup_cache["feed:" + sig] = {"res": res, "t": iso(NOW)}
        for j in stale_ids(res, [clusters[i][0]["date"] for i in idx]):
            stale.add(idx[j])
        for g in res.get("groups") or []:
            ids = [idx[int(x) - 1] for x in g if str(x).isdigit() and 0 < int(x) <= len(idx)]
            ids = [i for i in ids if abs((clusters[i][0]["date"] - clusters[ids[0]][0]["date"]).total_seconds()) < 48 * 3600] if ids else []
            for i in ids[1:]:
                parent[find(i)] = find(ids[0])
    groups: dict = {}
    for i in range(len(clusters)):
        if i in stale and find(i) == i and not any(find(k) == i for k in range(len(clusters)) if k != i):
            continue  # устаревший одиночный пост — убираем
        groups.setdefault(find(i), []).extend(clusters[i])
    out = list(groups.values())
    for cl in out:
        cl.sort(key=src_rank)
    out.sort(key=lambda cl: max(x["date"] for x in cl), reverse=True)
    return out


def _toks(t: str) -> set:
    return set(re.findall(r"[a-zа-яё0-9]{3,}", (t or "").lower()))


def dedupe_strict(items: list[dict]) -> list[list[dict]]:
    """Склеиваем только повторы одной и той же новости (почти тот же текст, в пределах 2 суток).
    Из повторов показываем самый подробный пост, остальные — только «ещё в N каналах». Фото и текст всегда от одного поста."""
    clusters: list[list[dict]] = []
    for it in sorted(items, key=lambda x: x["date"], reverse=True):
        tk = _toks((it.get("text") or "") + " " + (it.get("title") or ""))
        hit = None
        for cl in clusters:
            r = cl[0]
            if abs((r["date"] - it["date"]).total_seconds()) > 48 * 3600:
                continue
            rk = _toks((r.get("text") or "") + " " + (r.get("title") or ""))
            small = min(len(tk), len(rk)) or 1
            if len(tk & rk) / small >= 0.75 and len(tk & rk) >= 6:  # одна новость, перепечатанная или чуть сокращённая
                hit = cl
                break
            # одна новость своими словами в разных каналах: та же картинка, в пределах 12 ч и общие слова
            # (в одном канале одна картинка бывает у разных постов — превью влога, фото игрока: там не склеиваем, 06.11)
            if it.get("ph") and any(_ph_close(it["ph"], x.get("ph")) and not ((it.get("channel") or it.get("source")) and (it.get("channel") or it.get("source")) == (x.get("channel") or x.get("source"))) and abs((x["date"] - it["date"]).total_seconds()) <= 12 * 3600
                                    and len(tk & _toks((x.get("text") or "") + " " + (x.get("title") or ""))) >= 3 for x in cl):
                hit = cl
                break
            # 26.11 (владелец): одно видео («кружок» donk, dastan) в разных каналах с разной подписью — общих слов 1–2,
            # а у части каналов на обложке своя рамка. Видео + похожая обложка (до 14 бит) + ≥1 общее слово от 4 букв, ±12 ч
            if it.get("video") and it.get("ph") and any(
                    x.get("video") and _ph_close(it["ph"], x.get("ph"), 14)
                    and (it.get("channel") or it.get("source")) != (x.get("channel") or x.get("source"))
                    and abs((x["date"] - it["date"]).total_seconds()) <= 12 * 3600
                    and any(len(w) >= 4 for w in tk & _toks((x.get("text") or "") + " " + (x.get("title") or ""))) for x in cl):
                hit = cl
                break
        if hit is None:
            clusters.append([it])
        else:
            hit.append(it)
            hit.sort(key=lambda x: len(x.get("text") or ""), reverse=True)  # главная — самая подробная (владелец 26.11: экономии от «самого раннего» нет — оставить подробный)
    clusters.sort(key=lambda cl: max(x["date"] for x in cl), reverse=True)
    return clusters


def build_feed() -> dict:
    """Лента на главном экране: посты каналов без повторов."""
    posts = [dict(p, about=["CS"]) for p in tg_posts()]
    for p in posts:
        p["key"] = "tg:" + p["url"].split("t.me/")[1]
        p["title_ru0"], p["lang0"] = None, "ru"
    clusters = dedupe_strict(posts)  # не объединяем разные посты про одно и то же — только повторы (владелец 05.11)
    items = []
    for cl in clusters[:150]:
        it, others = cl[0], cl[1:]
        items.append({
            "key": it["key"], "title": it["title"], "text": tg_text_preview(it["text"]), "full": tg_text_preview(it["text"], 100000),  # весь текст поста
            "photo": it.get("photo"), "photos": it.get("photos") or [], "video": it.get("video"),
            "channel": it["channel"], "channel_title": _tg_titles.get(it["channel"], it["channel"]),
            "url": it["url"], "date": iso(it["date"]),
            "also": [{"channel": o["channel"], "channel_title": _tg_titles.get(o["channel"], o["channel"]), "url": o["url"]}
                     for o in others],
        })
    return {"updated": iso(NOW), "channels": [{"id": c, "title": _tg_titles.get(c, c)} for c in TG_NEWS_CHANNELS],
            "items": items}


# ---------------------------------------------------------------- HLTV: призовые, слоты, мейджор

HLTV = "https://www.hltv.org"
HLTV_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126 Safari/537.36"
HLTV_CACHE_F = CACHE / "hltv.json"
hltv_cache: dict = load_json(HLTV_CACHE_F, {})
for _k in [k for k in hltv_cache if k.startswith("valvedet2:")]:  # старый формат разбора Valve (без сырых значений)
    del hltv_cache[_k]
HLTV_TTL_H = 6
_hltv_pages: dict = {}
_hltv_last = [0.0]


_hltv_blocked = [False]


_hltv_403 = [0]  # отказов подряд


HLTV_BACKOFF_DAYS = [1, 3, 7]  # страница отказала 1-й, 2-й, 3-й+ раз — не просим её столько дней
HLTV_KEY_PAGES = {"/valve-ranking/teams"}  # владелец 26.11: «эта страница чрезвычайно важна»
HLTV_KEY_BACKOFF_H = [1, 2, 4, 6]


def hltv_page_skip(path: str) -> bool:
    """Страница недавно отвечала отказом — не тратим на неё запрос (пауза растёт с каждым отказом)."""
    f = hltv_cache.get("hfail:" + path)
    if not f:
        return False
    t = parse_iso(f.get("t")) or NOW - timedelta(days=30)
    if path in HLTV_KEY_PAGES:  # живой рейтинг VRS важнее всего — после отказа пробуем снова через 1/2/4/6 ч (1 запрос)
        hrs = HLTV_KEY_BACKOFF_H[min(f.get("n", 1), len(HLTV_KEY_BACKOFF_H)) - 1]
        return t > NOW - timedelta(hours=hrs)
    days = HLTV_BACKOFF_DAYS[min(f.get("n", 1), len(HLTV_BACKOFF_DAYS)) - 1]
    return t > NOW - timedelta(days=days)


def hltv_get(path: str) -> str | None:
    if path in _hltv_pages:
        return _hltv_pages[path]
    if _hltv_blocked[0]:
        return None
    if hltv_page_skip(path):
        print(f"HLTV пауза: {path} (недавно отказывала)")
        _hltv_pages[path] = None
        return None
    html = None
    for attempt in (0, 1):
        wait = 2.5 - (time.time() - _hltv_last[0])
        if wait > 0:
            time.sleep(wait)
        _hltv_last[0] = time.time()
        stats["hltv_requests"] = stats.get("hltv_requests", 0) + 1
        try:
            html = http_get(HLTV + path, {"User-Agent": HLTV_UA, "Accept": "text/html", "Accept-Language": "en-US,en;q=0.9"},
                            timeout=30).decode("utf-8", "replace")
            _hltv_403[0] = 0
            hltv_cache.pop("hfail:" + path, None)
            break
        except urllib.error.HTTPError as e:
            warn(f"HLTV {path}: {e!r}")
            if e.code in (429, 503) and attempt == 0:
                time.sleep(60)  # «слишком часто» — минуту ждём и пробуем один раз ещё
                continue
            if e.code in (429, 503):
                _hltv_blocked[0] = True  # повторный — HLTV просит остановиться, до следующего запуска не обращаемся
                break
            if e.code == 403:
                # единичный отказ — пропускаем только эту страницу (с растущей паузой), два подряд — стоп до следующего запуска
                f = hltv_cache.get("hfail:" + path) or {}
                hltv_cache["hfail:" + path] = {"t": iso(NOW), "n": f.get("n", 0) + 1}
                _hltv_403[0] += 1
                if _hltv_403[0] >= 3:  # три разные страницы подряд отказали — HLTV явно против, стоп до следующего запуска
                    _hltv_blocked[0] = True
            break
        except Exception as e:
            warn(f"HLTV {path}: {e!r}")
            break
    _hltv_pages[path] = html
    return html

def hclean(h: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<img[^>]*>|<svg.*?</svg>|<source[^>]*>", "", h, flags=re.S))


_events_cache: dict = {}


def hltv_big_events(h: str) -> list[dict]:
    """Крупные события со страницы /events (блоки big-event): название, даты, призовые, число команд.
    18.11: BLAST Bounty 2027 Season 1 был только на HLTV — у bo3.gg и PandaScore его ещё не завели."""
    out = []
    for m in re.finditer(r'<a href="(/events/\d+/[^"]+)" class="[^"]*big-event[^"]*">(.*?)</a>', h, re.S):
        b = m.group(2)
        nm = re.search(r'class="big-event-name">([^<]+)<', b)
        ts = [int(x) for x in re.findall(r'data-unix="(\d+)"', b)]
        if not nm or not ts:
            continue
        pr = re.search(r'<td class="col-value" title="\$([\d,]+)"', b)
        loc = re.search(r'class="big-event-location">([^<]+)<', b)
        bg = re.search(r'<img src="([^"]+)" class="event-header"', b)
        out.append({"href": m.group(1), "name": _html.unescape(nm.group(1)).strip(),
                    "begin": iso(datetime.fromtimestamp(ts[0] / 1000, timezone.utc)),
                    "end": iso(datetime.fromtimestamp(ts[-1] / 1000, timezone.utc) + timedelta(hours=20)),
                    "prize_usd": int(pr.group(1).replace(",", "")) if pr else None,
                    "location": _html.unescape(loc.group(1)).strip() if loc else None,
                    "bg": _html.unescape(bg.group(1)) if bg else None})
    return out


TIER1_BRANDS = re.compile(r"\b(blast|iem|intel extreme|esl pro league|pgl|starladder|thunderpick|fissure|esports world cup|major|perfect world|cs asia)\b", re.I)


def hltv_future_tournaments() -> list[dict]:
    """Будущие турниры тир-1 из кэша списка событий HLTV (без запроса — список обновляет полный сбор)."""
    if not STATS and os.environ.get("NEWS_ONLY") != "1":
        hltv_events()  # в полном сборе — тот же запрос списка событий, что и для призовых (раз в 3 ч)
    c = (hltv_cache.get("evlist2") or {}).get("data") or {}
    end = NOW + timedelta(days=31 * TOURS_MONTHS_AHEAD)
    out = []
    for e in c.get("big") or []:
        b = parse_iso(e.get("begin"))
        if not b or b > end or (parse_iso(e.get("end")) or b) < NOW - timedelta(hours=12) or not TIER1_BRANDS.search(e["name"]):
            continue
        if re.search(r"qualif|closed|open qual|academy|\bcq\b", e["name"], re.I):
            continue
        out.append({"id": "hltv-" + e["href"].split("/")[2], "name": e["name"].replace("Intel Extreme Masters", "IEM"), "tier": "s",
                    "image": None, "bg": e.get("bg"), "begin": e["begin"], "end": e["end"], "prize": None, "prize_usd": e.get("prize_usd"),
                    "matches": 0, "next": None, "live": 0})
    # HLTV ведёт стадии отдельными событиями («IEM Kraków 2027 Stage 1» — отборочная часть, $30 000): одна карточка на турнир
    # с общими датами; призовые стадии не выдаём за призовые турнира (владелец 25.11)
    by: dict = {}
    for t in out:
        base = re.sub(r"\s+Stage\s+\d+$", "", t["name"], flags=re.I)
        by.setdefault(base, []).append(t)
    res = []
    for base, grp in by.items():
        main = next((t for t in grp if t["name"] == base), None)
        if len(grp) == 1 and main:
            res.append(main)
            continue
        m = dict(main or sorted(grp, key=lambda x: x["begin"])[0])
        m["name"] = base
        m["begin"] = min(t["begin"] for t in grp)
        m["end"] = max(t["end"] for t in grp)
        if not main:
            m["prize_usd"] = None
        m["stages"] = sorted(t["name"] for t in grp if t is not main)
        res.append(m)
    return res


def hltv_events() -> dict:
    """slug → путь страницы события: текущие и будущие (/events) + сыгранные в этом году (архив, раз в сутки)."""
    if _events_cache:
        return _events_cache
    # список событий — раз в 3 ч (сбор теперь каждый час, лишний запрос к HLTV не нужен)
    def evlist():
        h = hltv_get("/events") or ""
        slugs = dict((slug, href) for href, slug in re.findall(r'href="(/events/\d+/([^"#?]+))"', h))
        return {"slugs": slugs, "big": hltv_big_events(h)} if slugs else None
    ev = hltv_cached("evlist2", evlist, ttl_h=3) or {}
    out = dict(ev.get("slugs") or (hltv_cache.get("evlist") or {}).get("data") or {})  # прежний кэш — пока /events на паузе

    def arch():  # архив листается страницами по 50 — берём до 6 страниц (весь год), раз в сутки
        res: dict = {}
        for off in range(0, 300, 50):
            h = hltv_get(f"/events/archive?startDate={NOW.year}-01-01&endDate={NOW.date().isoformat()}" + (f"&offset={off}" if off else ""))
            got = dict((slug, href) for href, slug in re.findall(r'href="(/events/\d+/([^"#?]+))"', h or ""))
            new = {k: v for k, v in got.items() if k not in res}
            res.update(new)
            if len(new) < 10:
                break
        print(f"Архив событий HLTV за год: {len(res)}")
        return res or None
    a = {}  # архив сыгранных не читаем: обзор сыгранного турнира — из данных, собранных, пока он шёл
    for slug, href in a.items():
        out.setdefault(slug, href)
    _events_cache.update(out)
    print(f"События HLTV: текущих и будущих + архив = {len(out)}")
    return out


def money(s: str | None) -> int | None:
    if not s:
        return None
    d = re.sub(r"[^\d]", "", s)
    return int(d) if d else None


def parse_hltv_event(html: str) -> dict:
    b = hclean(html)
    res: dict = {}
    m = re.search(r'class="prizepool text-ellipsis" title="([^"]+)"', b)
    res["prize"] = money(m.group(1)) if m else None
    m = re.search(r"Player Share:</div><div[^>]*>([^<]+)<", b)
    res["player_share"] = money(m.group(1)) if m else None
    m = re.search(r"Club Share:</div><div[^>]*>([^<]+)<", b)
    res["club_share"] = money(m.group(1)) if m else None
    places = []
    i = b.find('id="PrizeDistribution"')
    if i >= 0:
        sec = b[i:i + 40000]
        for pl in re.findall(r'<div class="placement">(.*?)</div></div>(?=<div class="col|</div></div>)', sec):
            place = re.search(r'<div class="team">.*?</div><div>([^<]+)</div>', pl)
            prizes = re.findall(r'<div class="prize[^"]*">(.*?)</div>', pl)
            team = re.search(r'<div class="team">(.*?)</div>', pl)
            tname = strip_html(team.group(1)) if team else ""
            money_main = strip_html(prizes[0]) if prizes else ""
            club = next((strip_html(x) for x in prizes if "Club share" in x), "")
            spots = [strip_html(x) for x in re.findall(r'class="spot-prize">(.*?)</a>', pl)]
            other = [strip_html(x) for x in prizes[1:] if x and "Club share" not in x and "spot-prize" not in x and strip_html(x)]
            places.append({"place": place.group(1).strip() if place else "", "prize": money(money_main),
                           "club": money(club), "spots": spots, "other": other, "team": tname or None})
    # одинаковые места подряд (5-6th ×2) — схлопываем
    merged = []
    for p in places:
        if merged and merged[-1]["place"] == p["place"] and merged[-1]["prize"] == p["prize"] and merged[-1]["spots"] == p["spots"]:
            merged[-1]["count"] += 1
            if p.get("team"):
                merged[-1]["teams"].append(p["team"])
            continue
        merged.append({**p, "count": 1, "teams": [p["team"]] if p.get("team") else []})
    res["places"] = merged
    # и пустые места «TBD» с путём попадания («Europe Closed Qualifier») — у них нет ссылки на команду (владелец 26.11)
    # 27.11: у пустого места HLTV пишет просто <div class="team-name">TBD</div> — без ссылки и text-container
    teams = re.findall(r'<div class="team-name">\s*(?:(?:<a href="/team/\d+/[^"]+">)?\s*<div class="text-container">\s*<div class="text">([^<]+)</div>|([^<]+?)\s*</div>)'
                       r'(?:(?!class="team-name").)*?<div class="sub-text event-text">(.*?)</div>', b, re.S)
    res["teams"] = [{"name": strip_html(n or n2), "how": strip_html(h)} for n, n2, h in teams]
    lineups = {}
    for box in b.split('class="col standard-box team-box')[1:]:
        tn = re.search(r'<div class="text">([^<]+)</div>', box)
        if not tn:
            continue
        lu = box.split('class="lineup-box', 1)
        pl = re.findall(r'<a href="/player/(\d+)/([^"]+)">([^<]+)</a>', lu[1] if len(lu) > 1 else "")
        lineups[strip_html(tn.group(1))] = [{"id": int(i), "slug": sl, "nick": strip_html(nk)} for i, sl, nk in pl]
    res["lineups"] = lineups
    # тренеры участников: у HLTV у тренера своя страница /coach/<id>/<ник> (мейджоры и трофеи — как тренера)
    res["coach_ids"] = [{"id": int(i), "slug": sl, "nick": strip_html(tx) or sl}
                        for i, sl, tx in dict.fromkeys(re.findall(r'href="/coach/(\d+)/([^"/?#]+)"[^>]*>(?:<[^>]+>)*\s*([^<]*)', b))]
    res["team_ids"] = {strip_html(n): {"id": int(i), "slug": sl} for i, sl, n in
                       re.findall(r'<div class="team-name"><a href="/team/(\d+)/([^"]+)"><div class="text-container"><div class="text">([^<]+)</div>', b)}
    return res


def hltv_event_for(name: str, events: dict) -> str | None:
    """Событие HLTV по названию: все слова — точное совпадение; иначе лучшее по доле слов при совпадении года
    (у HLTV бывает «blast-rivals-2026-season-2» вместо «BLAST Rivals Fall 2026»)."""
    toks = [t for t in re.findall(r"[a-z0-9]+", name.lower()) if t not in ("the",)]
    toks = ["iem" if t == "intel" else t for t in toks if t not in ("extreme", "masters")] if "intel" in toks else toks
    best = None
    for slug, href in events.items():
        st = slug.split("-")
        if all(t in st for t in toks) and (best is None or len(slug) < len(best[0])):
            best = (slug, href)
    if best:
        return best[1]
    year = next((t for t in toks if re.fullmatch(r"20\d\d", t)), None)
    soft = [t for t in toks if t not in ("fall", "spring", "summer", "winter", "season", "finals", "final") and not re.fullmatch(r"20\d\d", t)]
    cand = []
    for slug, href in events.items():
        st = slug.split("-")
        if year and year not in st or not soft:
            continue
        sc = sum(1 for t in soft if t in st) / len(soft)
        if sc >= 0.75 and not any(x in st for x in ("qualifier", "qualification", "closed", "open")):
            cand.append((-sc, len(slug), href))
    return min(cand)[2] if cand else None


def hltv_cached(key: str, fn, ttl_h: float | None = None):
    c = hltv_cache.get(key)
    if c and (parse_iso(c.get("t")) or NOW) > NOW - timedelta(hours=HLTV_TTL_H if ttl_h is None else ttl_h):
        return c["data"]
    try:
        data = fn()
    except Exception as e:
        warn(f"HLTV {key}: {e!r}")
        data = None
    if data:
        hltv_cache[key] = {"t": iso(NOW), "data": data}
        return data
    return c["data"] if c else None


_tbd_rr = [0]  # перечиток (флаг tbd3: 27.11 починили разбор пустых мест) событий ради мест TBD за сбор (не больше 4 — HLTV бережём)


def _major_stage_prizes(ex: dict, name: str) -> dict:
    """05.12, владелец: у мейджора призовые платят и вылетевшим со Stage 2 (и Stage 1, если там есть деньги), а на основной
    странице HLTV — только Stage 3 и плей-офф. Добавляем места стадий из кэша их страниц (без новых запросов):
    вылет со Stage 2 «9-11th» → 17–19-е место общего зачёта, со Stage 1 → 25–27-е."""
    places = list(ex.get("places") or [])
    total = ex.get("prize") or 0
    have = {p.get("place") for p in places}
    for st, off in (("Stage 2", 8), ("Stage 1", 16)):
        d = (hltv_cache.get(f"event3:{name} {st}") or {}).get("data") or {}
        for p in d.get("places") or []:
            nums = [int(x) for x in re.findall(r"\d+", p.get("place") or "")]
            if not p.get("prize") or not nums or nums[0] <= 8:
                continue  # прошедшие дальше (1–8 стадии) призовых тут не получают
            lab = "-".join(str(n + off) for n in nums) + "th"
            if lab in have:
                continue
            places.append({**p, "place": lab, "stage": st})
            have.add(lab)
            total += (p.get("prize") or 0) * (p.get("count") or max(1, nums[-1] - nums[0] + 1))
    if total and total != ex.get("prize"):
        print(f"Призовые {name}: с местами стадий ${total:,} (было ${ex.get('prize') or 0:,})")
    return {**ex, "places": places, "prize": total or ex.get("prize")}


def tournament_extras(name: str, final: bool = False) -> dict | None:
    c = hltv_cache.get("event3:" + name)
    if final and c and c.get("data"):
        pl = c["data"].get("places") or []
        # у сыгранного турнира призовые не меняются — но если запомнили до финала (места 1–4 без команд), перечитываем
        # (11.11: IEM Beijing остался с пустыми 1–4 местами — у MOUZ, MongolZ, NAVI, BetBoom не было призовых в VRS)
        gap = any(p.get("count") and not p.get("teams") for p in pl)
        if not gap or (c.get("fin_try") or 0) >= 6:
            return c["data"]
        n = (c.get("fin_try") or 0) + 1
        r = hltv_cached("event3:" + name, lambda: _tour_extras_net(name), ttl_h=0) or c["data"]
        hltv_cache["event3:" + name]["fin_try"] = n  # не больше 6 попыток (раз в сбор)
        return r
    if c and c.get("data") and not c.get("tbd3") and _tbd_rr[0] < 4 and not STATS:
        _tbd_rr[0] += 1
        # 26.11: участники теперь с пустыми местами из квалификаций (TBD) — старые записи перечитываем один раз
        r = hltv_cached("event3:" + name, lambda: _tour_extras_net(name), ttl_h=0) or c["data"]
        if hltv_cache.get("event3:" + name):
            hltv_cache["event3:" + name]["tbd3"] = 1
        return r
    r = hltv_cached("event3:" + name, lambda: _tour_extras_net(name))
    if hltv_cache.get("event3:" + name):
        hltv_cache["event3:" + name]["tbd3"] = 1
    return r


def _tour_extras_net(name: str) -> dict | None:
    href = hltv_event_for(name, hltv_events())
    if not href:
        return None
    h = hltv_get(href)
    return {**parse_hltv_event(h), "hltv": HLTV + href} if h else None


def parse_vrs_major(html: str) -> dict:
    """Прогноз HLTV по приглашениям на мейджор: регион → секции (Stage 3/2/1, дальше очередь) → команды."""
    b = hclean(html)
    regions = []
    parts = re.split(r'<div class="valve-ranking-region-header">', b)[1:]
    for part in parts:
        rname = strip_html(part.split("<span", 1)[0])
        sections = []
        for sp in re.split(r'<div class="valve-ranking-region-spot ', part)[1:]:
            cls = sp.split('"', 1)[0]
            head = re.search(r'valve-ranking-region-spot-header">(.*?)<div class="spot-divider"', sp)
            title = strip_html(head.group(1)) if head else cls
            teams = []
            for pos, nm, pts, players in re.findall(
                    r'<span class="position[^"]*">#(\d+)</span>.*?<span class="name">([^<]+)</span><span class="points">\((\d+)'
                    r'.*?<div class="playersLine ">(.*?)</div></div></div>', sp):
                teams.append({"pos": int(pos), "name": strip_html(nm), "points": int(pts),
                              "roster": [strip_html(x) for x in re.findall(r"<span>([^<]+)</span>", players)]})
            sections.append({"key": cls.strip(), "title": title, "teams": teams})
        regions.append({"region": rname, "sections": sections})
    m = re.search(r'regional-ranking-header-text">(.*?)<div', b)
    return {"title": strip_html(m.group(1)) if m else None, "regions": regions}


HLTV_STATS_CACHE_F = CACHE / "hltv_player_stats.json"
hltv_stats_cache: dict = load_json(HLTV_STATS_CACHE_F, {})
HLTV_STATS_LIMIT = int(os.environ.get("HLTV_STATS_LIMIT", "0"))  # страницы статистики HLTV закрыты для ботов (403)
_hltv_stats_new = [0]
hltv_player_ids: dict = {}   # norm(ник) → {"id","slug"}
hltv_coach_ids: dict = {}    # norm(ник тренера) → {"id","slug"} — страницы /coach/ (со страниц турниров), кэш «cpl»


# Один ник — разные люди: ключ «ник~имя» (pimg_key) → нужная страница игрока HLTV (владелец 26.11: Brain из Betclic ≠ тренер brain из Nemesis)
HLTV_ID_FIX = {"brain~oliwierdychus": {"id": 23294, "slug": "brain"}, "brain~oliwier": {"id": 23294, "slug": "brain"}}


def hltv_ref(nick: str, coach: bool = False, who: str | None = None):
    """Страница HLTV человека: тренер — его страница тренера (если id известен), иначе страница игрока.
    → (запись id/slug, префикс кэша, путь)."""
    if who and not coach and who in HLTV_ID_FIX:
        return HLTV_ID_FIX[who], "pinfo5", "/player"
    fixed = {v["id"] for w, v in HLTV_ID_FIX.items() if w.split("~")[0] == norm(nick) and w != who}
    # у HLTV ник в адресе бывает «без цифр» (dev1ce → device) или прежний/короткий (Techno4K → techno) — см. nick_find
    if coach:
        k = nick_find(nick, hltv_coach_ids)
        if k:
            return hltv_coach_ids[k], "cinfo1", "/coach"
    k = nick_find(nick, hltv_player_ids)
    if k and hltv_player_ids[k].get("id") in fixed:
        return None, None, None  # эта страница — другого человека с тем же ником
    return (hltv_player_ids[k], "pinfo5", "/player") if k else (None, None, None)


_LEET = str.maketrans("0134578", "oieastb")


def leet(s: str) -> str:
    return (s or "").translate(_LEET)


def _num_after(b: str, label: str) -> float | None:
    i = b.find(label)
    if i < 0:
        return None
    m = re.search(r">\s*(\d+(?:\.\d+)?)\s*%?\s*<", b[i:i + 600])
    return float(m.group(1)) if m else None


def hltv_player_stats(nick: str) -> dict | None:
    """Rating 3.0, K/D, ADR, KAST игрока на HLTV за 3 месяца. Кэш на сутки."""
    pid = hltv_player_ids.get(norm(nick))
    if not pid:
        return None
    key = str(pid["id"])
    c = hltv_stats_cache.get(key)
    if c and (parse_iso(c.get("t")) or NOW) > NOW - timedelta(hours=24):
        return c["data"]
    if _hltv_stats_new[0] >= HLTV_STATS_LIMIT:
        return c["data"] if c else None
    _hltv_stats_new[0] += 1
    start = (NOW - timedelta(days=90)).strftime("%Y-%m-%d")
    end = NOW.strftime("%Y-%m-%d")
    h = hltv_get(f"/stats/players/{pid['id']}/{pid['slug']}?startDate={start}&endDate={end}")
    if not h:
        return c["data"] if c else None
    b = hclean(h)
    data = {"rating": _num_after(b, "Rating 3.0"), "kd": _num_after(b, "K/D Ratio"),
            "adr": _num_after(b, "ADR") or _num_after(b, "Damage / Round"), "kast": _num_after(b, "KAST"),
            "url": HLTV + f"/stats/players/{pid['id']}/{pid['slug']}"}
    if data["rating"] is None and data["kd"] is None:
        warn(f"HLTV статистика {nick}: не нашёл цифры на странице")
        return c["data"] if c else None
    hltv_stats_cache[key] = {"t": iso(NOW), "data": data}
    return data


def build_major(rosters: dict) -> dict | None:
    def fn():
        inv = hltv_get("/valve-ranking/invites") or ""
        evs = re.findall(r'<a href="(/valve-ranking/teams/event/\d+)" class="ranking-vrs-event">.*?ranking-vrs-event-header">([^<]+)<'
                         r'.*?ranking-vrs-event-date">([^<]+)<', inv, re.S)
        maj = next(((h, n, d) for h, n, d in evs if "major" in n.lower()), None)
        if not maj:
            return None
        page = hltv_get(maj[0])
        if not page:
            return None
        data = parse_vrs_major(page)
        data["invite_date"] = maj[2].strip()
        events = hltv_events()
        base = next((s for s in events if "major" in s and re.search(r"20\d\d$", s)), None)
        stages = {}
        if base:
            for key, slug in (("stage1", base + "-stage-1"), ("stage2", base + "-stage-2"), ("main", base)):
                if slug in events:
                    h = hltv_get(events[slug])
                    if h:
                        ev = parse_hltv_event(h)
                        stages[key] = {"teams": [t for t in ev["teams"] if t["name"].strip().upper() not in ("TBD", "TBA")], "places": ev["places"], "prize": ev.get("prize"), "url": HLTV + events[slug]}
            data["event"] = base
        data["stages"] = stages
        return data
    data = hltv_cached("major", fn)
    if not data:
        return None
    # смена состава после снимка: сравниваем с актуальными составами, которые у нас есть
    for reg in data.get("regions") or []:
        for sec in reg["sections"]:
            for t in sec["teams"]:
                cur = rosters.get(norm(t["name"]))
                if cur:
                    old = {norm(x): x for x in t["roster"]}
                    new = {norm(x): x for x in cur}
                    out_, in_ = [old[k] for k in old if k not in new], [new[k] for k in new if k not in old]
                    t["roster_change"] = {"out": out_, "in": in_} if out_ or in_ else None
    return data


REG_RU = {"Europe": "Европа", "Americas": "Америка", "Asia": "Азия"}


def major_view(raw: dict | None) -> dict | None:
    """Прогноз HLTV по VRS → стадии с оценкой, насколько надёжно команда держится в своей стадии."""
    if not raw or not raw.get("regions"):
        return None
    order = ["Stage 3", "Stage 2", "Stage 1"]
    stages = {k: [] for k in order}
    bubble = []
    for reg in raw["regions"]:
        rname = REG_RU.get(reg.get("region"), reg.get("region"))
        secs = reg.get("sections") or []
        for i, sec in enumerate(secs):
            m = re.search(r"stage[\s-]*([123])", (sec.get("key") or "") + " " + (sec.get("title") or ""), re.IGNORECASE)
            below = next((x["teams"][0] for x in secs[i + 1:] if x.get("teams")), None)  # первая команда ниже этой стадии
            for t in sec.get("teams") or []:
                if m:
                    gap = t["points"] - below["points"] if below else None
                    chance = None if gap is None else "уверенно" if gap >= 100 else "вероятно" if gap >= 30 else "на грани"
                    stages["Stage " + m.group(1)].append({"name": t["name"], "region": rname, "pos": t.get("pos"),
                                                          "points": t.get("points"), "gap": gap, "chance": chance,
                                                          "roster_change": t.get("roster_change")})
                else:
                    last = next((x["teams"][-1] for x in reversed(secs[:i]) if x.get("teams") and re.search(r"stage", (x.get("key") or "") + (x.get("title") or ""), re.I)), None)
                    gap = last["points"] - t["points"] if last else None
                    if gap is not None and gap <= 60 and len([b for b in bubble if b["region"] == rname]) < 3:
                        bubble.append({"name": t["name"], "region": rname, "pos": t.get("pos"), "points": t.get("points"), "gap": gap})
    if not any(stages.values()):
        return None
    return {"final": False, "invite_date": raw.get("invite_date"), "title": raw.get("title"),
            "stages": [{"stage": k, "teams": stages[k]} for k in order if stages[k]], "bubble": bubble,
            "source": "https://www.hltv.org/valve-ranking/invites"}


def attach_major(tour_list: list, rosters: dict) -> None:
    """Мейджор в нашем списке турниров → кто с какой стадии начинает (итог) или прогноз по VRS."""
    majors = [t for t in tour_list if re.search(r"\bmajor\b", t.get("name") or "", re.IGNORECASE)]
    if not majors:
        return
    manual = load_json(Path(__file__).with_name("major_manual.json"), None)
    proj = None
    for t in majors:
        if manual and tour_same(t["name"], tour_norm(manual.get("event"))):
            t["major"] = {k: manual[k] for k in ("final", "invite_date", "stages", "source") if k in manual}
            continue
        if proj is None:
            try:
                proj = major_view(build_major(rosters)) or {}
            except Exception as e:
                warn(f"Мейджор: {e!r}")
                proj = {}
        if proj:
            t["major"] = proj  # прогноз VRS — для ближайшего мейджора без итоговых приглашений
            break


# ---------------------------------------------------------------- вето (пики и баны) с HLTV

VETO_CACHE_F = CACHE / "hltv_vetoes.json"
veto_cache: dict = load_json(VETO_CACHE_F, {})   # "match:<id>" → вето навсегда; "results:<team>" → список матчей на 12 ч
VETO_NEW_LIMIT = int(os.environ.get("VETO_NEW_LIMIT", "1500"))  # вето берём с dust2.us (сайт-партнёр HLTV, та же база)
D2 = "https://www.dust2.us"
_d2_blocked = [False]
_d2_last = [0.0]


def d2_get(path: str) -> str | None:
    if _d2_blocked[0]:
        return None
    wait = 1.0 - (time.time() - _d2_last[0])  # dust2 отвечает без отказов; раз в секунду — бережно, но быстро
    if wait > 0:
        time.sleep(wait)
    _d2_last[0] = time.time()
    stats["dust2_requests"] = stats.get("dust2_requests", 0) + 1
    try:
        return http_get(D2 + path, {"User-Agent": HLTV_UA, "Accept": "text/html", "Accept-Language": "en-US,en;q=0.9"},
                        timeout=40).decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        if e.code in (403, 429, 503):
            _d2_blocked[0] = True
        warn(f"dust2 {path}: {e!r}")
    except Exception as e:
        warn(f"dust2 {path}: {e!r}")
    return None
VETO_MATCHES = 20    # для сводки «что пикает / банит» хватает последних 20
VETO_LIST = VETO_MATCHES
_veto_new = [0]
hltv_team_ids: dict = {}   # norm(название) → {"id","slug","name"}


def hltv_team_for(t: dict) -> dict | None:
    for k in (t.get("name"), t.get("acronym"), re.sub(r"(?<=[a-z])(?=[A-Z])", " ", t.get("name") or "")):
        x = hltv_team_ids.get(norm(k))
        if x:
            return x
    n = norm(t.get("name"))
    for k, v in hltv_team_ids.items():
        if n and (n in k or k in n) and min(len(n), len(k)) >= 3:
            return v
    return None


def veto_names(t: dict, ht: dict | None = None) -> set:
    """Все написания команды (norm): название, HLTV, без «Team/Esports…», сокращение и полное имя из рейтинга VRS
    (FUT Esports → fut, NIP → ninjasinpyjamas) — dust2 пишет команды по-своему."""
    names = [t.get("name"), t.get("acronym"), (ht or {}).get("name"),
             re.sub(r"^(the|team)\s+|\s+(team|esports|esport|gaming|club|cs)$", "", t.get("name") or "", flags=re.IGNORECASE)]
    alt = t.get("_alt")  # временное имя на мейджоре (GOSH = BC.Game): у dust2 команда под настоящим — 24.11 у GOSH не было вето
    names += alt if isinstance(alt, list) else [alt]
    try:
        r = vrs_find(t, vrs_table())
        if r:
            names.append(r["name"])
    except Exception:
        pass
    return {k for k in (norm(x) for x in names) if len(k) >= 2}  # «9z», «G2» — двухбуквенные, ищутся только целым словом


def _slug_has(slug: str, v: str) -> bool:
    """Есть ли команда v в адресе матча dust2 («fut-vs-spirit-…»): короткие — только целыми словами."""
    if len(v) >= 4 and v in norm(slug):
        return True
    tk = [norm(x) for x in (slug or "").split("-")]
    return any("".join(tk[i:j]) == v for i in range(len(tk)) for j in range(i + 1, min(len(tk), i + 5) + 1))


def team_veto_matches(t: dict, ht: dict | None) -> list[dict]:
    """Матчи команды для сводки «что пикает / банит» — из своего архива вето (dust2): лента dust2 за месяц
    и уже сохранённые вето за 3 месяца. HLTV (/results?team=) — только если своих матчей меньше 5."""
    vs = veto_names(t, ht)
    if not vs:
        return []
    def mine(tn):
        k = norm(tn)
        return bool(k) and any(k == v or (min(len(k), len(v)) >= 4 and (v in k or k in v)) for v in vs)
    out = {}
    try:
        for mt in d2_recent_matches():
            if any(_slug_has(mt.get("slug") or "", v) for v in vs):
                out[str(mt["id"])] = {"id": mt["id"], "slug": mt["slug"], "date": mt.get("date")}
    except Exception as e:
        warn(f"Лента dust2 для вето {t.get('name')}: {e!r}")
    since = iso(NOW - timedelta(days=STATS_WINDOW_DAYS))
    for k, v in veto_cache.items():
        if not k.startswith("match:") or not v.get("steps") or (v.get("date") or "") < since:
            continue
        if any(mine(x.get("team")) for x in v["steps"] if x.get("team")):
            out.setdefault(k[6:], {"id": k[6:], "slug": "", "date": v.get("date")})
    res = sorted(out.values(), key=lambda x: x.get("date") or "", reverse=True)
    return res  # /results?team= на HLTV больше не запрашиваем (решение владельца 06.11)


def hltv_veto(match: dict) -> dict | None:
    """Вето матча со страницы dust2.us: по порядку карты BANNED / PICKED / оставшаяся. Хранится навсегда."""
    key = f"match:{match['id']}"
    c = veto_cache.get(key)
    if c and any(x.get("team") for x in c.get("steps") or []):
        return c  # без команд у банов/пиков — старая разборка, перечитываем
    if _veto_new[0] >= VETO_NEW_LIMIT:
        return None
    _veto_new[0] += 1
    h = d2_get(f"/matches/{match['id']}/{match['slug']}")
    if not h:
        return None
    b = re.sub(r"\s+", " ", h)
    steps = d2_parse_veto(b)
    dm = re.search(r'data-(?:unix|date)="(\d{12,})"', b)
    try:  # тем же запросом — статистика игроков матча (Rating 3.0 HLTV) в архив
        dd = iso(datetime.fromtimestamp(int(dm.group(1)) / 1000, tz=timezone.utc)) if dm else match.get("date")
        d2_store(match["id"], match.get("slug"), dd, b)
    except Exception as ex:
        warn(f"dust2 статистика {match.get('id')}: {ex!r}")
    d = {"date": iso(datetime.fromtimestamp(int(dm.group(1)) / 1000, tz=timezone.utc)) if dm else None, "steps": steps}
    if not d["date"] and match.get("date"):
        d["date"] = match["date"]  # дата из ленты dust2
    if not d["date"] and match.get("day"):
        d["date"] = match["day"] + "T12:00:00Z"
    if steps:
        veto_cache[key] = d   # вето сыгранного матча не меняется
    return d


def d2_parse_veto(b: str) -> list:
    """Шаги вето со страницы матча dust2.us (b — html с одинарными пробелами)."""
    steps = []
    i = b.find('class="maps-container"')
    sec = b[i:i + 40000] if i >= 0 else ""
    for n, box in enumerate(re.split(r'<div class="standard-box map-container ', sec)[1:], 1):
        nm = re.search(r'map-container-map-name">([^<]+)<', box)
        tp = re.search(r'map-container-type">([^<]+)<', box)
        team = (re.search(r'class="team-logo[^"]*" title="([^"]+)"', box)
                or re.search(r'map-container-team-logo-container">\s*<span[^>]*>([^<]+)</span>', box))
        if not nm or strip_html(nm.group(1)).strip().upper() in ("TBA", "TBD", "-", ""):
            continue
        t = (tp.group(1).strip().upper() if tp else "")
        act = "ban" if "BAN" in t else "pick" if "PICK" in t else "decider"
        steps.append({"n": n, "team": strip_html(team.group(1)) if team and act != "decider" else None, "act": act,
                      "map": strip_html(nm.group(1))})
    return steps


D2_PHOTOS_F = CACHE / "d2_photos.json"
d2_photos: dict = load_json(D2_PHOTOS_F, {})  # ник → {url, t}: портрет игрока 100×100 из состава на странице матча dust2


def d2_grab_photos(b: str) -> None:
    """В составах на странице матча dust2 есть портреты игроков с CDN HLTV (100×100, обрезка по лицу, владелец 26.11) —
    заглушка, пока нет фото со страницы игрока HLTV (400 px) или Liquipedia."""
    for t in re.findall(r"<img[^>]*lineup-player-image[^>]*>", b):
        al, sr = re.search(r'alt="([^"]+)"', t), re.search(r'src="([^"]*playerbodyshot[^"]+)"', t)
        nk = al and re.search(r"'([^']+)'", _html.unescape(al.group(1)))
        if nk and sr:
            d2_photos[norm(nk.group(1))] = {"url": _html.unescape(sr.group(1)), "t": iso(NOW)}


def d2_parse_result(b: str) -> dict:
    """Со страницы матча dust2.us: счёт доигранных карт (появляется сразу после карты) и статистика игроков
    по каждой карте и по всей серии (вкладки «All maps», «Mirage»…): строки [ник, K, D, ADR, KAST %, рейтинг]."""
    try:
        d2_grab_photos(b)
    except Exception:
        pass
    out = {"maps": [], "stats": {}}
    i = b.find('class="maps-container"')
    sec = b[i:i + 40000] if i >= 0 else ""
    for box in re.split(r'<div class="standard-box map-container ', sec)[1:]:
        nm = re.search(r'map-container-map-name">([^<]+)<', box)
        if not nm or "map-banned" in box[:20]:
            continue
        tn = [strip_html(x) for x in re.findall(r'map-container-logo-score-team-logo-container">.*?hidden="hidden">([^<]+)</span>', box)]
        sl = re.search(r'map-container-score-left">\s*(\d+)\s*<', box)
        sr = re.search(r'map-container-score-right">\s*(\d+)\s*<', box)
        done = "map-won" in box or "map-lost" in box
        out["maps"].append({"map": strip_html(nm.group(1)), "teams": tn[:2],
                            "score": [int(sl.group(1)), int(sr.group(1))] if sl and sr and done else None})
    j = b.find("match-result-wrapper-tabs")
    if j >= 0:
        tabs = dict(re.findall(r'class="tabs-tab[^"]*" data-tab-id="(\d+)"[^>]*>([^<]+)<', b[j:j + 3000]))
        for part in re.split(r'data-tab-content-id="', b[j:])[1:]:
            tid = re.match(r"(\d+)", part)
            name = strip_html(tabs.get(tid.group(1), "")) if tid else ""
            if not name:
                continue
            teams = {}
            for tb in re.split(r'standard-box match-result-table', part)[1:3]:
                tnm = re.search(r'match-stat-team-name[^"]*">([^<]+)<', tb)
                rows = []
                for tr in re.findall(r"<tr>(.*?)</tr>", tb):
                    nk = re.search(r"<b>([^<]+)</b>", tr)
                    kd = re.search(r'match-stat-kd">\s*(\d+)\s*-\s*(\d+)', tr)
                    adr = re.search(r'match-stat-adr">\s*([\d.]+)', tr)
                    ka = re.search(r'match-stat-kast">\s*([\d.]+)%', tr)
                    rt = re.search(r'match-stat-rating">\s*([\d.]+)', tr)
                    if nk and kd:
                        rows.append([strip_html(nk.group(1)).strip(), int(kd.group(1)), int(kd.group(2)),
                                     float(adr.group(1)) if adr else 0.0, round(float(ka.group(1))) if ka else 0,
                                     float(rt.group(1)) if rt else 0.0])
                if tnm and rows:
                    teams[strip_html(tnm.group(1))] = sorted(rows, key=lambda r: -r[5])
            if teams:
                out["stats"]["*" if name.lower().startswith("all") else name] = teams
    return out


D2_STATS_F = CACHE / "d2_stats.json"
d2_stats: dict = load_json(D2_STATS_F, {})  # id матча dust2 → {date, slug, teams, maps, stats, done, t}: статистика HLTV (Rating 3.0)
D2_STATS_NEW = int(os.environ.get("D2_STATS_NEW", "400"))  # новых страниц матчей за сбор (dust2 — раз в секунду, отказов не было)
_d2s_new = [0]


def d2_store(mid, slug: str | None, date: str | None, b: str) -> dict | None:
    """Разбор страницы матча dust2 (b — html с одинарными пробелами) в архив статистики: счёт карт и таблицы игроков
    (Rating 3.0, K-D, ADR, KAST) по каждой карте и по серии. Доигранный матч хранится навсегда."""
    R = d2_parse_result(b)
    if not R["stats"]:
        return None
    tn = next((m["teams"] for m in R["maps"] if len(m.get("teams") or []) == 2), None) or list((R["stats"].get("*") or {}).keys())[:2]
    need = len(R["maps"]) // 2 + 1 if R["maps"] else 1
    wins = {}
    for m in R["maps"]:
        if m.get("score") and len(m.get("teams") or []) == 2:
            w = m["teams"][0] if m["score"][0] > m["score"][1] else m["teams"][1]
            wins[w] = wins.get(w, 0) + 1
    e = {"date": date, "slug": slug, "teams": tn, "maps": R["maps"], "stats": R["stats"], "t": iso(NOW),
         "done": bool(wins) and max(wins.values()) >= need and all(R["stats"].get(m["map"]) for m in R["maps"] if m.get("score"))}
    d2_stats[str(mid)] = e
    return e


def d2_stats_sync() -> None:
    """Страницы прошедших матчей из ленты dust2 (последний месяц), которых нет в архиве: статистика игроков HLTV.
    Один раз на матч (недоигранный/без таблиц — повтор через 6 ч)."""
    n = 0
    for mt in d2_recent_matches():
        e = d2_stats.get(str(mt["id"]))
        # недоигранный в архиве: свежий матч (сутки) — повтор через 20 мин, иначе через 6 ч
        # (25.11: BC.Game–CW и NIP–Liquid записались по ходу матча, и итоги 6 часов показывали статистику bo3)
        fresh = (parse_iso(mt.get("date")) or NOW) > NOW - timedelta(hours=24)
        if e and (e.get("done") or (parse_iso(e.get("t")) or NOW) > NOW - timedelta(minutes=20 if fresh else 360)):
            continue
        if _d2s_new[0] >= D2_STATS_NEW or _d2_blocked[0]:
            break
        _d2s_new[0] += 1
        h = d2_get(f"/matches/{mt['id']}/{mt['slug']}")
        if not h:
            continue
        b = re.sub(r"\s+", " ", h)
        try:
            if d2_store(mt["id"], mt["slug"], mt.get("date"), b):
                n += 1
            if f"match:{mt['id']}" not in veto_cache:  # заодно вето — тем же запросом
                steps = d2_parse_veto(b)
                if steps:
                    veto_cache[f"match:{mt['id']}"] = {"date": mt.get("date"), "steps": steps}
        except Exception as ex:
            warn(f"dust2 статистика {mt['id']}: {ex!r}")
    print(f"dust2: статистика матчей — новых {n}, всего в архиве {len(d2_stats)}")


def _d2_teamkeys(name: str) -> set:
    n = name or ""
    return {k for k in (norm(n), norm(re.sub(r"(?i)^(the|team)\s+|\s+(team|esports|gaming|club|cs2?)$", "", n))) if len(k) >= 2}


def _d2_same(keys: set, x: str) -> bool:
    g = norm(x)
    ws = re.findall(r"[A-Za-z0-9]+", x or "")
    ini = norm("".join(w[0] for w in ws)) if len(ws) >= 2 else ""  # NIP = Ninjas in Pyjamas
    return bool(g) and any(k == g or k == ini or (min(len(k), len(g)) >= 3 and (k in g or g in k)) for k in keys)


def d2_find_stats(names: list, date: str | None):
    """Матч из архива dust2 для двух команд и даты (±36 ч): (запись, порядок) — порядок[i] = название команды i у dust2."""
    d0 = parse_iso(date)
    if len(names) != 2 or not all(names) or not d0:
        return None, None
    ka, kb = _d2_teamkeys(names[0]), _d2_teamkeys(names[1])
    best = None
    for e in d2_stats.values():
        ed = parse_iso(e.get("date"))
        if not ed or abs((ed - d0).total_seconds()) > 36 * 3600 or len(e.get("teams") or []) != 2:
            continue
        t0, t1 = e["teams"]
        if _d2_same(ka, t0) and _d2_same(kb, t1):
            o = [t0, t1]
        elif _d2_same(ka, t1) and _d2_same(kb, t0):
            o = [t1, t0]
        else:
            continue
        dt = abs((ed - d0).total_seconds())
        if not best or dt < best[0]:
            best = (dt, e, o)
    return (best[1], best[2]) if best else (None, None)


def d2_enrich(sd: dict) -> None:
    """Статистика игроков серии — с dust2 (Rating 3.0 HLTV) вместо bo3, где матч есть в архиве; счёт — где у bo3 пусто."""
    names = [(t or {}).get("name") for t in sd.get("teams") or []]
    e, o = d2_find_stats(names, sd.get("date"))
    if not e:
        return
    st = e.get("stats") or {}
    def pair(tab):
        if not tab:
            return None
        rows = [tab.get(o[0]), tab.get(o[1])]
        return rows if all(rows) else None
    any_map = False
    for g in sd.get("maps") or []:
        tab = st.get(g.get("map")) or next((v for k, v in st.items() if norm(k) == norm(g.get("map"))), None)
        pr = pair(tab)
        if pr:
            g["players"], g["src"] = pr, "dust2"
            any_map = True
        if not g.get("score"):
            mm = next((m for m in e.get("maps") or [] if norm(m.get("map")) == norm(g.get("map")) and m.get("score")), None)
            if mm and len(mm.get("teams") or []) == 2:
                sc = mm["score"] if mm["teams"][0] == o[0] else [mm["score"][1], mm["score"][0]]
                g["score"], g["winner"] = sc, 0 if sc[0] > sc[1] else 1
    allp = pair(st.get("*"))
    if allp:
        sd["players"] = allp
    if any_map and all(g.get("src") == "dust2" for g in sd.get("maps") or [] if g.get("players")):
        sd["src"] = "dust2"


def d2_player_stats(team: dict, days: int = 90) -> list[dict]:
    """Статистика игроков команды за период по архиву dust2 (Rating 3.0 HLTV): по каждой сыгранной карте."""
    keys = set()
    for x in (team.get("name"), team.get("acronym")):
        keys |= _d2_teamkeys(x or "")
    if not keys:
        return []
    roster = {norm(p.get("nick")): p.get("nick") for p in team.get("players") or []}
    roster.update({leet(k): v for k, v in list(roster.items())})
    agg: dict = {}
    first = None
    for e in d2_stats.values():
        ed = parse_iso(e.get("date"))
        if not ed or ed < NOW - timedelta(days=days):
            continue
        tn = next((t for t in e.get("teams") or [] if _d2_same(keys, t)), None)
        if not tn:
            continue
        for mp, tab in (e.get("stats") or {}).items():
            if mp == "*" or not tab.get(tn):
                continue
            first = min(first or ed, ed)
            for r in tab[tn]:
                k = norm(r[0])
                k = k if k in roster else (nick_find(r[0], roster) or k)  # Techno (dust2) ↔ Techno4K (состав)
                if roster and k not in roster:
                    continue
                a = agg.setdefault(k, {"nick": roster.get(k, r[0]), "maps": 0, "k": 0, "d": 0, "adr": 0.0, "kast": 0.0, "r": 0.0, "per_map": {}})
                a["maps"] += 1
                a["k"] += r[1]; a["d"] += r[2]; a["adr"] += r[3]; a["kast"] += r[4]; a["r"] += r[5]
                pm = a["per_map"].setdefault(mp, [0, 0.0])
                pm[0] += 1
                pm[1] += r[5]
    out = []
    for a in agg.values():
        n = a["maps"] or 1
        best = sorted(((mp, v[1] / v[0], v[0]) for mp, v in a["per_map"].items() if v[0] >= 3), key=lambda t: -t[1])
        out.append({"nick": a["nick"], "maps": a["maps"], "rating": round(a["r"] / n, 2), "kd": round(a["k"] / a["d"], 2) if a["d"] else None,
                    "adr": round(a["adr"] / n, 1), "kast": round(a["kast"] / n), "best_map": best[0][0] if best else None,
                    "worst_map": best[-1][0] if len(best) > 1 else None, "src": "dust2",
                    "days": max(1, (NOW - first).days) if first else None})
    out.sort(key=lambda x: -x["rating"])
    return out


def _d2_side(name: str, teams: list) -> int | None:
    """Индекс нашей команды (по названию/аббревиатуре) для названия команды с dust2."""
    k = norm(name)
    if not k:
        return None
    for i, t in enumerate(teams[:2]):
        for x in (t.get("name"), t.get("acronym"), re.sub(r"(?i)^(the|team)\s*|\s+(team|esports|gaming|club)$", "", t.get("name") or "")):
            g = norm(x)
            if g and (g == k or (min(len(g), len(k)) >= 4 and (g in k or k in g))):
                return i
    return None


def d2_fill_series(d: dict) -> bool:
    """Счёт и статистику игроков с dust2 (d["d2_res"]) — в серию идущего матча, где у bo3 их ещё нет.
    Если bo3 серию ещё не отдал — серия «d2-<id>» по нашей карточке. Возвращает True, если карточка изменилась."""
    R = d.get("d2_res") or {}
    if not R.get("maps") or len(d.get("teams") or []) != 2:
        return False
    sid = d.get("cur_sid")
    S = (d.get("series") or {}).get(sid) if sid else None
    if not S:
        if not any(x.get("score") for x in R["maps"]):
            return False
        sid = f"d2-{R.get('id')}"
        S = (d.get("series") or {}).get(sid) or {
            "id": sid, "date": d.get("begin_at"), "bo": d.get("bo"), "tournament": (d.get("tournament") or {}).get("name") if isinstance(d.get("tournament"), dict) else d.get("tournament"),
            "teams": [{"name": t.get("name"), "acronym": t.get("acronym"), "score": None, "logo": t.get("image")} for t in d["teams"]],
            "winner": None, "maps": [], "players": None, "src": "dust2"}
    before = json.dumps(S, sort_keys=True)
    st = S.get("teams") or []
    def rows_for(tabl):
        if not tabl:
            return None
        got = [None, None]
        left = []
        for tn, rows in tabl.items():
            j = _d2_side(tn, st)
            if j is not None and got[j] is None:
                got[j] = rows
            else:
                left.append(rows)
        # 12.12: dust2 пишет «1win», bo3 — «1w Team», у нас — «THE ONE»: одна команда узналась — вторая та, что осталась
        if len(tabl) == 2 and sum(1 for x in got if x) == 1 and len(left) == 1:
            got[got.index(None)] = left[0]
        return got if all(got) else None
    for x in R["maps"]:
        if not x.get("score"):
            continue
        a, b2 = (_d2_side(n, st) for n in (x.get("teams") or ["", ""])[:2]) if len(x.get("teams") or []) == 2 else (None, None)
        if a is None and b2 is not None:
            a = 1 - b2
        if a is None:
            continue
        sc = list(x["score"]) if a == 0 else [x["score"][1], x["score"][0]]
        g = next((q for q in S["maps"] if norm(q.get("map")) == norm(x["map"])), None)
        if not g:
            g = {"map": x["map"], "score": None, "winner": None, "sides": None, "players": None}
            S["maps"].append(g)
        if not g.get("score"):
            g["score"] = sc
            g["winner"] = 0 if sc[0] > sc[1] else 1
        # 12.12, владелец: свежие таблицы — Rating 3.0 HLTV с dust2, даже если у bo3 уже есть свои (старый рейтинг)
        rows = rows_for(R["stats"].get(x["map"]) or next((v for k2, v in R["stats"].items() if norm(k2) == norm(x["map"])), None))
        if rows:
            g["players"], g["src"] = rows, "dust2"
    all_rows = rows_for(R["stats"].get("*"))
    if all_rows:
        S["players"] = all_rows
    elif S.get("players") and any(g.get("src") == "dust2" for g in S["maps"]) and S.get("src") != "dust2":
        S["players"] = None  # сводка bo3 по серии — старый рейтинг; соберём из карт dust2 ниже
    if not S.get("players"):  # во время матча вкладки «All maps» у dust2 ещё нет — сводка по сыгранным картам
        pm = [g["players"] for g in S["maps"] if g.get("players")]
        if pm:
            agg = []
            for j in (0, 1):
                acc: dict = {}
                for pl in pm:
                    for r in pl[j]:
                        a = acc.setdefault(r[0], [r[0], 0, 0, 0.0, 0.0, 0.0, 0])
                        a[1] += r[1]; a[2] += r[2]; a[3] += r[3]; a[4] += r[4]; a[5] += r[5]; a[6] += 1
                agg.append(sorted(([a[0], a[1], a[2], round(a[3] / a[6], 1), round(a[4] / a[6]), round(a[5] / a[6], 2)] for a in acc.values()), key=lambda r: -r[5]))
            S["players"] = agg
    if S.get("src") == "dust2":
        w = [sum(1 for g in S["maps"] if g.get("winner") == j) for j in (0, 1)]
        S["teams"][0]["score"], S["teams"][1]["score"] = w
    if json.dumps(S, sort_keys=True) == before and d.get("cur_sid") == sid:
        return False
    d.setdefault("series", {})[sid] = S
    d["cur_sid"] = sid
    return True


def d2_upcoming() -> list[dict]:
    """Ближайшие матчи с dust2.us /matches (одна страница): id, slug, время начала (как на HLTV), команды."""
    h = d2_get("/matches")
    if not h:
        return []
    b = re.sub(r"\s+", " ", h)
    out, seen = [], set()
    for blk in re.split(r'<div class="match-list-component|<div class="match text-ellipsis', b)[1:]:
        mm = re.search(r'href="/matches/(\d+)/([^"#?]+)"', blk)
        if not mm:
            continue
        if mm.group(1) in seen:
            continue
        seen.add(mm.group(1))
        dd = re.search(r'data-date="(\d{12,})"', blk)
        teams = list(dict.fromkeys(re.findall(r'match-team-name[^"]*">([^<]+)<', blk)
                                   or re.findall(r'class="team-logo[^"]*" title="([^"]+)"', blk)
                                   or re.findall(r'<img alt="([^"]+)"[^>]*class="team-logo', blk)))
        ph = re.findall(r'team-placeholder">([^<]+)<', blk)
        out.append({"id": mm.group(1), "slug": mm.group(2), "teams": [strip_html(x) for x in teams][:2], "ph": [strip_html(x) for x in ph],
                    "begin": iso(datetime.fromtimestamp(int(dd.group(1)) / 1000, tz=timezone.utc)) if dd else None})
    return out


def d2_find(lst: list[dict], teams: list[dict], begin: str | None) -> dict | None:
    # 24.11: у PandaScore «NIP» (короче 4 букв — только точное совпадение), у dust2 «Ninjas in Pyjamas» — вето NIP–M80 не нашлось.
    # Сверяем и с другим названием команды (`_alt`), и с первыми буквами названия у dust2
    def keys(t):
        return {k for x in (t.get("name"), t.get("_alt")) if x
                for k in (norm(x), norm(re.sub(r"(?i)^team |\s+(team|esports|gaming|club)$", "", x)))} | ({norm(t["acronym"])} if t.get("acronym") else set()) - {""}
    want = [keys(t) for t in teams]
    bt = parse_iso(begin)
    for x in lst:
        got = [norm(n) for n in x.get("teams") or []] + [norm(x.get("slug"))] + \
              [norm("".join(w[0] for w in re.findall(r"[A-Za-z0-9]+", n))) for n in x.get("teams") or [] if len(re.findall(r"[A-Za-z0-9]+", n)) >= 2]
        ok = all(any(k == g or (len(k) >= 4 and k in g) or (len(g) >= 4 and g in k) for k in w for g in got) for w in want)
        if ok and len(want) == 1 and not x.get("ph"):
            ok = False  # у нас одна команда — ищем матч, где у dust2 тоже «победитель X/Y»
        xt = parse_iso(x.get("begin"))
        if ok and (not bt or not xt or abs((xt - bt).total_seconds()) < 14 * 3600):
            return x
    return None


def team_names_index(listing: list | None) -> dict:
    """norm(название/аббревиатура) → {name, acronym, image} по всем известным командам (список матчей и карточки)."""
    idx: dict = {}
    def put(t):
        if not t or not t.get("name"):
            return
        v = {"name": t["name"], "acronym": t.get("acronym"), "image": t.get("image")}
        for k in (t.get("name"), t.get("acronym"), re.sub(r"(?i)^(the|team)\s+", "", t.get("name") or "")):
            if norm(k):
                idx.setdefault(norm(k), v)
    for m in listing or (load_json(OUT / "matches.json", {}) or {}).get("matches") or []:
        for t in m.get("teams") or []:
            put(t)
    for f in (OUT / "match").glob("*.json"):
        for t in (load_json(f, {}) or {}).get("teams") or []:
            put(t)
    idx.setdefault("navi", idx.get("natusvincere"))
    return {k: v for k, v in idx.items() if v}


def tbd_opp(ph: str, idx: dict) -> dict | None:
    """«PARIVISION/NaVi winner» → кандидаты в соперники: {"kind": "winner"|"loser", "cands": [{name, acronym, image}]}."""
    m = re.match(r"(?i)^(.+?)\s+(winner|loser)$", (ph or "").strip())
    if not m or "/" not in m.group(1):
        return None
    cands = []
    for raw in m.group(1).split("/")[:2]:
        raw = raw.strip()
        c = idx.get(norm(raw)) or next((v for k, v in idx.items() if norm(raw) and (norm(raw) in k or k in norm(raw)) and min(len(k), len(norm(raw))) >= 3), None)
        cands.append(c or {"name": raw, "acronym": raw})
    return {"kind": m.group(2).lower(), "cands": cands}


def d2_sync(listing: list | None = None) -> None:
    """dust2.us: время начала матчей (как на HLTV) и вето перед матчем — как только команды его провели.
    1 запрос на список + по запросу на матч, который начинается в ближайшие 2 часа или уже идёт, пока вето нет."""
    lst = d2_upcoming()
    if not lst:
        return
    by_id = {str(x.get("id")): x for x in listing or []}
    names_idx = team_names_index(listing)
    n_t = n_v = n_m = 0
    for f in (OUT / "match").glob("*.json"):
        d = load_json(f, None)
        if not d or not d.get("teams") or (len(d["teams"]) != 2 and not d.get("tbd")):
            continue
        x = d2_find(lst, d["teams"], d.get("begin_at"))
        if not x and d.get("d2") and len(d["teams"]) == 2:
            x = {"id": d["d2"]["id"], "slug": d["d2"]["slug"]}  # матч уже ушёл из списка dust2 — страница та же
        if not x:
            continue
        ch = False
        if len(d["teams"]) == 2 and (d.get("d2") or {}).get("id") != x["id"]:
            d["d2"] = {"id": x["id"], "slug": x["slug"]}; ch = True
        if d.get("tbd") and x.get("ph"):
            opp = tbd_opp(x["ph"][0], names_idx)
            if opp and opp != d.get("opp"):
                d["opp"] = opp; ch = True
                if str(d.get("id")) in by_id:
                    by_id[str(d.get("id"))]["opp"] = opp
        if x.get("begin") and x["begin"] != d.get("begin_at") and not d.get("veto_now"):
            d["begin_at"] = x["begin"]; ch = True; n_t += 1
            if str(d.get("id")) in by_id:
                by_id[str(d.get("id"))]["begin_at"] = x["begin"]
        bt = parse_iso(d.get("begin_at"))
        need = int(d.get("bo") or 3)
        have = len([s0 for s0 in (d.get("veto_now") or {}).get("steps") or [] if s0.get("act") in ("pick", "decider")])
        R0 = d.get("d2_res") or {}
        # 03.12: вето перечитываем, пока не все 7 шагов или у бана/пика нет команды — раньше останавливались на пиках,
        # и баны оставались неполными (владелец: «не всегда полные баны от обеих команд»)
        vs0 = (d.get("veto_now") or {}).get("steps") or []
        vfull = len(vs0) >= 7 and all(s0.get("team") for s0 in vs0 if s0.get("act") != "decider")
        # 25.11: матч начался — LIVE сразу, а не со следующим сбором статистики (Wildcard–Lynn: уже 1:4, а у нас «09:00»)
        if bt and bt <= NOW < bt + timedelta(hours=8) and d.get("status") in (None, "", "not_started") and len(d.get("teams") or []) == 2 \
                and (have >= need or R0.get("maps") or NOW - bt > timedelta(minutes=5)):
            d["status"] = "running"; ch = True
            if str(d.get("id")) in by_id:
                by_id[str(d.get("id"))]["status"] = "running"
        # пока матч идёт — каждый проход: счёт доигранных карт и статистика игроков по ним (dust2 даёт сразу после карты)
        live = (bt and NOW - timedelta(hours=8) < bt <= NOW and len(d["teams"]) == 2
                and not (R0.get("maps") and all(m0.get("score") for m0 in R0["maps"][:need])
                         and all(R0.get("stats", {}).get(m0["map"]) for m0 in R0["maps"] if m0.get("score"))))
        if bt and ((NOW - timedelta(hours=4) < bt < NOW + timedelta(hours=2) and not vfull) or live):
            h = d2_get(f"/matches/{x['id']}/{x['slug']}")
            b0 = re.sub(r"\s+", " ", h) if h else ""
            steps = d2_parse_veto(b0) if b0 else []
            nv = lambda z: (sum(1 for s0 in z if s0.get("act") != "decider" and s0.get("team")), len(z))
            if steps and not vfull and nv(steps) >= nv(vs0) and steps != vs0:
                d["veto_now"] = {"steps": steps, "t": iso(NOW), "src": "dust2.us"}; ch = True; n_v += 1
            if b0 and live:
                R = d2_parse_result(b0)
                R["id"] = x["id"]
                if any(m0.get("score") for m0 in R["maps"]) and json.dumps(R, sort_keys=True) != json.dumps(R0, sort_keys=True):
                    d["d2_res"] = R; ch = True; n_m += 1
                    d["live_t"] = iso(NOW)
                if d2_fill_series(d):
                    ch = True
                    d["live_t"] = iso(NOW)
        # серия решена по счёту карт dust2 — матч доигран: LIVE снимаем и из списка ближайших убираем
        # (26.11: Wildcard–CW кончился 2:1, Wildcard уже стоял на завтра, а у нас висел LIVE — PandaScore отстаёт)
        wins = {}
        for m0 in (d.get("d2_res") or {}).get("maps") or []:
            sc, tm = m0.get("score"), m0.get("teams") or []
            if sc and len(tm) == 2 and sc[0] != sc[1] and max(sc) >= 13:
                w = tm[0] if sc[0] > sc[1] else tm[1]
                wins[w] = wins.get(w, 0) + 1
        if wins and max(wins.values()) >= need // 2 + 1 and d.get("status") != "finished":
            d["status"] = "finished"; d["live_t"] = iso(NOW); ch = True
            if str(d.get("id")) in by_id:
                by_id[str(d.get("id"))]["status"] = "finished"
        if ch:
            save_json(f, d)
    print(f"dust2: матчей в списке {len(lst)}, время поправлено {n_t}, вето перед матчем {n_v}, счёт/статистика карт {n_m}")


def live_series_sync() -> None:
    """Идущие матчи: сыгранные карты со статистикой игроков (bo3.gg) — в карточку, для блока «Вето».
    Каждые 5 минут вместе с вето dust2 — кнопка «статистика» на карте появляется вскоре после её конца."""
    n = 0
    for f in (OUT / "match").glob("*.json"):
        d = load_json(f, None)
        if not d or d.get("tbd") or len(d.get("teams") or []) != 2:
            continue
        bt = parse_iso(d.get("begin_at"))
        if not bt or not (NOW - timedelta(hours=8) < bt < NOW + timedelta(minutes=10)):
            continue  # и доигранный (по dust2) — статистика последней карты приходит позже
        bids = [t.get("bo3_id") for t in d["teams"]]
        if not all(bids):
            continue
        res = []
        for stt in ("current", "finished"):  # по одному статусу: перечисление через запятую bo3 отдаёт пусто
            try:
                res += bo3("/matches", {"page[limit]": 10, "filter[matches.status][in]": stt, "sort": "-start_date",
                                        "filter[matches.team_ids][overlap]": bids[0]}).get("results") or []
            except Exception as e:
                warn(f"bo3 идущий матч {f.stem}: {e!r}")
            if any({x.get("team1_id"), x.get("team2_id")} == set(bids) for x in res):
                break
        m = next((x for x in res if {x.get("team1_id"), x.get("team2_id")} == set(bids)
                  and abs(((parse_iso(x.get("start_date")) or bt) - bt).total_seconds()) < 12 * 3600), None)
        if not m:
            continue
        sd = series_detail(m)
        if not sd or not sd.get("maps"):
            continue
        for j, tid in enumerate((m.get("team1_id"), m.get("team2_id"))):  # в списке матчей bo3 нет названий команд — берём из карточки
            ct = next((t for t in d["teams"] if t.get("bo3_id") == tid), None)
            if ct and j < len(sd.get("teams") or []) and not sd["teams"][j].get("name"):
                sd["teams"][j].update({"name": ct.get("name"), "acronym": ct.get("acronym"), "logo": sd["teams"][j].get("logo") or ct.get("image")})
        old = (d.get("series") or {}).get(str(m["id"])) or {}
        if (d.get("veto_now") or {}).get("steps"):
            sd["veto"] = [{"team": x.get("team"), "act": x.get("act"), "map": x.get("map")} for x in d["veto_now"]["steps"]]
        elif old.get("veto"):
            sd["veto"] = old["veto"]
        d2s = d.get("cur_sid") if str(d.get("cur_sid") or "").startswith("d2-") else None
        prev_cur = d.get("cur_sid")
        d.setdefault("series", {})[str(m["id"])] = sd
        d["cur_sid"] = str(m["id"])
        d2_fill_series(d)  # карты, по которым у bo3 ещё нет счёта/статистики, — с dust2
        sd = d["series"][str(m["id"])]
        if json.dumps(old.get("maps"), sort_keys=True) == json.dumps(sd.get("maps"), sort_keys=True) and prev_cur == str(m["id"]):
            continue
        if d2s:
            d["series"].pop(d2s, None)  # серия bo3 появилась — временная dust2-серия больше не нужна
        d["live_t"] = iso(NOW)  # по этой метке сохранение не затрёт свежие карты старой карточкой
        save_json(f, d)
        n += 1
    print(f"Идущие матчи: обновлено сыгранных карт в карточках — {n}")


def build_veto(teams: list[dict]) -> dict | None:
    """По каждой команде: что пикает, что банит первым и вообще, по последним матчам; плюс вероятный маппул."""
    res = []
    for t in teams:
        hreal = hltv_team_for(t)
        ht = hreal or {"name": t.get("name") or ""}
        mlist = team_veto_matches(t, hreal)
        if not mlist:
            res.append(None)
            continue
        picks, bans, first_bans, n, deciders = {}, {}, {}, 0, {}
        wp, wb, wf, wn, vs = {}, {}, {}, 0.0, {}  # то же с весом свежести (полураспад 60 дней) и пики против конкретных соперников
        for mt in mlist[:VETO_MATCHES]:
            v = hltv_veto(mt)
            if not v or not v.get("steps"):
                continue
            vd = parse_iso(v.get("date"))
            if vd and vd < NOW - timedelta(days=STATS_WINDOW_DAYS):
                continue  # только последние 3 месяца
            names = veto_names(t, hreal) | ({norm(ht["name"]), norm(t.get("name")), norm(t.get("acronym"))} - {""})
            mine = [s for s in v["steps"] if s["team"] and (norm(s["team"]) in names
                                                             or any(len(x) >= 3 and (x in norm(s["team"]) or norm(s["team"]) in x) for x in names))]
            if not mine:
                continue
            n += 1
            w = 0.5 ** (max(0, (NOW - vd).days) / 60) if vd else 0.5
            wn += w
            opp = next((norm(s["team"]) for s in v["steps"] if s["team"] and s not in mine), "")
            for i, s in enumerate(mine):
                tgt = wp if s["act"] == "pick" else wb
                tgt[s["map"]] = tgt.get(s["map"], 0) + w
                if s["act"] == "ban" and i == 0:
                    wf[s["map"]] = wf.get(s["map"], 0) + w
                if s["act"] == "pick" and opp:
                    vs.setdefault(opp, {})[s["map"]] = vs.setdefault(opp, {}).get(s["map"], 0) + 1
            for s in v["steps"]:
                if s["act"] == "decider":
                    deciders[s["map"]] = deciders.get(s["map"], 0) + 1
            for i, s in enumerate(mine):
                tgt = picks if s["act"] == "pick" else bans
                tgt[s["map"]] = tgt.get(s["map"], 0) + 1
                if s["act"] == "ban" and i == 0:
                    first_bans[s["map"]] = first_bans.get(s["map"], 0) + 1
        top = lambda d: sorted(d.items(), key=lambda x: -x[1])
        rate = lambda d: {k: round(v / wn, 3) for k, v in d.items()} if wn else {}
        res.append({"team": ht["name"], "matches": n, "picks": top(picks), "bans": top(bans), "first_bans": top(first_bans),
                    "deciders": top(deciders), "pr": rate(wp), "br": rate(wb), "fr": rate(wf), "vs": vs})
    if not any(res):
        return None
    # вероятный маппул: что каждая пикает чаще всего и при этом соперник это не банит постоянно
    pool = []
    if all(res):
        for i, r in enumerate(res):
            opp = res[1 - i]
            ob = dict(opp["bans"])
            for mp, c in r["picks"]:
                if ob.get(mp, 0) < max(2, opp["matches"] // 2) and mp not in [p["map"] for p in pool]:
                    pool.append({"map": mp, "by": i, "picks": c})
                    break
        all_bans = {}
        for r in res:
            for mp, c in r["bans"]:
                all_bans[mp] = all_bans.get(mp, 0) + c
        picked = {p["map"] for p in pool}
        maps_seen = {mp for r in res for mp, _ in r["picks"] + r["bans"] + r.get("deciders", [])}
        decider = sorted((mp for mp in maps_seen if mp not in picked), key=lambda mp: all_bans.get(mp, 0))
        if decider:
            pool.append({"map": decider[0], "by": None})
    return {"teams": res, "likely_pool": pool}

# ---------------------------------------------------------------- новости

def parse_date(s: str | None) -> datetime | None:
    if not s:
        return None
    try:
        d = email.utils.parsedate_to_datetime(s)
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except Exception:
        return parse_iso(s)


def strip_html(s: str) -> str:
    import html as _html
    s = re.sub(r"<[^>]+>", " ", s or "")
    s = _html.unescape(s)
    s = re.sub(r"&nbsp;|&#160;", " ", s)
    s = s.replace("&amp;", "&").replace("&quot;", '"').replace("&#39;", "'").replace("&lt;", "<").replace("&gt;", ">")
    return re.sub(r"\s+", " ", s).strip()


def parse_rss(raw: bytes, default_source: str) -> list[dict]:
    items = []
    try:
        root = ET.fromstring(raw)
    except ET.ParseError:
        return items
    for it in root.iter("item"):
        title = strip_html(it.findtext("title") or "")
        link = (it.findtext("link") or "").strip()
        src_el = it.find("source")
        source = (src_el.text or "").strip() if src_el is not None and src_el.text else default_source
        if source and title.endswith(" - " + source):
            title = title[: -len(source) - 3].strip()
        items.append({
            "title": title,
            "url": link,
            "source": source,
            "date": parse_date(it.findtext("pubDate")),
            "snippet": strip_html(it.findtext("description") or "")[:400],
        })
    return items


_feed_cache: dict[str, list] = {}


def fetch_feed(url: str, source: str) -> list[dict]:
    if url in _feed_cache:
        return _feed_cache[url]
    try:
        items = parse_rss(http_get(url, timeout=20), source)
    except Exception as e:
        warn(f"Лента {source}: {e}")
        items = []
    since = NOW - timedelta(days=NEWS_DAYS)
    items = [i for i in items if i["date"] and i["date"] >= since and i["title"]]
    _feed_cache[url] = items
    time.sleep(0.4)
    return items


_web_news_mem: list = []


def web_news() -> list[dict]:
    """Новости зарубежных сайтов (WEB_NEWS_FEEDS), накопленные за NEWS_DAYS."""
    if _web_news_mem:
        return _web_news_mem[0]
    f = CACHE / "web_news.json"
    store = load_json(f, {})
    n_new = 0
    for src, u in WEB_NEWS_FEEDS:
        for it in fetch_feed(u, src):
            if it.get("url") and it["url"] not in store:
                n_new += 1
            if it.get("url"):
                store[it["url"]] = {**it, "date": iso(it["date"])}
    cut = NOW - timedelta(days=NEWS_DAYS)
    keep, out = {}, []
    for k, v in store.items():
        try:
            d = datetime.fromisoformat(str(v.get("date")).replace("Z", "+00:00"))
        except Exception:
            continue
        if d >= cut:
            keep[k] = v
            out.append({**v, "date": d})
    save_json(f, keep)
    print(f"Зарубежные новости: в запасе {len(out)}, новых {n_new}")
    _web_news_mem.append(out)
    return out


def google_news(query: str, lang: str) -> list[dict]:
    q = f"{query} when:{NEWS_DAYS}d"
    if lang == "ru":
        params = {"q": q, "hl": "ru", "gl": "RU", "ceid": "RU:ru"}
    else:
        params = {"q": q, "hl": "en-US", "gl": "US", "ceid": "US:en"}
    return fetch_feed("https://news.google.com/rss/search?" + urllib.parse.urlencode(params), "Google News")


CS_CONTEXT = re.compile(
    r"\bCS ?2\b|\bCS:?GO\b|\bCS\b|Counter[- ]Strike|\bКС ?2?\b|контр-?страйк\w*|\bHLTV\b|\bIEM\b|\bBLAST\b|\bPGL\b|\bESL\b|\bmajor\b|мейджор"
    r"|\bAWP\b|\bIGL\b|капитан|снайпер|roster|состав|transfer|трансфер",
    re.IGNORECASE)
CS_SOURCES = {"hltv", "cybersport.ru", "dust2.us", "dust2.com.br", "bo3.gg", "esports.gg", "dexerto", "egamersworld",
              "escorenews", "cyber.sports.ru", "sports.ru", "championat", "offstage.ru", "vpesports", "esportsinsider",
              "hotspawn", "dust2", "gamespot", "pcgamer", "esports.net", "thespike", "gosugamers", "liquipedia"}
OTHER_GAMES = re.compile(
    r"\b(MLBB|Mobile Legends|Dota|Дот[аеуыо]\w*|The International|DreamLeague|Riyadh Masters|ESL One|Wallachia|BetBoom Dacha"
    r"|Valorant|Валорант\w*|League of Legends|\bLoL\b|PUBG|Fortnite|Apex|Rainbow Six|\bR6\b|Overwatch"
    r"|Rocket League|Call of Duty|\bCoD\b|Standoff|Стандофф\w*|Deadlock|Marvel Rivals|EA FC|FIFA|Free Fire|StarCraft"
    r"|Tekken|Hearthstone|World of Tanks|Мир танков|Warface|Brawl Stars|Clash|Fortnite|шахмат\w*|Chess"
    r"|Phantom Blade|трейлер\w*|trailer|PS5|PlayStation|Xbox|Nintendo|релиз игры|game release)\b",
    re.IGNORECASE)
CS_STRICT = re.compile(r"\bCS ?2\b|\bCS:?GO\b|\bCS\b|Counter[- ]Strike|\bКС ?2?\b|контр-?страйк\w*|\bHLTV\b|\bIEM\b"
                       r"|\bBLAST\b|мейджор\w*|\bAWP\b|авп\w*", re.IGNORECASE)
# Посты «во время матча»: моменты, ход игры, голый счёт — это трансляция, а не новость.
LIVE_NOISE = re.compile(
    r"клатч\w*|clutch|квадр\w*|\bквад\w*|\bэйс\w*|\bace\b|\b[345]k\b|\b[12] ?(?:в|v|vs|на) ?[2-5]\b|ситуаци\w+ \d ?(?:в|v|на) ?\d|хайлайт\w*|highlight|"
    r"\bмомент\w*|\bклип\w*|\bclip\b|прямо сейчас|\blive\b|\bлайв\b|идёт матч|идет матч|"
    r"(?:перв|втор|трет)\w+ карт\w*|\bкарт[ау] (?:за|в пользу)|забира\w+ (?:карту|mirage|inferno|nuke|ancient|anubis|dust2|train|overpass|vertigo|cache)|"
    r"взял\w* (?:карту|mirage|inferno|nuke|ancient|anubis|dust2|train|overpass)|счёт по картам|\bmap ?[123]\b|"
    r"\b\d{1,2} ?[:\-–] ?\d{1,2}\b.{0,20}(?:раунд|по раундам|на карте)|по раундам|пистолет\w* раунд\w*|раунд\w* за \w+|"
    r"в (?:одной )?карте от|десайдер\w*|решающ\w+ (?:карт\w*|ancient|mirage|inferno|nuke|anubis|dust2|train|overpass)|переводят на|сравнива\w+ сч|камбэк\w*|камбек\w*|камбечил\w*|\bэко\b|эко-раунд\w*|форс\w*|минус (?:три|четыре|пять)|\b(?:с|со) \d{1,2} ?[:\-–] ?\d{1,2}\b|сравнял\w* сч[её]т|приемк\w*|приёмк\w*",
    re.IGNORECASE)
RESULT_ONLY = re.compile(r"(?:обыгра\w+|победил\w*|выигра\w+|проигра\w+|уступил\w*|разгроми\w+|вылете\w+)\b.{0,60}\b[0-3] ?[:\-–] ?[0-3]\b",
                         re.IGNORECASE)
HAS_SUBSTANCE = re.compile(r"[«\"“].{8,}[»\"”]|интервью|заяв\w+|рассказ\w+|признал\w*|ответил\w*|высказал\w*|трансфер\w*|"
                           r"подписал\w*|покинул\w*|замен\w+|скамейк\w+|аренд\w+|контракт\w*|слух\w*|инсайд\w*|травм\w*",
                           re.IGNORECASE)


# превью и анонсы конкретного матча («MOUZ vs. FURIA — скоро узнаем…», «Сегодня Falcons против NAVI», опросы «как думаете»):
# актуальны только до матча — через 12 часов матч уже сыгран
PREVIEW = re.compile(
    r"\bvs\.?\s*$|^\W*карты матча|(?:\bvs\b|против|матч\w*).{0,80}(?:сегодня|скоро|узнаем|начина\w+|достойн\w+|будем смотреть|"
    r"прогноз\w*|предстоящ\w+)|(?:сегодня|скоро|узнаем|начина\w+|будем смотреть).{0,80}(?:\bvs\b|против)|как думаете|кто (?:будет сильнее|пройд\w+|победит)",
    re.IGNORECASE)


def is_stale_preview(title: str, date) -> bool:
    t = title or ""
    if re.search(r"[«\"“].{8,}[»\"”]|интервью", t, re.IGNORECASE):
        return False  # цитаты и интервью остаются — их можно рассказать и после матча
    return bool(date and NOW - date > timedelta(hours=12) and PREVIEW.search(t))


def is_live_noise(text: str) -> bool:
    t = (text or "")[:400]
    if HAS_SUBSTANCE.search(t):
        return False
    return bool(LIVE_NOISE.search(t) or RESULT_ONLY.search(t))


NON_CS_SOURCES = re.compile(r"dota|dota2\.ru|valorant|lol|mlbb", re.IGNORECASE)
SPAM = re.compile(
    r"prediction|predictions|прогноз|ставк|коэффициент|\bodds\b|betting|букмекер|live stream|how to watch|где смотреть"
    r"|смотреть онлайн|прямая трансляция|live score|в режиме live|результаты? (матча )?онлайн|счёт онлайн|счет онлайн"
    r"|расписани\w*|schedule|когда игра\w*|когда (пройд|начн|смотреть)\w*|анонс\w*|превью|preview|match ?up|head to head"
    r"|^Матч\b|^Match\b|^Live:|\bvs\.? .+ \d{1,2} (ноября|октября|декабря|november|october|december)"
    r"|сегодня игра\w*|today'?s matches|матчи дня|день \d+ ?[:—-]|day \d+ (schedule|preview)",
    re.IGNORECASE)
COMMON_WORDS = {"try", "zone", "ice", "fire", "max", "flash", "ace", "one", "jack", "king", "magic", "hero", "legacy",
                "spirit", "liquid", "heroic", "complexity", "falcons", "aurora", "monte", "rare", "nemiga", "apeks",
                "sky", "fame", "mir", "boss", "chopper", "hunter", "techno", "snow", "smooya", "ex", "it", "im", "kyxsan"}

KIND_RULES = [
    ("интервью", r"interview|интервью|told|said|says|рассказал|заявил|признался|ответил|высказал|\""),
    ("трансфер", r"sign|signs|signed|join|joins|leave|leaves|bench|benched|transfer|roster|подписал|перешёл|перешел|покинул|скамейк|замен|трансфер|состав"),
    ("соцсети", r"tweet|twitter|\bX\b|post|stream|clip|reddit|instagram|соцсет|стрим|твит|пост|клип|ролик"),
    ("слухи", r"rumou?r|report:|reportedly|insider|слух|инсайд|по данным"),
    ("результат", r"beat|beats|defeat|win|wins|won|eliminat|advance|upset|обыграл|победил|вылетел|прош[её]л|разгромил|проиграл"),
]


def classify(title: str) -> str:
    for kind, rx in KIND_RULES:
        if re.search(rx, title, re.IGNORECASE):
            return kind
    return "новость"


def entity_re(word: str, case: bool) -> re.Pattern:
    return re.compile(r"(?<![\w])" + re.escape(word) + r"(?![\w])", 0 if case else re.IGNORECASE)


def is_ambiguous(nick: str) -> bool:
    n = nick.lower()
    return len(nick) <= 3 or n in COMMON_WORDS or nick.isdigit() or (nick.islower() and nick.isalpha() and len(nick) <= 5)


def distinctive_nick(nick: str) -> bool:
    """Ник, который не спутать с обычным словом: есть цифры или заглавные внутри (m0NESY, Boombl4, NiKo, XANTARES)."""
    return bool(re.search(r"\d", nick)) or bool(re.search(r"[a-z][A-Z]", nick)) or (nick.isupper() and len(nick) >= 5)


def item_key(it: dict) -> str:
    n = re.sub(r"\W+", "", it["title"].lower())[:120]
    return hashlib.sha1(n.encode()).hexdigest()[:16]


def has_cyrillic(s: str) -> bool:
    return bool(re.search(r"[а-яё]", s, re.IGNORECASE))


LANG_RU = {"en": "английского", "pt": "португальского", "es": "испанского", "de": "немецкого", "fr": "французского",
           "pl": "польского", "uk": "украинского", "tr": "турецкого", "da": "датского", "sv": "шведского", "fi": "финского",
           "cs": "чешского", "sk": "словацкого", "zh-CN": "китайского", "zh": "китайского", "ko": "корейского",
           "ja": "японского", "it": "итальянского", "nl": "нидерландского", "no": "норвежского", "ro": "румынского",
           "hu": "венгерского", "lt": "литовского", "lv": "латышского", "et": "эстонского", "kk": "казахского",
           "mn": "монгольского", "be": "белорусского", "bg": "болгарского", "sr": "сербского", "hr": "хорватского",
           "id": "индонезийского", "vi": "вьетнамского", "th": "тайского", "ar": "арабского", "he": "иврита"}


def _gtx(text: str) -> tuple[str, str] | None:
    url = "https://translate.googleapis.com/translate_a/single?" + urllib.parse.urlencode(
        {"client": "gtx", "sl": "auto", "tl": "ru", "dt": "t", "q": text})
    data = json.loads(http_get(url, timeout=20))
    ru = "".join(part[0] for part in data[0] if part and part[0]).strip()
    lang = data[2] if len(data) > 2 and isinstance(data[2], str) else ""
    stats["translations"] += 1
    time.sleep(0.3)
    return ru, lang


def translate_keep(text: str, keep: list[str]) -> tuple[str | None, str | None]:
    """Перевод, при котором ники и названия команд остаются как есть (Legacy не станет «Наследием»)."""
    if not text or not keep:
        return translate_ex(text)
    marks = {}
    t = text
    for i, name in enumerate(sorted({k for k in keep if k and len(k) >= 2}, key=len, reverse=True)):
        rx = re.compile(r"(?<![\w])" + re.escape(name) + r"(?![\w])", re.IGNORECASE)
        if rx.search(t):
            mark = f"ZQ{i}X"
            marks[mark] = name
            t = rx.sub(mark, t)
    ru, lang = translate_ex(t)
    if ru:
        for mark, name in marks.items():
            ru = re.sub(re.escape(mark), name, ru, flags=re.IGNORECASE)
    return ru, lang


def translate_ex(text: str) -> tuple[str | None, str | None]:
    """(перевод на русский или None, если уже русский; код исходного языка)."""
    if not text:
        return None, None
    if has_cyrillic(text) and not re.search(r"[іїєґў]", text, re.IGNORECASE):
        return None, "ru"
    k = hashlib.sha1(text.encode()).hexdigest()[:16]
    c = tr_cache.get(k)
    if c and "lang" in c:
        return c["ru"], c["lang"]
    try:
        parts, lang = [], ""
        # длинный текст переводим кусками по предложениям
        chunk = ""
        for sent in re.split(r"(?<=[.!?])\s+", text):
            if len(chunk) + len(sent) > 1500 and chunk:
                r = _gtx(chunk)
                parts.append(r[0]); lang = lang or r[1]
                chunk = ""
            chunk += (" " if chunk else "") + sent
        if chunk:
            r = _gtx(chunk)
            parts.append(r[0]); lang = lang or r[1]
        ru = " ".join(parts).strip()
    except Exception as e:
        warn(f"Перевод: {e!r}")
        return None, None
    if lang == "ru":
        ru = None
    tr_cache[k] = {"ru": ru, "lang": lang, "t": iso(NOW)}
    return ru, lang


def translate(text: str) -> str | None:
    return translate_ex(text)[0]


# ---------------------------------------------------------------- статья: ссылка на оригинал и описание

ART_CACHE_F = CACHE / "articles.json"
DEDUP_CACHE_F = CACHE / "news_dedup.json"
dedup_cache: dict = load_json(DEDUP_CACHE_F, {})
art_cache: dict = load_json(ART_CACHE_F, {})
ART_NEW_LIMIT = 40           # сколько новых ссылок Google News раскрывать за запуск (Google ограничивает частоту)
_art_new = [0]


def gnews_decode(url: str) -> str | None:
    """Достаёт настоящую ссылку на статью из ссылки Google News."""
    m = re.search(r"news\.google\.com/(?:rss/)?articles/([^?/]+)", url)
    if not m:
        return url
    gid = m.group(1)
    try:
        html = http_get(f"https://news.google.com/articles/{gid}?hl=en-US&gl=US&ceid=US:en", timeout=20).decode("utf-8", "replace")
        sg = re.search(r'data-n-a-sg="([^"]+)"', html)
        ts = re.search(r'data-n-a-ts="([^"]+)"', html)
        if not (sg and ts):
            return None
        inner = ('["garturlreq",[["X","X",["X","X"],null,null,1,1,"US:en",null,1,null,null,null,null,null,0,1],'
                 '"X","X",1,[1,1,1],1,1,null,0,0,null,0],"%s",%s,"%s"]' % (gid, ts.group(1), sg.group(1)))
        body = "f.req=" + urllib.parse.quote(json.dumps([[["Fbv4je", inner]]]))
        req = urllib.request.Request("https://news.google.com/_/DotsSplashUi/data/batchexecute", data=body.encode(),
                                     method="POST", headers={"User-Agent": UA,
                                                             "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8"})
        with _urlopen(req, timeout=20) as r:
            txt = r.read().decode("utf-8", "replace")
        for chunk in txt.split("\n"):
            chunk = chunk.strip()
            if not chunk.startswith("[["):
                continue
            try:
                arr = json.loads(chunk)
                for row in arr:
                    if isinstance(row, list) and len(row) > 2 and row[1] == "Fbv4je" and row[2]:
                        res = json.loads(row[2])
                        if isinstance(res, list) and len(res) > 1 and str(res[1]).startswith("http"):
                            return res[1]
            except Exception:
                continue
    except urllib.error.HTTPError as e:
        if e.code == 429:
            _art_new[0] = ART_NEW_LIMIT  # Google просит притормозить — остальное в следующий запуск
            warn("Google News: слишком часто, остальные ссылки раскроются в следующий запуск")
        else:
            warn(f"Google News ссылка: {e!r}")
    except Exception as e:
        warn(f"Google News ссылка: {e!r}")
    return None


def _meta(html: str, *names: str) -> str | None:
    for n in names:
        for pat in (r'<meta[^>]+(?:property|name)=["\']%s["\'][^>]*content=["\']([^"\']+)["\']' % re.escape(n),
                    r'<meta[^>]+content=["\']([^"\']+)["\'][^>]*(?:property|name)=["\']%s["\']' % re.escape(n)):
            m = re.search(pat, html, re.IGNORECASE)
            if m and m.group(1).strip():
                return strip_html(m.group(1))
    return None


# ---------------------------------------------------------------- GigaChat

GIGA_KEY = os.environ.get("GIGACHAT_KEY", "").strip()
GIGA_MODEL = os.environ.get("GIGACHAT_MODEL", "GigaChat-2")
GIGA_CA_URL = "https://gu-st.ru/content/lending/russian_trusted_root_ca_pem.crt"
_giga = {"token": None, "exp": 0.0, "ctx": None, "off": False}

# Дневные лимиты токенов, чтобы бесплатного пакета хватило на год:
# базовая модель 250 млн/год → 500 тыс./день, Max (картинки) 25 млн/год → 50 тыс./день.
GIGA_DAY_LIMIT = {"lite": int(os.environ.get("GIGA_DAY_LITE", "500000")), "max": int(os.environ.get("GIGA_DAY_MAX", "10000000")),  # Max — только имена; без дневной планки (05.11, решение владельца), ограничивает лишь пакет Сбера
                  "pro": int(os.environ.get("GIGA_DAY_PRO", "100000"))}
GIGA_USAGE_F = CACHE / "giga_usage.json"
giga_usage: dict = load_json(GIGA_USAGE_F, {})


GIGA_YEAR_DAYS = 365  # пакет токенов Сбера — на год (владелец 26.11): делим остаток поровну на оставшиеся дни


def giga_day_limit(kind: str) -> int:
    """Сколько токенов можно потратить сегодня: остаток пакета (GET /balance, раз в 6 ч) ÷ дней до конца пакета —
    так GigaChat хватает каждый день до конца года. Нет данных о пакете — прежние планки GIGA_DAY_LIMIT."""
    b = giga_usage.get("_bal") or {}
    if GIGA_KEY and not _giga["off"] and (parse_iso(b.get("t")) or NOW - timedelta(days=1)) < NOW - timedelta(hours=6) and not _giga.get("bal_try"):
        _giga["bal_try"] = True
        try:
            req = urllib.request.Request("https://gigachat.devices.sberbank.ru/api/v1/balance",
                                         headers={"Authorization": f"Bearer {giga_token()}", "Accept": "application/json"})
            with _urlopen(req, timeout=30, context=giga_ctx()) as r:
                v = {x.get("usage"): int(x.get("value") or 0) for x in json.loads(r.read()).get("balance") or []}
            b = {"t": iso(NOW), "v": v, "start": b.get("start") or iso(NOW)}
            giga_usage["_bal"] = b
            print("GigaChat: остаток пакета " + ", ".join(f"{k} {n / 1e6:.1f} млн" for k, n in v.items()))
        except Exception as e:
            warn(f"GigaChat остаток: {e!r}")
    v = b.get("v") or {}
    name = {"lite": "GigaChat", "pro": "GigaChat-Pro", "max": "GigaChat-Max"}.get(kind)
    if name in v and b.get("start"):
        end = (parse_iso(b["start"]) or NOW) + timedelta(days=GIGA_YEAR_DAYS)
        days = max(1.0, (end - NOW).total_seconds() / 86400)
        return int(v[name] / days)
    return GIGA_DAY_LIMIT[kind]


def giga_budget_ok(kind: str) -> bool:
    day = NOW.strftime("%Y-%m-%d")
    used = (giga_usage.get(day) or {}).get(kind, 0)
    if kind == "max" and GIGA_DAY_LIMIT["max"] >= 10_000_000:  # Max (имена) — без дневной планки (решение владельца 05.11)
        return True
    return used < giga_day_limit(kind)


def giga_spend(kind: str, tokens: int) -> None:
    day = NOW.strftime("%Y-%m-%d")
    d = giga_usage.setdefault(day, {})
    d[kind] = d.get(kind, 0) + int(tokens or 0)


def giga_ctx():
    if _giga["ctx"] is None:
        import ssl
        ctx = ssl.create_default_context()
        ca_file = CACHE / "russian_trusted_root_ca.pem"
        try:
            if not ca_file.exists():
                ca_file.write_bytes(http_get(GIGA_CA_URL, timeout=20))
            ctx.load_verify_locations(cadata=ca_file.read_text())
        except Exception as e:
            warn(f"GigaChat сертификат: {e!r}")
        _giga["ctx"] = ctx
    return _giga["ctx"]


def giga_token() -> str | None:
    if _giga["token"] and time.time() < _giga["exp"] - 60:
        return _giga["token"]
    import uuid
    req = urllib.request.Request("https://ngw.devices.sberbank.ru:9443/api/v2/oauth", data=b"scope=GIGACHAT_API_PERS",
                                 method="POST", headers={"Authorization": f"Basic {GIGA_KEY}", "RqUID": str(uuid.uuid4()),
                                                         "Content-Type": "application/x-www-form-urlencoded",
                                                         "Accept": "application/json"})
    with _urlopen(req, timeout=30, context=giga_ctx()) as r:
        j = json.loads(r.read())
    _giga["token"] = j["access_token"]
    _giga["exp"] = (j.get("expires_at") or 0) / 1000 or time.time() + 1500
    return _giga["token"]


def giga_kind(model: str | None) -> str:
    m = (model or GIGA_MODEL).lower()
    return "max" if "max" in m else "pro" if "pro" in m else "lite"


FAST = os.environ.get("NEWS_ONLY") == "1"   # быстрое обновление: только новости из Telegram


# ---------------------------------------------------------------- Gemini (основная нейросеть) и GigaChat (запасная)

GEMINI_KEY = os.environ.get("GEMINI_KEY", "").strip()
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-flash-latest")
GEMINI_DAY_LIMIT = int(os.environ.get("GEMINI_DAY_LIMIT", "1500"))   # запросов в день — запас до бесплатного лимита Google
GEMINI_LITE = os.environ.get("GEMINI_LITE", "gemini-flash-lite-latest")  # запасная облегчённая модель: обычно свободна, тоже бесплатна
_gem = {"off": False, "last": 0.0, "fails": 0, "model": GEMINI_MODEL, "think": True, "busy": 0}


# У каждой модели Google свой бесплатный дневной лимит (26.11: Gemini Flash кончался к 16:00 МСК, дальше — GigaChat).
# Кончился у одной (429 «quota») — переходим к следующей и помним это до конца суток (по времени Google — до ~11:00 МСК).
# Gemma (открытые модели Google) — тот же ключ, свой большой лимит; без system/JSON-режима — инструкцию кладём в текст.
GEM_CHAIN = [m for m in dict.fromkeys([GEMINI_MODEL, "gemini-3.5-flash-lite", GEMINI_LITE, "gemini-3.1-flash-lite",
                                       "gemini-3.5-flash", "gemini-2.5-flash", "gemma-4-26b-a4b-it", "gemma-4-31b-it"]) if m]


def _gem_day() -> str:  # сутки квоты Google: сброс в полночь по Тихоокеанскому времени (~08:00 UTC)
    return (NOW - timedelta(hours=8)).strftime("%Y-%m-%d")


def _gem_spent() -> dict:
    return giga_usage.setdefault("gq:" + _gem_day(), {})


def _gem_pick() -> str | None:
    gone = _gem_spent()
    return next((m for m in GEM_CHAIN if not gone.get(m)), None)


def gem_ok() -> bool:
    if not GEMINI_KEY or _gem["off"]:
        return False
    if (giga_usage.get(NOW.strftime("%Y-%m-%d")) or {}).get("gemini", 0) >= GEMINI_DAY_LIMIT:
        return False
    return _gem_pick() is not None


def llm_ok() -> bool:
    return gem_ok() or bool(GIGA_KEY and not _giga["off"]) or alt_ok()


def gemini_call(system: str | None, parts: list, max_tokens: int = 900, json_mode: bool = True) -> str | None:
    if not gem_ok():
        return None
    if _gem["model"] not in GEM_CHAIN or _gem_spent().get(_gem["model"]):
        _gem["model"] = _gem_pick()
    busy = 0
    for attempt in range(12):
        mdl = _gem["model"]
        if not mdl:
            _gem["off"] = True
            return None
        gemma = mdl.startswith("gemma")
        wait = 4.5 - (time.time() - _gem["last"])  # бесплатный уровень: ~15 запросов в минуту
        if wait > 0:
            time.sleep(wait)
        _gem["last"] = time.time()
        cfg = {"temperature": 0.3, "maxOutputTokens": max(1024, max_tokens * 2)}
        if json_mode and not gemma:
            cfg["responseMimeType"] = "application/json"
        if _gem["think"] and not gemma and "lite" not in mdl:
            cfg["thinkingConfig"] = {"thinkingBudget": 0}
        pp = list(parts)
        if gemma and system:
            pp = [{"text": system + ("\nОтвет — только JSON, без пояснений." if json_mode else "") + "\n\n"}] + pp
        body = {"contents": [{"role": "user", "parts": pp}], "generationConfig": cfg}
        if system and not gemma:
            body["systemInstruction"] = {"parts": [{"text": system}]}
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{mdl}:generateContent"
        try:
            req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST",
                                         headers={"Content-Type": "application/json", "x-goog-api-key": GEMINI_KEY})
            with _urlopen(req, timeout=120) as r:
                j = json.loads(r.read())
            day = NOW.strftime("%Y-%m-%d")
            giga_usage.setdefault(day, {})["gemini"] = (giga_usage.get(day) or {}).get("gemini", 0) + 1
            stats["gemini_calls"] = stats.get("gemini_calls", 0) + 1
            stats.setdefault("gemini_models", {})[mdl] = stats.setdefault("gemini_models", {}).get(mdl, 0) + 1
            _gem["fails"] = 0
            cand = (j.get("candidates") or [{}])[0]
            txt = "".join(p.get("text", "") for p in (cand.get("content") or {}).get("parts") or [] if not p.get("thought")) or None
            if txt and gemma and json_mode:  # у Gemma ответ бывает в ```json … ```
                txt = re.sub(r"^\s*```(?:json)?\s*|\s*```\s*$", "", txt.strip())
            return txt
        except urllib.error.HTTPError as e:
            msg = e.read()[:300].decode("utf-8", "replace")
            if e.code == 400 and _gem["think"] and "thinking" in msg.lower():  # модель не принимает thinkingConfig
                _gem["think"] = False
                continue
            if e.code in (404, 400) and ("not found" in msg.lower() or "no longer available" in msg.lower() or "not supported" in msg.lower()):
                _gem_spent()[mdl] = "нет"  # модели нет у этого ключа — пробуем следующую
                _gem["model"] = _gem_pick()
                continue
            if e.code == 429:
                if "quota" in msg.lower() or attempt > 0:
                    _gem_spent()[mdl] = iso(NOW)  # дневной лимит этой модели кончился — до сброса квоты Google
                    nxt = _gem_pick()
                    if nxt:
                        warn(f"Gemini: лимит {mdl} на сегодня исчерпан — дальше {nxt}")
                    _gem["model"] = nxt
                    continue
                time.sleep(25)  # минутный лимит — подождать
                continue
            if e.code in (500, 502, 503, 504):  # перегружена — подождать, потом следующая модель (только на этот прогон)
                busy += 1
                if busy == 1:
                    time.sleep(8)
                    continue
                rest = [m for m in GEM_CHAIN if m != mdl and not _gem_spent().get(m)]
                if rest and busy <= 4:
                    _gem["model"] = rest[0] if rest[0] != _gem.get("prev_busy") else (rest[1:] or rest)[0]
                    _gem["prev_busy"] = mdl
                    continue
                return None
            if e.code in (401, 403):
                _gem["off"] = True  # ключ не подходит — до конца прогона работает GigaChat
            warn(f"Gemini {mdl}: HTTP {e.code} {msg[:120]}")
            return None
        except Exception as e:
            _gem["fails"] += 1
            if _gem["fails"] >= 3:
                _gem["off"] = True
            warn(f"Gemini: {e!r}")
            return None
    return None


def giga_chat(system: str, user: str, max_tokens: int = 900, model: str | None = None) -> str | None:
    if FAST and system is DEDUP_SYSTEM:
        return None  # в быстром режиме повторы в новостях матча склеиваем без нейросети (экономим лимит)
    if gem_ok():
        txt = gemini_call(system, [{"text": user}], max_tokens)
        if txt:
            return txt
    txt = gigachat_call(system, user, max_tokens, model)
    if txt:
        return txt
    return alt_call(system, user, max_tokens)


# Запасные бесплатные нейросети (OpenAI-совместимые): ключи GROQ_KEY / MISTRAL_KEY в Secrets — по желанию владельца.
# Идут после Google и GigaChat. Модель с 429/404 пропускается до конца прогона.
ALT_PROVIDERS = [
    ("groq", os.environ.get("GROQ_KEY", "").strip(), "https://api.groq.com/openai/v1/chat/completions",
     [m for m in os.environ.get("GROQ_MODELS", "llama-3.3-70b-versatile,openai/gpt-oss-120b,meta-llama/llama-4-scout-17b-16e-instruct,llama-3.1-8b-instant").split(",") if m]),
    ("mistral", os.environ.get("MISTRAL_KEY", "").strip(), "https://api.mistral.ai/v1/chat/completions",
     [m for m in os.environ.get("MISTRAL_MODELS", "mistral-small-latest,open-mistral-nemo").split(",") if m]),
]
_alt_dead: set = set()


def alt_ok() -> bool:
    return any(key and f"{name}:{m}" not in _alt_dead for name, key, _, ms in ALT_PROVIDERS for m in ms)


def alt_call(system: str, user: str, max_tokens: int = 900) -> str | None:
    for name, key, url, models in ALT_PROVIDERS:
        if not key:
            continue
        for m in models:
            tag = f"{name}:{m}"
            if tag in _alt_dead:
                continue
            body = {"model": m, "max_tokens": max_tokens, "temperature": 0.2,
                    "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]}
            try:
                req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST",
                                             headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json",
                                                      "Accept": "application/json"})
                with urllib.request.urlopen(req, timeout=90) as r:
                    j = json.loads(r.read())
                txt = (j.get("choices") or [{}])[0].get("message", {}).get("content")
                if txt:
                    txt = re.sub(r"^\s*```(?:json)?\s*|\s*```\s*$", "", txt.strip())
                    stats.setdefault("alt_models", {})
                    stats["alt_models"][tag] = stats["alt_models"].get(tag, 0) + 1
                    if name == "mistral":
                        time.sleep(1.1)  # бесплатный тариф Mistral — 1 запрос в секунду
                    return txt
            except urllib.error.HTTPError as e:
                msg = e.read()[:200].decode("utf-8", "replace")
                if e.code in (401, 403):
                    _alt_dead.update(f"{name}:{x}" for x in models)
                    warn(f"{name}: ключ не принят ({e.code})")
                    break
                _alt_dead.add(tag)
                warn(f"{tag}: {e.code} {msg[:120]}")
            except Exception as e:
                _alt_dead.add(tag)
                warn(f"{tag}: {e!r}")
    return None


def gigachat_call(system: str, user: str, max_tokens: int = 900, model: str | None = None) -> str | None:
    if not GIGA_KEY or _giga["off"]:
        return None
    if not giga_budget_ok(giga_kind(model)):
        if not _giga.get("warned_lite"):
            warn("GigaChat: дневной лимит токенов исчерпан, остальное — завтра")
            _giga["warned_lite"] = True
        return None
    body = json.dumps({"model": model or GIGA_MODEL, "temperature": 0.3, "max_tokens": max_tokens,
                       "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]}).encode()
    for attempt in range(3):
        try:
            req = urllib.request.Request("https://gigachat.devices.sberbank.ru/api/v1/chat/completions", data=body,
                                         method="POST", headers={"Authorization": f"Bearer {giga_token()}",
                                                                 "Content-Type": "application/json", "Accept": "application/json"})
            with _urlopen(req, timeout=90, context=giga_ctx()) as r:
                j = json.loads(r.read())
            stats["giga_calls"] = stats.get("giga_calls", 0) + 1
            stats["giga_tokens"] = stats.get("giga_tokens", 0) + (j.get("usage") or {}).get("total_tokens", 0)
            giga_spend(giga_kind(model), (j.get("usage") or {}).get("total_tokens", 0))
            _giga["fails"] = 0
            return j["choices"][0]["message"]["content"]
        except urllib.error.HTTPError as e:
            msg = e.read()[:200].decode("utf-8", "replace")
            if e.code == 401:
                _giga["token"] = None
                continue
            if e.code == 429 and attempt < 2:
                time.sleep(10 * (attempt + 1))
                continue
            if e.code == 402:
                _giga["off"] = True  # закончился бесплатный пакет
            warn(f"GigaChat: HTTP {e.code} {msg}")
            return None
        except Exception as e:
            warn(f"GigaChat: {e!r}")
            if attempt < 2:
                time.sleep(3)
                continue
            _giga["fails"] = _giga.get("fails", 0) + 1
            if _giga["fails"] >= 3:
                _giga["off"] = True  # сервис недоступен — не тратим время до следующего прогона
            return None
    return None


def parse_json_loose(txt: str | None) -> dict | None:
    if not txt:
        return None
    t = re.sub(r"^```(?:json)?|```$", "", txt.strip(), flags=re.MULTILINE).strip()
    i, j = t.find("{"), t.rfind("}")
    if i < 0 or j < i:
        return None
    try:
        return json.loads(t[i:j + 1])
    except Exception:
        return None


# ---------------------------------------------------------------- статья: текст и пересказ

ART_TEXT_LIMIT = 7000        # сколько символов статьи отдаём нейросети
ART_SUMMARY_LIMIT = int(os.environ.get("ART_SUMMARY_LIMIT", "45"))  # новых пересказов за запуск
_art_sum = [0]


def article_text(url: str) -> tuple[str | None, str | None]:
    """Основной текст статьи и картинка."""
    try:
        html = http_get(url, {"Accept": "text/html,application/xhtml+xml"}, timeout=25)[:1_500_000].decode("utf-8", "replace")
    except Exception:
        return None, None
    image = _meta(html, "og:image", "twitter:image")
    text = None
    try:
        import trafilatura  # ставится в GitHub Actions
        text = trafilatura.extract(html, include_comments=False, include_tables=False, favor_precision=True)
    except Exception:
        text = None
    if not text:
        paras = [strip_html(m.group(1)) for m in re.finditer(r"<p[^>]*>(.*?)</p>", html, re.IGNORECASE | re.DOTALL)]
        text = "\n".join(p for p in paras if len(p) > 60)
    return (text.strip() or None) if text else None, image


SUM_SYSTEM = """Ты редактор русскоязычного киберспортивного издания про Counter-Strike 2.
Тебе дают статью (на любом языке). Перескажи её по-русски СВОИМИ СЛОВАМИ для комментатора, который готовится к матчу.
Правила:
- Не переводи текст подряд и не копируй предложения: только пересказ сути, 4–8 предложений, нейтрально.
- Сохрани важные факты: кто, что сказал или сделал, цифры, турниры, составы.
- Ники игроков и названия команд НИКОГДА не переводи и не склоняй по смыслу: Legacy, Heroic, Liquid, Falcons, Spirit, Aurora, Vitality,
  MOUZ и т.д. остаются латиницей как в оригинале — это названия, а не слова. То же в заголовке title_ru.
- Можно привести не больше 2 коротких цитат (каждая до 15 слов) — самые яркие высказывания, переведённые на русский.
- Ничего не выдумывай. Если в тексте нет статьи (ошибка, реклама, пусто) — верни "ok": false.
Ответ строго в JSON без пояснений:
{"ok": true, "lang": "<код языка оригинала: ru/en/pt/...>", "title_ru": "<заголовок по-русски>",
 "summary_ru": "<пересказ>", "quotes": [{"ru": "<цитата по-русски>", "who": "<кто сказал>"}]}"""


def summarize_article(it: dict, url: str) -> dict:
    text, image = article_text(url)
    info: dict = {"image": image}
    if not text or len(text) < 200:
        return info
    text = text[:ART_TEXT_LIMIT]
    _art_sum[0] += 1
    res = parse_json_loose(giga_chat(SUM_SYSTEM, f"Источник: {it['source']}\nЗаголовок: {it['title']}\n\nТекст статьи:\n{text}"))
    if res and res.get("ok") and res.get("summary_ru"):
        quotes = [q for q in (res.get("quotes") or []) if isinstance(q, dict) and q.get("ru") and len(q["ru"].split()) <= 20][:2]
        info.update({"title_ru": res.get("title_ru"), "summary_ru": res["summary_ru"].strip(), "quotes": quotes,
                     "lang": (res.get("lang") or "").lower()[:5] or None})
    return info


SUM_MULTI_SYSTEM = SUM_SYSTEM.replace("Тебе дают статью (на любом языке).", "Тебе дают несколько пронумерованных статей (на любом языке). Каждую пересказывай отдельно.").replace(
    'Ответ строго в JSON без пояснений:\n{', 'Ответ строго в JSON без пояснений: {"items": [ {"n": <номер статьи>, ').replace(
    '"quotes": [{"ru": "<цитата по-русски>", "who": "<кто сказал>"}]}', '"quotes": [{"ru": "<цитата по-русски>", "who": "<кто сказал>"}]}, ... ]}')
SUM_BATCH = 3


def summarize_batch(items: list[dict]) -> None:
    """Пересказы статей пачками по SUM_BATCH в одном запросе (экономия дневного лимита запросов). Пишет сразу в art_cache."""
    todo = []
    for it in items:
        if it.get("tg") or not llm_ok():
            continue
        info = art_cache.get(it["key"]) or {}
        url = info.get("url") or (it["url"] if "news.google.com" not in (it["url"] or "") else None)
        if not url or info.get("sum_tried") or _art_sum[0] + len(todo) >= ART_SUMMARY_LIMIT:
            continue
        text, image = article_text(url)
        info = dict(info, url=url, image=image, t=info.get("t") or iso(NOW))
        if not text or len(text) < 200:
            info["sum_tried"] = True
            art_cache[it["key"]] = info
            continue
        art_cache[it["key"]] = info
        todo.append((it, text[:4500]))
    for i in range(0, len(todo), SUM_BATCH):
        chunk = todo[i:i + SUM_BATCH]
        _art_sum[0] += len(chunk)
        body = "\n\n".join(f"=== Статья {n + 1}\nИсточник: {it['source']}\nЗаголовок: {it['title']}\n\n{text}" for n, (it, text) in enumerate(chunk))
        res = parse_json_loose(giga_chat(SUM_MULTI_SYSTEM, body, 1200 * len(chunk)))
        if res is None:
            continue  # не ответила — попробуем по одной в article_info
        got = {}
        for r in (res or {}).get("items") or []:
            try:
                got[int(r.get("n")) - 1] = r
            except (TypeError, ValueError):
                pass
        for n, (it, _) in enumerate(chunk):
            info = art_cache[it["key"]]
            r = got.get(n)
            if r and r.get("ok") and r.get("summary_ru"):
                quotes = [q for q in (r.get("quotes") or []) if isinstance(q, dict) and q.get("ru") and len(q["ru"].split()) <= 20][:2]
                info.update({"title_ru": r.get("title_ru"), "summary_ru": str(r["summary_ru"]).strip(), "quotes": quotes,
                             "lang": (r.get("lang") or "").lower()[:5] or None})
            info["sum_tried"] = True


def article_info(it: dict) -> dict:
    """Ссылка на оригинал, пересказ, цитаты. Всё кэшируется по новости."""
    if it.get("tg"):
        return {"url": it["url"], "summary_ru": tg_text_preview(it.get("text") or "", 100000), "image": it.get("photo"),
                "photos": it.get("photos") or [], "video": it.get("video"), "lang": "ru"}
    k = it["key"]
    info = dict(art_cache.get(k) or {})
    url = info.get("url") or (it["url"] if "news.google.com" not in (it["url"] or "") else None)
    if not url and _art_new[0] < ART_NEW_LIMIT:
        _art_new[0] += 1
        url = gnews_decode(it["url"])
        time.sleep(2)
    if url:
        info["url"] = url
    tried = info.get("sum_tried")
    if url and llm_ok() and not tried and _art_sum[0] < ART_SUMMARY_LIMIT:
        info.update(summarize_article(it, url))
        info["sum_tried"] = True
    if info:
        info["t"] = info.get("t") or iso(NOW)
        art_cache[k] = info
    return info


def gather_news(teams: list[dict]) -> list[dict]:
    """Новости про игроков и команды: поиск, отбор по правилам, перевод."""
    entities = []  # (метка, regex, неоднозначный ли, индекс команды)
    for ti, t in enumerate(teams):
        for label in {t.get("name"), t.get("acronym")} - {None, ""}:
            amb = label.lower() in COMMON_WORDS or len(label) <= 3
            entities.append((t["name"], entity_re(label, case=amb), amb, ti))
        for p in (t.get("players") or []) + (t.get("coach") or []):  # и тренеры: новости про них — тоже про команду
            nick = p.get("nick") or ""
            if len(nick) < 2:
                continue
            for alt in [nick] + [a for a in (p.get("aka") or []) if len(a) >= 4]:  # и прежний ник (Techno4K — он же Techno)
                amb = is_ambiguous(alt)
                entities.append((nick, entity_re(alt, case=amb), amb, ti))

    # Источник новостей — только новостные Telegram-каналы (TG_NEWS_CHANNELS).
    # Сайты (Google News, RSS) отключены по просьбе пользователя: USE_WEB_NEWS=1 вернёт их.
    pool: list[dict] = list(tg_posts())
    try:
        pool += web_news()
    except Exception as e:
        warn(f"Зарубежные новости: {e!r}")
    if os.environ.get("USE_WEB_NEWS") == "1":
        cs = '(CS2 OR "Counter-Strike")'
        for t in teams:
            for lang in ("ru", "en"):
                pool += google_news(f'"{t["name"]}" {cs}', lang)
            for p in t.get("players") or []:
                if p.get("nick") and len(p["nick"]) >= 2:
                    for lang in ("ru", "en"):
                        pool += google_news(f'"{p["nick"]}" {cs}', lang)
        for source, url in RSS_FEEDS:
            pool += fetch_feed(url, source)

    team_names = [t["name"] for t in teams]
    found: dict[str, dict] = {}
    for it in pool:
        title, text = it["title"], f"{it['title']} {it['snippet']}"
        if SPAM.search(title):
            continue
        if (OTHER_GAMES.search(text) or NON_CS_SOURCES.search(it["source"] or "")) and not CS_STRICT.search(title):
            continue
        src = (it["source"] or "").lower()
        cs_src = any(s in src for s in CS_SOURCES) or bool(it.get("tg"))
        about = []
        body = it.get("text") or it.get("snippet") or ""
        for label, rx, amb, ti in entities:
            # команда — по заголовку; игрок состава — и по всему тексту поста (новость про игрока, где его ник
            # не в первой строке: «худшая карта zweih» в подборке PARIVISION — владелец 06.11)
            in_title = bool(rx.search(title))
            if not in_title and not (label not in team_names and rx.search(body)):
                continue
            if amb:
                # неоднозначный ник/название: нужно, чтобы рядом была его команда или явный контекст CS;
                # в CS-каналах Telegram ник от 4 букв, не обычное слово, — достаточно
                own_team = teams[ti]["name"]
                tg_ok = bool(it.get("tg")) and label != own_team and len(label) >= 4 and label.lower() not in COMMON_WORDS
                if not tg_ok and not (entity_re(own_team, False).search(text + " " + body) and label != own_team) and not CS_CONTEXT.search(title):
                    continue
            if label not in about:
                about.append(label)
        if not about:
            continue
        nick_only = [a for a in about if a not in team_names]
        if nick_only and len(nick_only) == len(about) and all(not distinctive_nick(a) for a in nick_only):
            # простой ник (Zero, Jee, Mercury): нужна команда, партнёр или явный CS рядом
            team_of = {e[0]: teams[e[3]] for e in entities}
            ctx_ok = any(x in src for x in ("hltv", "dust2")) or bool(it.get("tg"))
            for a in nick_only:
                t = team_of.get(a) or {}
                mates = [p.get("nick") for p in t.get("players") or [] if p.get("nick") and p.get("nick") != a]
                if any(entity_re(x, False).search(text) for x in [t.get("name"), t.get("acronym")] + mates if x and len(x) >= 2):
                    ctx_ok = True
            if not ctx_ok:
                continue
        only_teams = all(a in team_names for a in about)
        cs_only_src = any(x in src for x in ("hltv", "dust2")) or bool(it.get("tg"))
        if only_teams and not (CS_STRICT.search(text) or cs_only_src):
            continue
        if not (cs_src or CS_CONTEXT.search(text) or not only_teams):
            continue
        k = item_key(it)
        cur = found.get(k)
        if cur:
            for a in about:
                if a not in cur["about"]:
                    cur["about"].append(a)
            continue
        found[k] = {**it, "about": about, "key": k}

    # лимит — на каждую команду отдельно (с игроками): поток новостей про одну не вытесняет другую
    # (06.11: «PARIVISION проиграли раунд временем против эко» 03.11 выпал из-за новостей про NAVI и w0nderful)
    team_of_label = {e[0]: e[3] for e in entities}
    allv = sorted(found.values(), key=lambda i: i["date"], reverse=True)
    pick: dict = {}
    for ti in range(len(teams)):
        for it in [x for x in allv if any(team_of_label.get(a) == ti for a in x["about"])][:NEWS_PER_TEAM]:
            pick[it["key"]] = it
    items = sorted(pick.values(), key=lambda i: i["date"], reverse=True)
    keep = [x for t in teams for x in [t.get("name"), t.get("acronym")] + [p.get("nick") for p in t.get("players") or []]]
    keep += ["IEM", "BLAST", "PGL", "ESL", "HLTV", "Major", "VRS", "CS2", "Counter-Strike", "Vitality", "Spirit", "MOUZ",
             "Falcons", "Liquid", "Heroic", "Legacy", "Aurora", "Monte", "Astralis", "Complexity", "Nemiga", "Virtus.pro"]
    for it in items:
        t_ru, t_lang = translate_keep(it["title"], keep)
        it["title_ru0"], it["lang0"] = (t_ru if t_lang != "ru" else None), t_lang
    clusters = dedupe_strict(items)  # только повторы одной новости, главная — самая подробная

    summarize_batch([cl[0] for cl in clusters[:NEWS_PER_TEAM * 2]])
    out = []
    for cl in clusters[:NEWS_PER_TEAM * 2]:
        it, others = cl[0], cl[1:]
        art = article_info(it)
        lang = art.get("lang") or it["lang0"]
        t_ru = it["title_ru0"] if lang != "ru" else None
        about = []
        for x in cl:
            for a in x["about"]:
                if a not in about:
                    about.append(a)
        out.append({
            "key": it["key"],
            "title": it["title"],
            "title_ru": t_ru,
            "lang": lang,
            "lang_ru": LANG_RU.get(lang or "", lang) if lang and lang != "ru" else None,
            "summary_ru": art.get("summary_ru"),
            "quotes": art.get("quotes") or [],
            "image": art.get("image"), "photos": art.get("photos") or [], "video": art.get("video"),
            "cat": it.get("cat"), "tour": it.get("tour"),
            "kind": classify(it["title"]),
            "about": about,
            "source": it["source"],
            "url": art.get("url") or it["url"],
            "date": iso(it["date"]),
            "also": [{"source": o["source"], "url": (art_cache.get(o["key"]) or {}).get("url") or o["url"],
                      "title": o.get("title_ru0") or o["title"]} for o in others],
        })
    return out


STOP = set("""и в во на с со по о об от до за из к ко у не что это как а но или же ли бы для при про над под после перед
the a an of to in on at for and or but with from by is are was were be as his her their its he she they it this that
после против vs""".split())
SRC_RANK = ["cybersport.ru", "hltv", "sports.ru", "championat", "dust2", "bo3.gg", "escorenews", "esports.gg", "dexerto"]


def title_tokens(t: str) -> set:
    words = re.findall(r"[a-zа-яё0-9]+", (t or "").lower())
    return {w[:6] for w in words if len(w) >= 3 and w not in STOP}  # первые 6 букв — грубый учёт склонений


def src_rank(it: dict) -> tuple:
    s = (it.get("source") or "").lower()
    r = next((i for i, x in enumerate(SRC_RANK) if x in s), len(SRC_RANK))
    return (r, 0 if it.get("lang0") == "ru" else 1, -it["date"].timestamp())  # в группе главным — самый свежий пост


DEDUP_SYSTEM = """Ты редактор новостей о Counter-Strike 2. Тебе дают пронумерованный список заголовков (уже по-русски) и составы двух команд.
1) В "drop" перечисли номера заголовков, которые НЕ про киберспорт Counter-Strike и не про этих игроков/команды
   (другие игры, кино, музыка, однофамильцы, составы клубов в Dota/Valorant и т.п.), А ТАКЖЕ расписания, анонсы и превью матчей,
   страницы «матч X — Y, дата и время», «где смотреть», онлайн-результаты и прогнозы на ставки — это не новости.
2) В "groups" перечисли группы номеров, которые рассказывают ОДНУ И ТУ ЖЕ новость (одно событие), даже если формулировки и языки разные.
   Разные события про одного игрока — это разные новости, их не объединяй.
3) В "stale" перечисли номера устаревших новостей: более ранняя новость, которую обогнала более поздняя про ту же историю
   (было «в шаге от MVP» / «может перейти» / «идёт на рекорд» — потом вышло «получил MVP» / «перешёл» / «побил рекорд»).
   Смотри на время в квадратных скобках: устаревшей может быть только более ранняя.
Ответ строго JSON: {"drop": [номера], "groups": [[номера], [номера]], "stale": [номера]}"""


def _ago_min(t) -> float:
    d = parse_iso(t)
    return (NOW - d).total_seconds() / 60 if d else 1e9


def _dedup_reuse(prev: dict | None, titles: list[str]) -> dict | None:
    """Экономия запросов: прошлый ответ нейросети по этому матчу переносим на новый список по заголовкам,
    если новых заголовков меньше 3 и ответу меньше 3 ч. Новые заголовки остаются как есть (их уже склеили правила)."""
    if not prev or _ago_min(prev.get("t")) > 180:
        return None
    old = prev.get("titles") or []
    if sum(1 for t in titles if t not in old) >= 3:
        return None
    pos = {t: i + 1 for i, t in enumerate(titles)}
    def m(x):
        return pos.get(old[int(x) - 1]) if str(x).isdigit() and 0 < int(x) <= len(old) else None
    r = prev.get("res") or {}
    out = {"drop": [y for y in map(m, r.get("drop") or []) if y], "stale": [y for y in map(m, r.get("stale") or []) if y],
           "groups": [[y for y in map(m, g) if y] for g in r.get("groups") or []]}
    out["groups"] = [g for g in out["groups"] if len(g) > 1]
    return out


def stale_ids(res: dict, dates: list) -> set:
    """Устаревшие новости (их обогнало продолжение той же истории). Самую свежую новость не трогаем."""
    out = set()
    newest = max(dates) if dates else None
    for x in res.get("stale") or []:
        if str(x).isdigit() and 0 < int(x) <= len(dates) and dates[int(x) - 1] != newest:
            out.add(int(x) - 1)
    return out


def dedupe_news(items: list[dict], teams: list[dict], same_who_required: bool = True) -> list[list[dict]]:
    """Склеивает одну и ту же новость с разных сайтов. Первый в группе — основной."""
    clusters: list[list[dict]] = []
    for it in items:
        tok = title_tokens(it["title_ru0"] or it["title"])
        it["_tok"] = tok
        best, best_sim = None, 0.0
        for cl in clusters:
            for o in cl:
                inter = len(tok & o["_tok"])
                union = len(tok | o["_tok"]) or 1
                sim = inter / union
                close = abs((it["date"] - o["date"]).total_seconds()) < 36 * 3600
                same_who = bool(set(it["about"]) & set(o["about"])) or not same_who_required
                if close and same_who and (sim >= 0.45 or (sim >= 0.3 and inter >= 3)) and sim > best_sim:
                    best, best_sim = cl, sim
        if best is not None:
            best.append(it)
        else:
            clusters.append([it])

    # второй проход: GigaChat — посторонние новости и дубли, которые не поймали правила
    if llm_ok() and len(clusters) > 1:
        roster = "\n".join(f"{t['name']}: " + ", ".join(p.get("nick") or "" for p in t.get("players") or []) for t in teams) or "(общая лента новостей CS2 — оценивай только про CS2 или нет)"
        lines = "\n".join(f"{i + 1}. [{max(x['date'] for x in cl).strftime('%d.%m %H:%M')}; {', '.join(cl[0]['about'])}] {cl[0]['title_ru0'] or cl[0]['title']}"
                          for i, cl in enumerate(clusters))
        sig = hashlib.sha1((roster + lines).encode()).hexdigest()[:16]
        tkey = "m:" + hashlib.sha1(roster.encode()).hexdigest()[:16]
        titles = [cl[0]["title_ru0"] or cl[0]["title"] for cl in clusters]
        cached = dedup_cache.get(sig)
        res = cached["res"] if cached else _dedup_reuse(dedup_cache.get(tkey), titles)
        if res is None:
            res = parse_json_loose(giga_chat(DEDUP_SYSTEM, f"Составы:\n{roster}\n\nЗаголовки:\n{lines}", 900))
            if res is not None:
                dedup_cache[tkey] = {"titles": titles, "res": res, "t": iso(NOW)}
        if res is not None:
            dedup_cache[sig] = {"res": res, "t": iso(NOW)}
            drop = {int(x) - 1 for x in res.get("drop") or [] if str(x).isdigit()}
            drop |= stale_ids(res, [max(x["date"] for x in cl) for cl in clusters])
            merged = []
            used = set()
            for g in res.get("groups") or []:
                idx = sorted({int(x) - 1 for x in g if str(x).isdigit() and 0 < int(x) <= len(clusters)} - drop - used)
                if len(idx) > 1:
                    merged.append(sum((clusters[i] for i in idx), []))
                    used |= set(idx)
            for i, cl in enumerate(clusters):
                if i not in used and i not in drop:
                    merged.append(cl)
            clusters = merged

    for cl in clusters:
        cl.sort(key=src_rank)
    clusters.sort(key=lambda cl: max(x["date"] for x in cl), reverse=True)
    return clusters


def build_news(teams: list[dict]) -> dict:
    return {"updated": iso(NOW), "days": NEWS_DAYS, "items": gather_news(teams)}



# ---------------------------------------------------------------- факты для эфира

FACTS_CACHE_F = CACHE / "facts_v11.json"
facts_cache: dict = load_json(FACTS_CACHE_F, {})
FACTS_TTL_H = 6
FACTS_SYSTEM = """Ты помогаешь русскоязычному комментатору CS2 подготовиться к матчу.
Тебе дают новости недели о командах и игроках матча (из Telegram-каналов) и список ников.
Выбери из этих новостей до 10 САМЫХ интересных и необычных фактов для эфира — то, что зритель вряд ли знает и что стоит сказать вслух.
Обычные новости (результат матча, «команда готовится», рядовая статистика, анонсы) пропускай. Лучше 3 сильных факта, чем 10 проходных.
Факты бери ТОЛЬКО из этих новостей: цитаты и заявления, интервью, трансферы и замены, слухи, конфликты,
травмы, достижения и интересные особенности из новостей. Каждая важная новость — отдельный факт.
Строгие правила:
- Только то, что прямо написано в новостях. Ничего не добавляй от себя.
- НЕ пиши общих сведений о составе (кто капитан, кто AWP, кто в аренде, возраст, страна) и о прошлых встречах команд —
  это и так видно в приложении. Такое можно только если это само по себе новость недели (например, «X стал капитаном»).
- Числа (счёт, места, даты) переписывай точно как в новостях, не считай сам. Смысл не меняй: пиши близко к тексту новости.
- Кто сказал или сделал — строго как в новости; не приписывай слова другому человеку.
- Итоги матчей и турниров (cat = result) бери, только если это текущий турнир матча (match.tournament).
  О прошлых турнирах — только рекорды, антирекорды, цитаты и мнения.
- Если новостей нет — верни пустой список, не выдумывай.
- Одно предложение до 25 слов, по-русски, ники и названия команд латиницей как в данных.
- "tag": одно из — Новости, Цитата, Интервью, Трансфер, Слухи, Конфликт, Достижения, Особенности (необычные детали: привычки, здоровье, забавные факты).
- "src": номер новости ("n"), из которой взят факт.
Ответ строго JSON: {"facts": [{"tag": "...", "text": "...", "src": 1}]}"""


def facts_input(d: dict) -> dict:
    A, B = (d.get("teams") or [{}, {}])[:2]
    def team(t):
        return {
            "name": t.get("name"),
            "coach": [{"nick": c.get("nick"), "age": c.get("age")} for c in t.get("coach") or []],
            "players": [{"nick": p.get("nick"), "name": p.get("name_ru") or " ".join(x for x in (p.get("first_name"), p.get("last_name")) if x),
                         "age": p.get("age"), "country": p.get("nationality"), "roles": p.get("tags")} for p in t.get("players") or []],
            "player_stats_3m": [{k: x.get(k) for k in ("nick", "kd", "adr", "kast", "best_map", "maps")} for x in t.get("stats") or []],
            "last10": [{"vs": f.get("opponent_name"), "score": f"{f.get('score')}:{f.get('opp_score')}", "won": f.get("won"),
                        "tournament": f.get("tournament"), "date": (f.get("date") or "")[:10]} for f in t.get("form") or []],
        }
    maps = d.get("maps") or {}
    sides = d.get("sides") or {}
    return {
        "match": {"tournament": d.get("tournament"), "stage": d.get("stage"), "bo": d.get("bo"), "date": (d.get("begin_at") or "")[:10]},
        "team1": team(A), "team2": team(B),
        "h2h_year": [{"date": (h.get("date") or "")[:10], "tournament": h.get("tournament"), "score": h.get("score"),
                      "maps": [f"{g.get('map')} {g.get('score') or ''} ({['team1', 'team2'][g['winner']] if g.get('winner') in (0, 1) else '?'})"
                               for g in h.get("maps") or []]} for h in d.get("h2h") or []],
        "map_winrates_4m": [{"map": r["map"], "team1": f"{r['teams'][0]['won']}/{r['teams'][0]['played']}",
                             "team2": f"{r['teams'][1]['won']}/{r['teams'][1]['played']}"} for r in maps.get("table") or []],
        "sides_3m_total": {"team1": (sides.get("total") or [None, None])[0], "team2": (sides.get("total") or [None, None])[1]},
        "sides_3m_by_map": sides.get("maps"),
        "veto_last_matches": d.get("veto"),
        "news_week": [{"n": i + 1, "about": n.get("about"), "cat": n.get("cat"), "tour": n.get("tour"),
                       "title": n.get("title_ru") or n.get("title"),
                       "text": (n.get("summary_ru") or "")[:300]} for i, n in enumerate(((d.get("news") or {}).get("items") or [])[:15])],
    }


def plural(n: int, one: str, few: str, many: str) -> str:
    n = abs(int(n)); d, h = n % 10, n % 100
    return one if d == 1 and h != 11 else few if 2 <= d <= 4 and not 12 <= h <= 14 else many


COUNTRY_RU = {"UA": "Украина", "RU": "Россия", "BY": "Беларусь", "KZ": "Казахстан", "BR": "Бразилия", "AR": "Аргентина", "CL": "Чили",
              "UY": "Уругвай", "DK": "Дания", "SE": "Швеция", "FI": "Финляндия", "NO": "Норвегия", "FR": "Франция", "DE": "Германия",
              "PL": "Польша", "MN": "Монголия", "CN": "Китай", "US": "США", "CA": "Канада", "TR": "Турция", "BA": "Босния",
              "RS": "Сербия", "LV": "Латвия", "LT": "Литва", "EE": "Эстония", "IL": "Израиль", "HU": "Венгрия", "CZ": "Чехия",
              "SK": "Словакия", "PT": "Португалия", "ES": "Испания", "GB": "Великобритания", "AU": "Австралия"}


def code_facts(d: dict) -> list[dict]:
    """Факты с цифрами — считает код (всегда точно). Только яркие: обычную статистику не добавляем."""
    out: list[dict] = []
    teams = (d.get("teams") or [])[:2]
    if len(teams) < 2:
        return out
    A, B = teams
    nm = [A.get("name"), B.get("name")]
    # последняя личная встреча — как сюжет; доминирование — если одна команда выиграла все (3+)
    h2h = d.get("h2h") or []
    if h2h:
        wa = sum(1 for h in h2h if h.get("winner") == 0); wb = sum(1 for h in h2h if h.get("winner") == 1)
        if len(h2h) >= 3 and (wa == 0 or wb == 0):
            dom = nm[0] if wb == 0 else nm[1]
            out.append({"tag": "Встречи", "text": f"{dom} выиграли все {len(h2h)} личные встречи за последний год."})
    # длинные серии
    for t in teams:
        f = t.get("form") or []
        if not f:
            continue
        streak, kind = 0, f[0].get("won")
        for x in f:
            if x.get("won") == kind:
                streak += 1
            else:
                break
        if streak >= 5:
            out.append({"tag": "Форма", "text": f"{t['name']} идут на серии из {streak} {'побед' if kind else 'поражений'} подряд."})
    # люди: аренды, весь состав из одной страны, экстремальный возраст
    for t in teams:
        cs = [p.get("nationality") for p in t.get("players") or [] if p.get("nationality")]
        if cs and len(set(cs)) == 1 and len(cs) >= 5:
            out.append({"tag": "Игроки", "text": f"У {t['name']} весь состав из одной страны — {COUNTRY_RU.get(cs[0], cs[0])}."})
    people = [(p, t["name"]) for t in teams for p in t.get("players") or [] if p.get("age")]
    if people:
        y = min(people, key=lambda x: x[0]["age"]); o = max(people, key=lambda x: x[0]["age"])
        if y[0]["age"] <= 17:
            out.append({"tag": "Игроки", "text": f"{y[0]['nick']} ({y[1]}) — самый молодой в матче: {y[0]['age']} {plural(y[0]['age'], 'год', 'года', 'лет')}."})
        if o[0]["age"] >= 33:
            out.append({"tag": "Игроки", "text": f"{o[0]['nick']} ({o[1]}) — самый опытный в матче: {o[0]['age']} {plural(o[0]['age'], 'год', 'года', 'лет')}."})
    # яркая статистика
    tot = (d.get("sides") or {}).get("total") or [None, None]
    for i in (0, 1):
        x = tot[i]
        if not x:
            continue
        pn = x.get("pistol_n") or [0, 0]
        if x.get("pistol") is not None and pn[1] >= 30 and (x["pistol"] >= 60 or x["pistol"] <= 40):
            out.append({"tag": "Стороны", "text": f"{nm[i]} выигрывают {x['pistol']}% пистолеток за 3 месяца ({pn[0]} из {pn[1]})."})
        ct, tt = x.get("ct"), x.get("t")
        if ct is not None and tt is not None and abs(ct - tt) >= 10:
            out.append({"tag": "Стороны", "text": f"У {nm[i]} сильный перекос в {'защиту' if ct > tt else 'атаку'}: "
                        f"{ct}% раундов за CT против {tt}% за T."})
    for r in (d.get("maps") or {}).get("table") or []:
        for i in (0, 1):
            w, pl = r["teams"][i]["won"], r["teams"][i]["played"]
            if pl >= 8 and w / pl >= 0.8:
                out.append({"tag": "Карты", "text": f"{nm[i]} на {r['map']}: {w} побед из {pl} за 4 месяца."})
    return out


def _numbers(text: str) -> set:
    return set(re.findall(r"\d+(?:[.,]\d+)?", text or ""))


# Слова, за которыми обычно прячется выдуманная «статистика»: числительные, серии, титулы, рекорды.
RISKY_WORDS = re.compile(
    r"\b(одн[аоиу]\w*|два|две|двух|тр[иёе]\w*|четыр\w*|пят\w*|шест\w*|сем[ьи]\w*|восьм\w*|девят\w*|десят\w*|"
    r"дважды|трижды|впервые|никогда|подряд|серия|серию|титул\w*|чемпион\w*|трофе\w*|рекорд\w*|кубок\w*|"
    r"побед\w* на турнир\w*|выиграл\w* турнир\w*|лучш\w* в истории)\b", re.IGNORECASE)


def _risky_ok(text: str, source: str) -> bool:
    """Каждое «рискованное» слово из факта должно встречаться в исходных данных (с точностью до окончания)."""
    src = source.lower()
    for m in RISKY_WORDS.finditer(text):
        stem = m.group(0).lower()[:5]
        if stem not in src:
            return False
    return True


def fact_source(f: dict, news_items: list) -> str | None:
    """Ключ новости, из которой взят факт: по номеру от модели, иначе по совпадению слов."""
    try:
        i = int(f.get("src")) - 1
        if 0 <= i < len(news_items):
            return news_items[i].get("key")
    except (TypeError, ValueError):
        pass
    tok = title_tokens(f.get("text"))
    best, score = None, 0.0
    for n in news_items:
        o = title_tokens((n.get("title_ru") or n.get("title") or "") + " " + (n.get("summary_ru") or "")[:200])
        sc = len(tok & o) / max(1, len(tok))
        if sc > score:
            best, score = n.get("key"), sc
    return best if score >= 0.4 else None


RU_MON = ["января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа", "сентября", "октября", "ноября", "декабря"]
RU_MON_N = ["январь", "февраль", "март", "апрель", "май", "июнь", "июль", "август", "сентябрь", "октябрь", "ноябрь", "декабрь"]


def _ym(d: str | None) -> str:
    if not d:
        return "наст. время"
    try:
        return f"{RU_MON_N[int(d[5:7]) - 1]} {d[:4]}"
    except (ValueError, IndexError):
        return d[:4]


def _tkey(name: str | None) -> str:
    return norm(re.sub(r"(?i)^(the|team)\s+|\s+(team|esports|e-sports|gaming|club)$", "", name or ""))


def _span_days(a: str, b: str) -> int:
    try:
        da, db = datetime.strptime(a[:10], "%Y-%m-%d"), datetime.strptime(b[:10], "%Y-%m-%d")
        return (db - da).days
    except ValueError:
        try:
            return (int(b[:4]) - int(a[:4])) * 365
        except ValueError:
            return 0


def _yr(lo: str, hi: str, today: str) -> str:
    a, b = lo[:4], ("н.в." if hi == today else hi[:4])
    return a if a == b else f"{a}–{b}"


# ---------------------------------------------------------------- конфликты и громкие истории между игроками матча
# Владелец 24.11: «такие штуки знать надо» (история stavn — malbsMd/Swisher). Источник — поиск по всей истории
# новостных Telegram-каналов (t.me/s/<канал>?q=<ник>): пост, где упомянуты люди из обеих команд и есть слова про конфликт.
BEEF_F = CACHE / "beef_search.json"
beef_cache: dict = load_json(BEEF_F, {})      # ник → {"t": когда искали, "posts": [{url, date, text}]}
BEEF_REQ = [int(os.environ.get("BEEF_REQ", "150"))]  # запросов к t.me за сбор (ник × канал)
BEEF_TTL_DAYS = 7
STORY_DAYS = 183  # истории из новостей — за полгода (владелец 28.11: посты 2025 года «не в тему»)
# не только конфликты (владелец 24.11): родня, друзья, вместе работали/жили/учились, наставник — всё, что связывает людей матча
STORY_KINDS = [
    ("Родня", r"брат|близнец|сестр|двоюродн|кузен|отец|сын\b|сына\b|дяд|племянник|родственн"),
    ("Дружба", r"друз|друг\b|друга\b|другом|дружб|лучш\w+ друг|сосед\w* по комнат|жили вместе|живут вместе|кум\b"),
    ("Работали вместе", r"тренировал|наставник|учени|воспитанник|открыл\w* для|позвал в|привёл в|привел в|вместе работал|работал\w* вместе|"
                        r"бывш\w+ тиммейт|экс-тиммейт|бывш\w+ партн|вместе игра|вместе выступа|в одной команде"),
    ("Встреча", r"впервые сыграют против|встретятся|встреча бывших|против бывш\w+ (команды|клуба|тиммейт)|реванш|принцип"),
]
STORY_RX = re.compile("|".join(f"(?:{r})" for _, r in STORY_KINDS), re.I)
BEEF_RX = re.compile(r"конфликт|скандал|тр[эе]ш.?ток|оскорб|ссор|вражд|обвин|наехал|токсич|драм[аы]|измен[аи]л|увёл девушк|увел девушк|"
                     r"извин|прощени|хейт|тролл|подкол|разборк|перепалк|высмеял|унизил|провокац|не здоровал|не пожал|руку не|"
                     r"беф|beef|drama|trash.?talk|чит[еа]р|обман|предал|предательств|кинул|слил|ненавид|злост|публично ответил|ответил на слова",
                     re.I)


def tg_search(ch: str, q: str, pages: int = 2) -> list[dict]:
    """Поиск по всей истории канала: t.me/s/<канал>?q=… (свежие сверху, страница ~20 постов)."""
    out, before = [], None
    for _ in range(pages):
        url = f"https://t.me/s/{ch}?q={urllib.parse.quote(q)}" + (f"&before={before}" if before else "")
        try:
            html = http_get(url, {"Accept": "text/html"}, timeout=25).decode("utf-8", "replace")
        except Exception as e:
            warn(f"Telegram поиск @{ch} «{q}»: {e!r}")
            BEEF_REQ[0] = 0  # отказ — до следующего сбора не спрашиваем
            break
        BEEF_REQ[0] -= 1
        page = []
        for b in html.split('class="tgme_widget_message_wrap')[1:]:
            pm = re.search(r'data-post="([^"]+)/(\d+)"', b)
            tm = re.search(r'<time datetime="([^"]+)"', b)
            body = tg_text_html(b)
            if not pm or not tm or not body:
                continue
            body = re.sub(r"<(?:blockquote|/blockquote|/p|p|br\s*/?)[^>]*>", "\n", body)
            page.append({"url": f"https://t.me/{ch}/{pm.group(2)}", "id": int(pm.group(2)), "date": tm.group(1)[:10],
                         "text": re.sub(r"\n{3,}", "\n\n", strip_html(body)).strip()[:2500]})
        out += page
        if len(page) < 15:
            break
        before = min(x["id"] for x in page)
        time.sleep(1)
    for x in out:
        x.pop("id", None)
    return out


def player_beef(d: dict) -> list[dict]:
    teams = [t for t in d.get("teams") or [] if not t.get("tbd")]
    if len(teams) != 2:
        return []
    who = []  # (команда, ник, варианты ника)
    for i, t in enumerate(teams):
        for p in (t.get("players") or []) + (t.get("coach") or []):
            n = p.get("nick") or ""
            vs = {x for x in [n] + list(p.get("aka") or []) if x and len(x) >= 3}
            if vs:
                who.append((i, n, vs))
    can_net = not FAST and not STATS
    for _, n, _ in who:  # поиск по нику во всех каналах, раз в неделю
        c = beef_cache.get(n.lower())
        if c and (parse_iso(c.get("t")) or NOW) > NOW - timedelta(days=BEEF_TTL_DAYS):
            continue
        if not can_net or BEEF_REQ[0] < len(TG_NEWS_CHANNELS):
            continue
        posts = []
        for ch in TG_NEWS_CHANNELS:
            posts += tg_search(ch, n)
            time.sleep(1)
        if BEEF_REQ[0] >= 0:
            beef_cache[n.lower()] = {"t": iso(NOW), "posts": posts}
    rx = {n: re.compile(r"(?<![\w])(" + "|".join(re.escape(v) for v in sorted(vs, key=len, reverse=True)) + r")(?![\w])", re.I) for _, n, vs in who}
    pool = {}
    for _, n, _ in who:
        for x in (beef_cache.get(n.lower()) or {}).get("posts") or []:
            pool[x["url"]] = x
    for x in tg_cache.values():  # и свежие посты ленты
        if isinstance(x, dict) and x.get("url") and x.get("text"):
            pool.setdefault(x["url"], {"url": x["url"], "date": str(x.get("date") or "")[:10], "text": x["text"]})
    out, seen = [], []
    old = (NOW - timedelta(days=STORY_DAYS)).strftime("%Y-%m-%d")
    for x in sorted(pool.values(), key=lambda x: x.get("date") or "", reverse=True):
        txt = x.get("text") or ""
        if (x.get("date") or "") < old:
            continue  # владелец 28.11: новости прошлого года «не в тему»
        if not (BEEF_RX.search(txt) or STORY_RX.search(txt)) or re.search(r"дайджест", txt, re.I) or len(re.findall(r"^\s*[—•▪️-]", txt, re.M)) >= 4:
            continue  # дайджесты и списки новостей — не история про двоих
        # опросы и подборки ответов игроков («s1mple: Габен. NiKo: Неймар…») — не история про двоих (владелец 26.11)
        if re.search(r"опрос|анкет|блиц|ответил[аи]? на вопрос|состав мечты|трансферн\w+ новост|отсылк|тир-?лист|\$\s?\d", txt, re.I) \
                or len(re.findall(r"[\w.\-]{2,}\s*:\s", txt)) >= 5:
            continue
        # подборки и списки: много разных ников/команд латиницей или пункты с номерами/значками (M80–100T 26.11:
        # «трансферные новости», «собери состав мечты», «отсылки на автографах» вышли «конфликтом»/«роднёй»)
        if len({w.lower() for w in re.findall(r"(?<![\w])[A-Za-z][A-Za-z0-9._\-]+", txt)}) >= 14 \
                or len(re.findall(r"^\s*(?:\d{1,2}[.)]|[^\w\s«\"(]{1,3}\s)", txt, re.M)) >= 4:
            continue
        kw = [k.start() for k in BEEF_RX.finditer(txt)] + [k.start() for k in STORY_RX.finditer(txt)]
        a = [n for i, n, _ in who if i == 0 and rx[n].search(txt)]
        b = [n for i, n, _ in who if i == 1 and rx[n].search(txt)]
        if not a or not b:
            continue
        # слово про конфликт/историю должно стоять рядом с людьми ОБЕИХ команд (раньше хватало одного — 26.11 опрос
        # Perfect World с westmelon и Snappi вышел «конфликтом»)
        def near_k(names, k, w=250):
            return any(abs(m.start() - k) <= w for n in names for m in rx[n].finditer(txt))
        if not any(near_k(a, k) and near_k(b, k) for k in [k.start() for k in BEEF_RX.finditer(txt)]) \
                and not any(near_k(a, k, 90) and near_k(b, k, 90) for k in [k.start() for k in STORY_RX.finditer(txt)]):
            continue  # родня/дружба/работали — слово совсем рядом с обоими (28.11: «Брат Нико…» вышел роднёй huNter- и malbsMd)
        tok = title_tokens(txt[:400])
        if any(len(tok & o) / max(1, len(tok | o)) >= 0.5 for o in seen):
            continue  # та же история из другого канала
        seen.append(tok)
        lines = [l.strip() for l in txt.split("\n") if l.strip()]
        head = lines[0] if lines else txt
        body = " ".join(lines[1:])
        tag = "Конфликт" if any(near_k(a, k.start()) and near_k(b, k.start()) for k in BEEF_RX.finditer(txt)) else \
            next((t for t, r in STORY_KINDS if any(near_k(a, k.start(), 90) and near_k(b, k.start(), 90) for k in re.finditer(r, txt, re.I))), "История")
        out.append({"tag": tag, "kind": "beef", "who": f"{', '.join(a)} ({teams[0]['name']}) — {', '.join(b)} ({teams[1]['name']})",
                    "text": head[:220], "more": body[:600] or None, "date": x.get("date"), "url": x["url"]})
        if len(out) >= 16:
            break
    pri = {"Конфликт": 0, "Родня": 1, "Дружба": 2, "Встреча": 3, "Работали вместе": 4}
    out.sort(key=lambda f: (pri.get(f["tag"], 5), "" if not f.get("date") else "~" + str(9999 - int(f["date"][:4])) + f["date"][4:]))
    return out[:8]


def player_rel_links(teams: list) -> list[dict]:
    """Родня между людьми матча (Liquipedia): братья-близнецы в разных командах, отец и сын…"""
    ppl = [(i, p) for i, t in enumerate(teams) for p in (t.get("players") or []) + (t.get("coach") or [])]
    def find(nick):
        n = norm(nick)
        return next(((i, p) for i, p in ppl if norm(p.get("nick")) == n or n in {norm(a) for a in p.get("aka") or []}), None)
    out, seen = [], set()
    for i, p in ppl:
        for r in p.get("rel") or []:
            o = find(r["nick"])
            if not o or o[1] is p:
                continue
            key = frozenset((p["nick"], o[1]["nick"]))
            if key in seen:
                continue
            seen.add(key)
            j, q = o
            where = "в разных командах" if i != j else "в одной команде"
            out.append({"tag": "Родня", "kind": "link", "text": f"{q['nick']} ({teams[j]['name']}) — {r['k']} {p['nick']} ({teams[i]['name']}), {where}."})
    return out


def player_links(d: dict) -> list[dict]:
    """Связи игроков для эфира (Liquipedia, история команд): кто с кем играл вместе и когда, кто играл за соперника."""
    teams = [t for t in d.get("teams") or [] if not t.get("tbd")]
    if len(teams) != 2:
        return []
    rel = player_rel_links(teams)
    return rel + _player_links(d, teams)


def _player_links(d: dict, teams: list) -> list[dict]:
    today = NOW.strftime("%Y-%m-%d")
    people = []  # (команда, ник, роль, история)
    for i, t in enumerate(teams):
        for p in t.get("players") or []:
            if p.get("hist"):
                people.append((i, p["nick"], "", p["hist"]))
        for c in t.get("coach") or []:
            if c.get("hist"):
                people.append((i, c["nick"], "тренер ", c["hist"]))
    tkeys = [{_tkey(t.get("name")), _tkey(t.get("acronym"))} - {""} for t in teams]
    def same_team(a, keys):
        k = _tkey(a)
        words = re.findall(r"[A-Za-z0-9]+", a or "")
        ini = "".join(w[0] for w in words).lower() if len(words) >= 3 else ""
        return bool(k) and (k in keys or (ini and ini in keys))  # точно или по первым буквам (Ninjas in Pyjamas = NIP); Team Spirit Academy и MOUZ NXT — другие
    cross, ex, mates = [], [], {}
    seen = set()
    for a in range(len(people)):
        ia, na, ra, ha = people[a]
        # играл за соперника
        for h in ha:
            if same_team(h["team"], tkeys[1 - ia]) and h.get("note") not in ("stand-in",):
                key = ("ex", na, _tkey(h["team"]))
                if key not in seen:
                    seen.add(key)
                    role = "тренировал" if "coach" in (h.get("note") or "") else "работал в" if re.search(r"analyst|manager", h.get("note") or "") else "играл за"
                    ex.append({"tag": "Связь", "kind": "link", "text": f"{ra}{na} ({teams[ia]['name']}) раньше {role} {h['team']}: {_ym(h['from'])} — {_ym(h['to'])}."})
        for b in range(a + 1, len(people)):
            ib, nb, rb, hb = people[b]
            for x in ha:
                for y in hb:
                    nt = (x.get("note") or "") + " " + (y.get("note") or "")
                    if _tkey(x["team"]) != _tkey(y["team"]) or re.search(r"inactive|coach|analyst|manager|streamer|org", nt):  # только время, когда оба играли
                        continue
                    lo, hi = max(x["from"], y["from"]), min(x["to"] or today, y["to"] or today)
                    if hi <= lo or _span_days(lo, hi) < 60:  # короткие пересечения (пара недель) — не связь
                        continue
                    if ia == ib and not x["to"] and not y["to"]:  # нынешняя общая команда (хоть и под старым названием) — не связь
                        continue
                    if any(same_team(x["team"], k) for k in tkeys):  # в команде соперника/своей — это уже «раньше играл за …»
                        continue
                    key = (min(na, nb), max(na, nb), _tkey(x["team"]))
                    if key in seen:
                        continue
                    seen.add(key)
                    per = f"{_ym(lo)} — {_ym(hi if hi != today else None)}"
                    if ia != ib:
                        cross.append({"tag": "Связь", "kind": "link", "text": f"{ra}{na} ({teams[ia]['name']}) и {rb}{nb} ({teams[ib]['name']}) вместе играли в {x['team']}: {per}."})
                    else:  # одноклубники — одной строкой на команду прошлого: «В Sharks Esports вместе играли …»
                        g = mates.setdefault((ia, _tkey(x["team"])), {"team": x["team"], "who": [], "lo": lo, "hi": hi})
                        for w in (ra + na, rb + nb):
                            if w not in g["who"]:
                                g["who"].append(w)
                        g["lo"], g["hi"] = min(g["lo"], lo), max(g["hi"], hi)
    def who_txt(ws):
        pl = [w for w in ws if not w.startswith("тренер ")] + [w for w in ws if w.startswith("тренер ")]
        return ", ".join(pl[:-1]) + " и " + pl[-1] if len(pl) > 1 else pl[0]
    mt = [{"tag": "Связь", "kind": "link", "text": f"{teams[ia]['name']}: {who_txt(g['who'])} раньше вместе играли в {g['team']} ({_yr(g['lo'], g['hi'], today)})."}
          for (ia, _), g in sorted(mates.items(), key=lambda kv: (-len(kv[1]["who"]), kv[1]["lo"]))]
    return (cross + ex + mt)[:20]


def build_facts(d: dict, prev: dict | None) -> list | None:
    key = str(d["id"])
    stats_facts = code_facts(d)
    c = facts_cache.get(key)
    story = None
    if c and (parse_iso(c.get("t")) or NOW) > NOW - timedelta(hours=FACTS_TTL_H):
        story = c["story"]
    elif llm_ok():
        inp = facts_input(d)
        if not inp.get("news_week"):
            inp = None
        else:
            inp = {"match": inp.get("match"), "news_week": inp["news_week"],
                   "teams": [{"name": inp[k]["name"], "nicks": [p["nick"] for p in inp[k].get("players") or []]}
                             for k in ("team1", "team2") if k in inp]}
        data = json.dumps(inp, ensure_ascii=False) if inp else ""
        res = parse_json_loose(giga_chat(FACTS_SYSTEM, data[:14000], 1800, model=os.environ.get("GIGACHAT_FACTS_MODEL", "GigaChat-2-Pro"))) if inp else {"facts": []}
        allowed = _numbers(data)
        news_items = ((d.get("news") or {}).get("items") or [])[:15]
        failed = inp is not None and res is None
        story = []
        for f in (res or {}).get("facts") or []:
            if not isinstance(f, dict) or not f.get("text"):
                continue
            if not _numbers(f["text"]) <= allowed:
                continue  # число, которого нет в данных, — модель что-то посчитала или придумала
            if not _risky_ok(f["text"], data):
                continue  # «три турнира подряд», «чемпион», «впервые» — только если это прямо есть в данных
            if re.search(r"нет новост|не поступал|не было новост|^\s*нет\b|не найден|отсутству", f["text"], re.IGNORECASE):
                continue
            if re.search(r"капитан\w* (команды|является)|является капитан|на позиции AWP|позицию AWP|играет на AWP|в аренде из|"
                         r"последн\w+ (личн\w+ )?встреч", f["text"], re.IGNORECASE) and not re.search(r"стал|назнач|перешёл|перешел|подписал", f["text"], re.IGNORECASE):
                continue  # это видно в профилях и в блоке встреч
            if LIVE_NOISE.search(f["text"]) and not HAS_SUBSTANCE.search(f["text"]):
                continue  # ход матча (камбэки, эко, счёт по раундам) — не факт для эфира
            tag = f.get("tag") if f.get("tag") in ("Новости", "Цитата", "Интервью", "Трансфер", "Слухи", "Конфликт", "Достижения", "Особенности") else "Новости"
            story.append({"tag": tag, "text": f["text"].strip(), "src": fact_source(f, news_items)})
        story = story[:10]
        if failed:
            story = (c or {}).get("story")  # GigaChat не ответил — оставим прошлое и попробуем в следующий раз
        else:
            facts_cache[key] = {"t": iso(NOW), "story": story}
    elif c:
        story = c.get("story")
    items15 = ((d.get("news") or {}).get("items") or [])[:15]
    for f in story or []:
        if not f.get("src"):
            f["src"] = fact_source(f, items15)  # старые факты из кэша — тоже со ссылкой на новость
    facts, seen = [], []
    for f in (story or []) + stats_facts:
        tok = title_tokens(f["text"])
        if any(len(tok & o) / max(1, len(tok | o)) >= 0.5 for o in seen):
            continue  # тот же смысл уже есть
        seen.append(tok)
        facts.append(f)
    return facts[:20] or None

# ---------------------------------------------------------------- main

_mvp_new = [0]
MVP_PER_RUN = int(os.environ.get("MVP_PER_RUN", "30"))  # страниц игроков HLTV за сбор; сбор раз в час (было 80 раз в 3 ч)


def hltv_ids_from_cache() -> None:
    """id игроков HLTV со страниц команд и рейтинга из прошлых сборов — без запросов. Нужно в ЛЮБОМ режиме:
    быстрый сбор (stats.yml) тоже пересобирает карточки, и без этих id затирал у игроков MVP и мажоры (06.11)."""
    for v in roster_cache.values():  # прежние ники с Liquipedia — до очереди HLTV (Techno4K → techno)
        for p in (((v or {}).get("data") or {}).get("players") or []) + (((v or {}).get("data") or {}).get("coach") or []):
            remember_aka(p.get("nick"), p.get("aka"))
    for k, v in list(hltv_cache.items()):
        if k.startswith("tpl:") or k == "rkpl":
            for n, x in ((v or {}).get("data") or {}).items():
                hltv_player_ids.setdefault(n, x)
        elif k == "cpl":
            for n, x in ((v or {}).get("data") or {}).items():
                hltv_coach_ids.setdefault(n, x)


def hltv_players_warm() -> None:
    """Очередь страниц игроков HLTV: сначала те, о ком ничего нет, потом давно не обновлённые; ближайшие матчи — вперёд.
    Отказавшие недавно страницы ждут своей паузы и не стоят в начале. Всё полученное до остановки остаётся в кэше,
    следующий сбор продолжает с того же места очереди."""
    hltv_ids_from_cache()
    nicks: list = []
    forms: dict = {}  # ник → форма его команды (турнир, дата серии)
    files = sorted((load_json(f, {}) or {} for f in (OUT / "match").glob("*.json")), key=lambda d: d.get("begin_at") or "9999")
    coaches: set = set()
    # тёзки с ручной страницей HLTV (HLTV_ID_FIX, Brain из Betclic): без «кто это» очередь их пропускала — 27.11
    fixwho: dict = {}

    def mark_fix(pls):
        for p in pls:
            w = pimg_key(p.get("nick") or "", p.get("first_name") or p.get("name"))
            if p.get("nick") and w in HLTV_ID_FIX:
                fixwho.setdefault(p["nick"], set()).add(w)
    soon: dict = {}  # ник → начало ближайшего матча в ближайшие 3 дня (или идущего)
    for d in files:
        bt = parse_iso(d.get("begin_at"))
        near = bt is not None and NOW - timedelta(hours=8) < bt < NOW + timedelta(days=3)
        for t in d.get("teams") or []:
            ps = [p.get("nick") for p in (t.get("players") or []) + (t.get("coach") or [])]
            mark_fix(t.get("players") or [])
            if near:
                for n in ps:
                    if n and (n not in soon or d["begin_at"] < soon[n]):
                        soon[n] = d["begin_at"]
            coaches |= {norm(p.get("nick")) for p in t.get("coach") or []}
            nicks += ps
            for n in ps:
                forms.setdefault(n, t.get("form") or [])
    for f in sorted((OUT / "team").glob("*.json")):
        d = load_json(f, {}) or {}
        ps = [p.get("nick") for p in (d.get("roster") or []) + (d.get("coach") or [])]
        mark_fix(d.get("roster") or [])
        coaches |= {norm(p.get("nick")) for p in d.get("coach") or []}
        nicks += ps
        for n in ps:
            forms.setdefault(n, d.get("form") or [])
    running = [tour_norm(x) for x in CURRENT_TOURS]
    def event_ended_since(n, since):
        """Команда игрока доиграла турнир после прошлой проверки — могли дать MVP, мог закончиться мейджор."""
        end: dict = {}
        for x in forms.get(n) or []:
            tn = x.get("tournament") or ""
            if not tn or any(tour_same(tn, r) for r in running):
                continue
            if (x.get("date") or "") > since:
                return True
            end[tn] = max(end.get(tn) or "", x.get("date") or "")
        # MVP на HLTV дают не сразу после финала: если страницу читали раньше, чем через 2 дня после последней серии
        # турнира, — перечитать ещё раз, когда 2 дня прошли (11.11: xertioN — MVP IEM Beijing, а страница прочитана в день финала)
        for d in end.values():
            t2 = parse_iso(d)
            if t2 and since < iso(t2 + timedelta(days=2)) and t2 + timedelta(days=2) <= NOW:
                return True
        return False
    queue = []
    for i, (n, who) in enumerate((n, w) for n in dict.fromkeys(x for x in nicks if x) for w in [None] + sorted(fixwho.get(n) or ())):
        isc = norm(n) in coaches and not who
        pl, kp, _ = hltv_ref(n, isc, who)
        if not pl:
            continue
        c = hltv_cache.get(f"{kp}:{pl['id']}")
        old = kp == "pinfo5" and any(hltv_cache.get(f"{v}:{pl['id']}") for v in ("pinfo4", "pinfo3", "pinfo2", "pinfo"))
        rank = 0 if not c and not old else 1 if not c else 2  # ничего нет → старая версия → давно не обновлялось
        cd = (c or {}).get("data") or {}
        short = bool(cd.get("majors")) and len(cd.get("major_events") or []) < cd["majors"]  # список мейджоров неполный
        if short and (c.get("fix") or 0) < 1:
            rank = 1
        if c and (not c.get("wfix3") or not c.get("ph1") or kp == "cinfo1" and not c.get("pref")):  # 26.11: ph1 — фото игрока; без этого игроки ближайших матчей в очередь не попадали  # 25.11: тренерам — ссылка на страницу игрока; 24.11: первые/вторые места из всех таблиц достижений — перечитать всех
            rank = 1
        # MVP и мейджоры меняются только по итогам турниров: страницу перечитываем, когда команда доиграла турнир
        # после прошлой проверки, а без этого — раз в 3 недели (раньше — каждую неделю всех подряд)
        if (c and (parse_iso(c.get("t")) or NOW) > NOW - timedelta(days=PINFO_TTL_DAYS) and not event_ended_since(n, c.get("t") or "")
                and rank != 1):
            continue
        # сначала — все, кто играет в ближайшие 3 дня (по времени матча), в любой ступени; потом остальные по ступеням
        queue.append((0 if n in soon else 1, soon.get(n) or "", rank, (c or {}).get("t") or "", i, n, isc, who or ""))
    queue.sort()
    done = 0
    for *_, n, isc, who in queue:
        if _mvp_new[0] >= MVP_PER_RUN or _hltv_blocked[0]:
            break
        try:
            if hltv_player_info(n, force=True, coach=isc, who=who or None):
                done += 1
        except Exception as e:
            warn(f"Игрок HLTV {n}: {e!r}")
    print(f"HLTV игроки: в очереди {len(queue)}, обновлено {done}, запросов {_mvp_new[0]}" + (" (HLTV попросил остановиться)" if _hltv_blocked[0] else ""))


PINFO_TTL_DAYS = 21
# мейджоры, в названии которых нет слова Major (как их пишет HLTV): без этого у ветеранов в списке меньше, чем в счётчике
# (06.11: у FalleN 19 мейджоров, в окне 13 — не было ESL One Cologne 2015/2016, MLG Columbus 2016, IEM Katowice 2019…)
MAJOR_RX = re.compile(r"(?i)major|dreamhack winter 201[34]|ems one katowice 2014|esl one (?:katowice 2015|cologne 201[456])"
                      r"|cluj-napoca 2015|columbus 2016|iem katowice 2019")


def hltv_player_info(nick: str, force: bool = False, coach: bool = False, who: str | None = None) -> dict | None:
    """Тренер, который раньше играл (TaZ, Xizt, zonic): к трофеям/мейджорам/MVP со страницы тренера добавляются
    его трофеи игроком (владелец 25.11: «у TaZ не 3 трофея — он же играл»)."""
    d = _hltv_person_info(nick, force, coach, who)
    if not (coach and d and d.get("pref")):
        return d
    k = norm(nick)
    if k not in hltv_player_ids:
        hltv_player_ids[k] = d["pref"]
    pd = _hltv_person_info(nick, force, False) or {}
    if not pd:
        return d
    u = lambda a, b: list(dict.fromkeys((a or []) + (b or [])))
    m = dict(d)
    for f in ("trophies", "event_wins", "event_seconds", "major_events", "mvp_events"):
        m[f] = u(pd.get(f), d.get(f))
    m["win_teams"] = {**(pd.get("win_teams") or {}), **(d.get("win_teams") or {})}
    m["mvp"] = max(d.get("mvp") or 0, pd.get("mvp") or 0, len(m["mvp_events"]))
    m["majors"] = (d.get("majors") or 0) + (pd.get("majors") or 0)
    m["major_wins"] = (d.get("major_wins") or 0) + (pd.get("major_wins") or 0)
    m["photo"] = pd.get("photo") or d.get("photo")  # портрет со страницы игрока — точно его
    return m


def _hltv_person_info(nick: str, force: bool = False, coach: bool = False, who: str | None = None) -> dict | None:
    """Со страницы игрока HLTV: медали MVP, сколько мейджоров сыграл и выиграл. Кэш на 3 недели, до MVP_PER_RUN новых
    страниц за запуск. Тренер (coach=True) — со страницы тренера: мейджоры, места и трофеи его команд как тренера
    (разметка та же: «Majors played/won», achievement-table, trophy-row-trophy — сверено 06.11 на /coach/1084/fierce)."""
    pl, kp, pp = hltv_ref(nick, coach, who)
    if not pl:
        return None
    key = f"{kp}:{pl['id']}"
    c = hltv_cache.get(key)
    no_ev = c and ((c.get("data") or {}).get("mvp") and not (c.get("data") or {}).get("mvp_events") and not c.get("mvfix") or not c.get("wfix3") or not c.get("ph1")
                   or kp == "cinfo1" and not (c.get("pref") and c.get("ph2")))
    if c and kp == "cinfo1" and not c.get("ph2"):  # 03.12: портрет со страницы тренера мог быть чужим (B1ad3 → Aleksib)
        (c.get("data") or {}).pop("photo", None)
    if c and not no_ev and (not force or _mvp_new[0] >= MVP_PER_RUN) and (parse_iso(c.get("t")) or NOW) > NOW - timedelta(days=PINFO_TTL_DAYS):
        return c["data"]  # свежее — из кэша; очередь (force) перечитывает тех, чья команда доиграла турнир
    # 24.11: у тренеров (Xizt — 2 MVP) был счётчик без списка: на странице тренера MVP только в подсказке значка — перечитать один раз
    if kp == "pinfo5":
        c = c or hltv_cache.get(f"pinfo4:{pl['id']}") or hltv_cache.get(f"pinfo3:{pl['id']}") or hltv_cache.get(f"pinfo2:{pl['id']}") or hltv_cache.get(f"pinfo:{pl['id']}")  # старая запись (без названий мейджоров) — пока не перечитали
    path = f"{pp}/{pl['id']}/{pl['slug']}"
    if _mvp_new[0] >= MVP_PER_RUN or _hltv_blocked[0] or STATS or hltv_page_skip(path):
        return c["data"] if c else None  # лимит, стоп или страница недавно отказывала — берём что есть
    _mvp_new[0] += 1
    h = hltv_get(path)
    if not h:
        return c["data"] if c else None
    b = re.sub(r"\s+", " ", h)
    mvp = 0
    m = re.search(r'title="MVP winner at:[^"]*"[^>]*>(?:<img[^>]*>)?\s*<div class="mvp-count">(\d+)</div>', b)
    if m:
        mvp = int(m.group(1))
    elif re.search(r'title="MVP winner at:', b):
        mvp = 1
    tm = re.search(r'<div class="stat">(\d+)</div><div class="description">Total MVPs', b)
    if tm:
        mvp = int(tm.group(1))
    ev = []
    i = b.find('id="MVPs"')
    if i >= 0:
        seg = b[i:i + 40000]
        j = seg.find("</table>")
        for e in re.findall(r'<div class="trophy-event"><a [^>]*>([^<]+)</a>', seg[:j if j > 0 else None]):
            e = _html.unescape(e).strip()
            if e and e not in ev:
                ev.append(e)
    if not ev:  # страница тренера: списка нет, турниры — в подсказке значка «MVP winner at: A, B»
        tt = re.search(r'title="MVP winner at:\s*([^"]+)"', b)
        if tt:
            for e in re.split(r"\s*(?:,|<br\s*/?>|&lt;br&gt;|\n)\s*(?=[A-Z0-9])", _html.unescape(tt.group(1))):
                e = e.strip(" ,")
                if e and e not in ev:
                    ev.append(e)
    if ev:
        mvp = max(mvp, len(ev))
    pm = re.search(r'<div class="stat">(\d+)</div><div class="description">Majors? played', b)
    wm = re.search(r'<div class="stat">(\d+)</div><div class="description">Majors? won', b)
    # места на турнирах — таблица .achievement-table (так её разбирают gigobyte/HLTV и hltv-scraper-api):
    # строка .team, место в .achievement, турнир в .tournament-name-cell a
    mj, wins, seconds, wteams = [], [], [], {}
    # 24.11: победы на замене (jks — IEM Katowice 2022 за FaZe) не попадают в ряд трофеев — первые места берём из ВСЕХ
    # таблиц достижений (первая — мейджоры, дальше — остальные турниры); мейджоры по-прежнему из первой
    ks = [m_.start() for m_ in re.finditer("achievement-table", b)]
    for ti, k in enumerate(ks):
        seg = b[k:k + 200000].split("</table>", 1)[0]
        for row in re.split(r'<tr[^>]*class="[^"]*\bteam\b', seg)[1:]:
            # место: <div class="text-ellipsis achievement "><i class="fa fa-trophy "></i>1/4 final</div> (разметка HLTV, 11.2026)
            m_pl = re.search(r'class="[^"]*\bachievement\b[^"]*"[^>]*>(?:\s*<i[^>]*>\s*</i>)?\s*([^<]+?)\s*<', row)
            m_ev = re.search(r'class="tournament-name-cell"[^>]*>.*?<a [^>]*href="/events/\d+/[^"]*"[^>]*>(?:<[^>]+>)*\s*([^<]+?)\s*<', row)
            if not m_ev:
                continue
            name, place = _html.unescape(m_ev.group(1)).strip(), (m_pl.group(1).strip() if m_pl else "")
            if ti == 0 and MAJOR_RX.search(name):
                lab = name + (f" — {place}" if place else "")
                if lab not in mj:
                    mj.append(lab)
            if re.match(r"1st$|winner", place, re.I) and name not in wins and not QUAL_RX.search(name):
                wins.append(name)
                # 25.11: команда из строки достижения (jks — IEM Katowice 2022 за FaZe на замене, в истории Liquipedia этого нет)
                m_tm = re.search(r'href="/team/\d+/[^"]*"[^>]*>(?:\s*<img[^>]*>)*\s*(?:<[^>]+>\s*)*([^<]+?)\s*<', row) \
                    or re.search(r'<img[^>]*class="[^"]*team-logo[^"]*"[^>]*title="([^"]+)"', row) \
                    or re.search(r'<img[^>]*title="([^"]+)"[^>]*class="[^"]*team-logo', row)
                if m_tm and _html.unescape(m_tm.group(1)).strip():
                    wteams[name] = _html.unescape(m_tm.group(1)).strip()
            elif re.match(r"2nd$|runner", place, re.I) and name not in seconds and not QUAL_RX.search(name):
                seconds.append(name)  # вторые места — владелец 24.11
    # трофеи игрока: ряд .trophy-row-trophy (название — в title картинки) и подписи span.trophyDescription
    tro = []
    # класс ячейки бывает с добавками (у трофеев, выигранных на замене, — свой класс): 24.11 у jks на HLTV 5 трофеев, у нас было 4
    cells = re.findall(r'<td class="trophy-row-trophy[^"]*"[^>]*>(.*?)</td>', b)  # в ячейке команды несколько трофеев подряд
    for t in [x for c0 in cells for x in re.findall(r'<img[^>]*title="([^"]+)"', c0)] + re.findall(r'class="trophyDescription"[^>]*title="([^"]+)"', b):
        t = _html.unescape(t).strip()
        if t and t not in tro and not re.search(r"(?i)top\s*\d+|\btop20\b|player of the year", t):  # значки «топ-20 HLTV» — не трофеи
            tro.append(t)
    if not mj:  # запасной разбор: любые ссылки на события со словом Major
        for e in re.findall(r'<a href="/events/\d+/[^"]+"[^>]*>(?:<[^>]+>)*\s*([^<]*Major[^<]*)<', b):
            e = _html.unescape(e).strip()
            if e and re.search(r"20\d\d", e) and e not in mj:
                mj.append(e)
    yr = lambda x: (re.findall(r"20\d\d", x) or ["0"])[-1]
    mj.sort(key=yr, reverse=True)
    old = (c or {}).get("data") or {}
    if not mj and old.get("major_events"):  # новый разбор ничего не нашёл — старый список мажоров не теряем
        mj = list(old["major_events"])
    d = {"mvp": mvp, "mvp_events": ev, "majors": int(pm.group(1)) if pm else 0, "major_wins": int(wm.group(1)) if wm else 0,
         "major_events": mj, "trophies": tro[:40], "event_wins": wins[:40], "event_seconds": seconds[:40], "win_teams": wteams}
    d["mvp_events"] = [str(x) for x in d["mvp_events"]] if isinstance(d["mvp_events"], list) else []
    # фото игрока (портрет «bodyshot» с img-cdn.hltv.org) — для окна «📷» (владелец 26.11: у PandaScore часто лица не видно)
    # 03.12: на странице тренера портреты игроков его команды — у B1ad3 было фото Aleksib (и ещё у 8 тренеров).
    # Берём портрет, только если в alt/title ник этого человека; без ника в подписи — только на странице игрока.
    me = {leet(norm(nick)), leet(norm(pl.get("slug") or ""))} - {""}
    for tag in re.findall(r"<img[^>]+>", b):
        if "bodyshot" in tag and "placeholder" not in tag and "blankplayer" not in tag:
            ms_ = re.search(r'src="(https://img-cdn\.hltv\.org/[^"]+)"', tag)
            if not ms_:
                continue
            cap = " ".join(_html.unescape(x) for x in re.findall(r'(?:alt|title)="([^"]*)"', tag))
            nk = re.findall(r"'([^']+)'", cap)
            if nk:
                if not any(leet(norm(x)) in me for x in nk):
                    continue
            elif kp == "cinfo1":
                continue
            d["photo"] = _html.unescape(ms_.group(1))
            break
    if kp == "cinfo1":  # 25.11: у тренера-бывшего игрока (TaZ) на странице тренера ссылка на его страницу игрока
        sl = leet(norm(nick))
        for pid, slug in re.findall(r'href="/player/(\d+)/([\w.-]+)"', b):
            if leet(norm(slug)) == sl:
                d["pref"] = {"id": int(pid), "slug": slug}
                break
    hltv_cache[key] = {"t": iso(NOW), "data": d, "fix": 1, "mvfix": 1, "wfix2": 1, "wfix3": 1, "pref": 1, "ph1": 1, "ph2": 1}  # fix=1 — разобрано с полным списком мейджоров (MAJOR_RX)
    return d


_d2_recent: list = []


def d2_recent_matches() -> list[dict]:
    """Лента результатов dust2.us за последний месяц (одна страница, ~350 матчей): id и slug. Без HLTV."""
    if not _d2_recent:
        h = re.sub(r"\s+", " ", d2_get("/results") or "")
        dates = {mid: int(ms) for mid, ms in re.findall(r'href="/matches/(\d+)/[^"#?]+" class="match-time-info">.{0,300}?data-date="(\d{12,})"', h)}
        seen = set()
        for mid, slug in re.findall(r'href="/matches/(\d+)/([^"#?]+)"', h):
            if mid not in seen:
                seen.add(mid)
                dt = iso(datetime.fromtimestamp(dates[mid] / 1000, tz=timezone.utc)) if mid in dates else None
                _d2_recent.append({"id": mid, "slug": slug, "day": None, "date": dt})
        _d2_recent.append(None)  # метка «уже загружали», даже если пусто
    return [x for x in _d2_recent if x]


def attach_veto(sd: dict) -> None:
    """Полное вето серии (dust2.us): кто что банил и пикал, какая карта осталась третьей."""
    if sd.get("veto") is not None:
        return
    names = [(t or {}).get("name") or "" for t in sd.get("teams") or []]
    d0 = parse_iso(sd.get("date"))
    if len(names) < 2 or not d0:
        return
    def variants(n):
        return {x for x in (norm(n), norm(re.sub(r"^(the|team)\s+|\s+(team|esports|gaming)$", "", n, flags=re.IGNORECASE))) if len(x) >= 2}
    va, vb = variants(names[0]), variants(names[1])
    # 1) последний месяц — прямо с ленты dust2, без HLTV
    if NOW - d0 < timedelta(days=28):
        for mt in d2_recent_matches():
            sl = norm(mt["slug"])
            if not (any(x in sl for x in va) and any(x in sl for x in vb)):
                continue
            v = veto_cache.get(f"match:{mt['id']}")
            if not (v and any(x.get("team") for x in v.get("steps") or [])):
                v = hltv_veto(mt)
            if v and not v.get("date") and mt.get("date"):
                v["date"] = mt["date"]  # в кэше вето без даты — берём из ленты
            vd = parse_iso((v or {}).get("date"))
            if v and v.get("steps") and vd and abs((vd - d0).total_seconds()) < 40 * 3600:
                sd["veto"] = v["steps"]
                return
    # старше месяца не ищем: владельцу не нужно, а это лишние запросы к HLTV


ODDS_LOG_F = OUT / "odds_log.json"
odds_log: dict = {}


def odds_log_put(m: dict, bids: list, win: list, provider, scores=None) -> None:
    """Журнал прогнозов: последняя линия до начала матча — чтобы потом сравнить с итогом."""
    if not odds_log:
        odds_log.update((load_json(ODDS_LOG_F, {}) or {}).get("entries") or {})
    st = parse_iso(m.get("start_date"))
    if not st or st < NOW:
        return  # после начала линия уже лайвовая — в журнал не пишем
    e = odds_log.setdefault(str(m.get("id")), {})
    e.update({"slug": m.get("slug"), "begin": m.get("start_date"), "ids": bids, "p": win, "prov": provider, "t": iso(NOW)})
    if scores:
        e["sc"] = scores  # исходы серии до начала — на них замораживается прогноз матча


def odds_prematch(bids: list, begin: str | None) -> dict | None:
    """Последняя линия до начала матча из журнала (шанс на победу и, если есть, исходы) — в порядке команд bids."""
    if not odds_log:
        odds_log.update((load_json(ODDS_LOG_F, {}) or {}).get("entries") or {})
    bg = parse_iso(begin or "")
    for e in odds_log.values():
        ids = e.get("ids") or []
        if sorted(ids) != sorted(bids) or not e.get("p"):
            continue
        eb = parse_iso(e.get("begin") or "")
        if bg and eb and abs((eb - bg).total_seconds()) > 36 * 3600:
            continue
        flip = ids != list(bids)
        win = list(reversed(e["p"])) if flip else list(e["p"])
        sc = [{"score": ":".join(reversed(x["score"].split(":"))) if flip else x["score"], "p": x["p"]} for x in e.get("sc") or []]
        return {"win": win, "scores": sc, "provider": e.get("prov")}
    return None


def series_outcomes(pw: float, bo: int) -> list:
    """Исходы серии из шанса на серию (без линии на счёт): шанс карты подбирается под шанс серии."""
    lo, hi = 0.0, 1.0
    for _ in range(40):
        mid = (lo + hi) / 2
        ser = mid if bo == 1 else mid ** 3 * (10 - 15 * mid + 6 * mid * mid) if bo == 5 else mid * mid * (3 - 2 * mid)
        lo, hi = (mid, hi) if ser < pw else (lo, mid)
    p = (lo + hi) / 2
    need = bo // 2 + 1
    dist: dict = {}
    def walk(a, b, pr):
        if a == need or b == need:
            dist[(a, b)] = dist.get((a, b), 0) + pr
            return
        walk(a + 1, b, pr * p)
        walk(a, b + 1, pr * (1 - p))
    walk(0, 0, 1.0)
    return [{"score": f"{a}:{b}", "p": round(100 * v)} for (a, b), v in sorted(dist.items(), key=lambda kv: -kv[1])]


VRS_LOG_F = OUT / "vrs_log.json"
vrs_log: dict = {}


def vrs_log_put(brief: dict, bids: list, rows: list, O: dict | None) -> None:
    """Журнал прогноза VRS: последний прогноз до начала матча (место и очки при победе каждой из команд)."""
    if not O or not O.get("win0") or not O.get("win1") or len(bids) != 2:
        return
    st = parse_iso(brief.get("begin_at"))
    if not st or st < NOW:
        return
    if not vrs_log:
        vrs_log.update((load_json(VRS_LOG_F, {}) or {}).get("entries") or {})
    vrs_log[str(brief["id"])] = {
        "begin": brief.get("begin_at"), "slug": _bo3_slug.get(tuple(bids)), "ids": bids, "t": iso(NOW),
        "names": [r["name"] for r in rows], "cur": [[r["rank"], r["points"]] for r in rows],
        "pred": [[[x["rank"], x["delta"]] for x in O["win0"]], [[x["rank"], x["delta"]] for x in O["win1"]]]}
    if O.get("raw") and O.get("kind"):  # сырой прогноз (без поправки) — по нему считается поправка vrs_calib
        vrs_log[str(brief["id"])].update(raw=O["raw"], kind=O["kind"], tkey=O.get("tkey"))


PICK_LOG_F = OUT / "pick_log.json"
pick_log: dict = {}


def pick_log_put(d: dict) -> None:
    """Журнал «Вероятного пика»: последний прогноз вето до начала матча и до настоящего вето (потом сверяем с dust2)."""
    P = d.get("prediction") or {}
    st = parse_iso(d.get("begin_at") or "")
    if not P.get("steps") or not st or st <= NOW or d.get("veto_now") or d.get("tbd"):
        return
    if not pick_log:
        pick_log.update((load_json(PICK_LOG_F, {}) or {}).get("entries") or {})
    pick_log[str(d["id"])] = {"begin": d.get("begin_at"), "t": iso(NOW), "names": [t.get("name") for t in d["teams"]],
                              "bo": d.get("bo"), "steps": P["steps"]}


def pick_log_resolve() -> None:
    """Сверка журнала пика с настоящим вето (итоги турниров, dust2): пики команд, первый бан, десайдер, сыгранные карты."""
    if not pick_log:
        pick_log.update((load_json(PICK_LOG_F, {}) or {}).get("entries") or {})
    if not pick_log:
        return
    real = {}
    for f in (OUT / "results").glob("*.json"):
        for m in (load_json(f, {}) or {}).get("matches") or []:
            if m.get("veto") and len(m.get("teams") or []) == 2:
                real.setdefault(frozenset(norm(t.get("name")) for t in m["teams"]), []).append(m)
    for e in pick_log.values():
        st = parse_iso(e.get("begin"))
        if "res" in e or not st or st > NOW - timedelta(hours=2):
            continue
        cand = [m for m in real.get(frozenset(norm(n) for n in e["names"]), []) if abs((parse_iso(m.get("date") or "") or st) - st) <= timedelta(hours=36)]
        if not cand:
            if st < NOW - timedelta(days=5):
                e["res"] = None  # вето так и не нашлось
            continue
        V = cand[0]["veto"]
        side = lambda tn: 0 if norm(tn) == norm(e["names"][0]) else 1 if norm(tn) == norm(e["names"][1]) else None
        act = [{"team": side(x.get("team")) if x.get("team") else None, "act": x["act"], "map": x["map"]} for x in V]
        pr = e["steps"]
        pk = lambda L, i: {norm(x["map"]) for x in L if x["act"] == "pick" and x["team"] == i}
        bans = lambda L: [x for x in L if x["act"] == "ban"]
        dec = lambda L: next((norm(x["map"]) for x in L if x["act"] == "decider"), None)
        played = lambda L: {norm(x["map"]) for x in L if x["act"] != "ban"}
        e["res"] = {
            "picks": sum(len(pk(pr, i) & pk(act, i)) for i in (0, 1)), "picks_n": sum(len(pk(act, i)) for i in (0, 1)),
            "first_ban": bool(bans(pr) and bans(act) and norm(bans(pr)[0]["map"]) == norm(bans(act)[0]["map"])),
            "decider": dec(pr) is not None and dec(pr) == dec(act),
            "played": len(played(pr) & played(act)), "played_n": len(played(act))}
    for k in [k for k, e in pick_log.items() if (parse_iso(e.get("begin")) or NOW) < NOW - timedelta(days=120)]:
        del pick_log[k]
    done = [e["res"] for e in pick_log.values() if e.get("res")]
    summ = {"n": len(done)}
    if done:
        pct = lambda a, b: round(100 * a / b) if b else None
        summ.update({
            "picks": pct(sum(r["picks"] for r in done), sum(r["picks_n"] for r in done)),
            "first_ban": pct(sum(r["first_ban"] for r in done), len(done)),
            "decider": pct(sum(r["decider"] for r in done), len(done)),
            "played": pct(sum(r["played"] for r in done), sum(r["played_n"] for r in done))})
    save_json(PICK_LOG_F, {"updated": iso(NOW), "summary": summ, "entries": pick_log})


def vrs_log_resolve(table: list[dict]) -> None:
    """Итог по журналу VRS: победитель (bo3.gg) и настоящие место и очки после матча по живому рейтингу.
    Снимок берём на первом полном сборе, где очки хоть одной команды изменились (не раньше 6 ч после начала),
    а если не изменились за 3 дня — то, что есть. Сводка: средняя ошибка в очках, как часто угадано место."""
    if not vrs_log:
        vrs_log.update((load_json(VRS_LOG_F, {}) or {}).get("entries") or {})
    if not vrs_log:
        return
    by = {norm(r["name"]): r for r in table or []}
    asked = 0
    for e in vrs_log.values():  # 11.11: FUT нашёлся как чужая «FUT» с 148 места (−854 очка) — такие итоги не считаем
        if e.get("act") and any(abs(x[1]) > 250 for x in e["act"]):
            e["act"] = None
            e["bad"] = "команда не найдена в рейтинге"

    def row_for(name, cur):  # строка рейтинга: по названию, иначе по сокращению; очки должны быть рядом с прежними
        r = by.get(norm(name)) or (vrs_find({"name": name}, table) if table else None)
        return r if r and abs(r["points"] - cur[1]) <= 250 else None

    def next_started(e, st):  # у команды уже начался следующий матч — его очки смешаются с этим
        nm = {norm(n) for n in e["names"]}
        for o in vrs_log.values():
            ob = parse_iso(o.get("begin"))
            if o is not e and ob and st < ob <= NOW and nm & {norm(n) for n in o.get("names") or []}:
                return True
        return False

    for e in vrs_log.values():
        st = parse_iso(e.get("begin"))
        if "act" in e or not st or st > NOW - timedelta(hours=3):  # раньше 6 ч: успеваем до следующего матча команды
            continue
        if "w" not in e and e.get("slug") and asked < 60:
            asked += 1
            try:
                x = bo3(f"/matches/{e['slug']}")
            except Exception:
                x = None
            w = (x or {}).get("winner_team_id")
            if w in (e.get("ids") or []):
                e["w"] = e["ids"].index(w)
        if e.get("w") not in (0, 1):
            if st < NOW - timedelta(days=4):
                e["act"] = None  # итога нет — больше не ждём
            continue
        now = [row_for(n, e["cur"][i]) for i, n in enumerate(e["names"])]
        if not by or not all(now):
            if st < NOW - timedelta(days=4):
                e["act"], e["bad"] = None, "команда не найдена в рейтинге"
            continue
        if next_started(e, st):
            e["act"], e["bad"] = None, "следующий матч начался раньше, чем сдвинулись очки"
            continue
        moved = any(now[i]["points"] != e["cur"][i][1] for i in (0, 1))
        if moved or st < NOW - timedelta(days=3):
            e["act"] = [[r["rank"], r["points"] - e["cur"][i][1]] for i, r in enumerate(now)]
            e["act_t"] = iso(NOW)
    for k in [k for k, e in vrs_log.items() if (parse_iso(e.get("begin")) or NOW) < NOW - timedelta(days=120)]:
        del vrs_log[k]
    done = [e for e in vrs_log.values() if e.get("act") and e.get("w") in (0, 1)]
    summ = {"n": len(done)}
    if done:
        err, rank_ok, rank_near, n = 0.0, 0, 0, 0
        for e in done:
            pr = e["pred"][e["w"]]
            for i in (0, 1):
                n += 1
                err += abs(pr[i][1] - e["act"][i][1])
                rank_ok += pr[i][0] == e["act"][i][0]
                rank_near += abs(pr[i][0] - e["act"][i][0]) <= 1
        summ.update({"points_mae": round(err / n, 1), "rank_exact": round(100 * rank_ok / n), "rank_pm1": round(100 * rank_near / n)})
    save_json(VRS_LOG_F, {"updated": iso(NOW), "summary": summ, "entries": vrs_log})


def odds_log_resolve() -> None:
    """Итоги матчей из журнала (bo3.gg) и сводка: как часто фаворит букмекера побеждал."""
    if not odds_log:
        odds_log.update((load_json(ODDS_LOG_F, {}) or {}).get("entries") or {})
    if not odds_log:
        return
    n_new = 0
    for k, e in sorted(odds_log.items(), key=lambda kv: kv[1].get("begin") or ""):
        if "w" in e or n_new >= 60:
            continue
        st = parse_iso(e.get("begin"))
        if not st or st > NOW - timedelta(hours=5):
            continue
        try:
            x = bo3(f"/matches/{e['slug']}")
        except Exception:
            x = None
        n_new += 1
        if not x:
            continue
        w = x.get("winner_team_id")
        if not w and x.get("status") == "finished" and x.get("team1_score") is not None:
            w = x.get("team1_id") if (x.get("team1_score") or 0) > (x.get("team2_score") or 0) else x.get("team2_id")
        ids = e.get("ids") or []
        if w and w in ids:
            e["w"] = ids.index(w)
        elif st < NOW - timedelta(days=3):
            e["w"] = None  # отменён или без итога — больше не спрашиваем
    for k in [k for k, e in odds_log.items() if (parse_iso(e.get("begin")) or NOW) < NOW - timedelta(days=120)]:
        del odds_log[k]
    done = [e for e in odds_log.values() if e.get("w") in (0, 1) and e.get("p")]
    summ = {"n": len(done)}
    if done:
        fav = [e for e in done if e["p"][0] != e["p"][1]]
        summ["fav_won"] = round(100 * sum(1 for e in fav if e["p"][e["w"]] > e["p"][1 - e["w"]]) / max(1, len(fav)))
        summ["brier"] = round(sum((e["p"][0] / 100 - (1 if e["w"] == 0 else 0)) ** 2 for e in done) / len(done), 3)
        bins = {}
        for e in done:
            pf = max(e["p"]); b = min(90, pf // 10 * 10)
            c = bins.setdefault(f"{b}-{b + 9}", [0, 0]); c[0] += 1; c[1] += 1 if e["p"][e["w"]] == pf else 0
        summ["by_prob"] = {kb: {"n": c[0], "fav_won": round(100 * c[1] / c[0])} for kb, c in sorted(bins.items())}
    save_json(ODDS_LOG_F, {"updated": iso(NOW), "summary": summ, "entries": odds_log})
    print(f"Прогнозы букмекера: сыграно {summ['n']}, фаворит победил {summ.get('fav_won', '—')}%, Брайер {summ.get('brier', '—')}")


def devig(coeffs: list) -> list:
    """Коэффициенты → честные вероятности. Не делим наценку поровну, а степенным методом: букмекер (особенно
    с высокой наценкой, как Thunderpick) закладывает больше маржи в андердога, поэтому фаворит у него недооценён.
    Ищем k: сумма (1/c)^k = 1 — так получаются вероятности ближе к линии точных букмекеров (Pinnacle)."""
    q = [1 / c for c in coeffs if c and c > 1]
    if len(q) != len(coeffs) or sum(q) <= 1:
        t = sum(q) or 1
        return [x / t for x in q] if q else []
    lo, hi = 1.0, 3.0
    for _ in range(60):
        k = (lo + hi) / 2
        if sum(x ** k for x in q) > 1:
            lo = k
        else:
            hi = k
    p = [x ** ((lo + hi) / 2) for x in q]
    t = sum(p)
    return [x / t for x in p]


_bo3_starter: dict = {}
_bo3_slug: dict = {}


_bo3_cur: dict = {}


def bo3_odds(bids: list) -> dict | None:
    """Коэффициенты букмекеров на ближайший матч двух команд (bo3.gg) → вероятности победы и точного счёта."""
    if len(bids) != 2 or not all(bids):
        return None
    res = bo3_team_matches(bids[0], {"page[limit]": 20, "sort": "start_date", "filter[matches.status][in]": "upcoming,current"})
    m = next((x for x in res if {x.get("team1_id"), x.get("team2_id")} == set(bids)), None)
    if m:  # вето обычно начинает вторая команда в паре bo3.gg (так в ~72% из 357 серий BO3)
        _bo3_starter[tuple(bids)] = bids.index(m.get("team2_id")) if m.get("team2_id") in bids else 0
        _bo3_slug[tuple(bids)] = m.get("slug")  # для журнала VRS: по нему потом узнаём победителя
        _bo3_cur[tuple(bids)] = m  # сам матч bo3: когда идёт — по нему сыгранные карты для блока «Вето»
    bu = (m or {}).get("bet_updates") or {}
    c1, c2 = (bu.get("team_1") or {}).get("coeff"), (bu.get("team_2") or {}).get("coeff")
    if not c1 or not c2 or min(c1, c2) < 1.02:
        return None  # нет линии или матч уже фактически решён
    flip = m.get("team1_id") == bids[1]
    p1 = devig([c1, c2])[0]
    out = {"win": [round(100 * (1 - p1 if flip else p1)), round(100 * (p1 if flip else 1 - p1))], "provider": bu.get("provider")}
    sc = {}
    for mk in bu.get("additional_markets") or []:
        mt = re.match(r"score_(\d)_(\d)$", mk.get("bet_type") or "")
        if mt and mk.get("coeff") and mk["coeff"] > 1.0:
            a, b = int(mt.group(1)), int(mt.group(2))
            sc[(b, a) if flip else (a, b)] = 1 / mk["coeff"]
    if len(sc) >= 3:
        ks = list(sc.keys()); pv = devig([1 / sc[k] for k in ks])
        sc = dict(zip(ks, pv))
        out["scores"] = [{"score": f"{a}:{b}", "p": round(100 * v)} for (a, b), v in sorted(sc.items(), key=lambda kv: -kv[1])]
    try:
        odds_log_put(m, bids, out["win"], bu.get("provider"), out.get("scores"))
    except Exception as e:
        warn(f"Журнал прогнозов: {e!r}")
    return out


# ---------------------------------------------------------------- OddsPapi: линии Pinnacle (и рынка) на серию и на каждую карту
# Ключ — секрет ODDSPAPI_KEY (бесплатный тариф). Проверка 06.11 на ~130 картах тир-1: победитель карты по линии угадан в 62%
# (по винрейтам карт — ~53%); счёт карты линия почти не сдвигает — только при фаворите карты ≥80% проигравший берёт ~5 раундов.
ODDSPAPI_KEY = os.environ.get("ODDSPAPI_KEY", "").strip()
OP_API = "https://api.oddspapi.io/v4"
OP_CACHE_F = CACHE / "oddspapi.json"
op_cache: dict = load_json(OP_CACHE_F, {})
_op = {"last": 0.0, "off": False}
OP_PER = {"First": 1, "Second": 2, "Third": 3, "Fourth": 4, "Fifth": 5}


OP_MONTH_BUDGET = int(os.environ.get("OP_MONTH_BUDGET", "236"))  # в кабинете OddsPapi лимит 240 в месяц; 4 — на случай, если параллельные сборы чуть недосчитали


def op_used() -> dict:
    """Счётчик запросов за месяц — отдельный для каждого вида сбора (кэши новостей и сборщика сливаются по максимуму,
    так что общий счётчик терял бы запросы); всего потрачено — сумма. Возвращает запись своего вида сбора."""
    m = NOW.strftime("%Y-%m")
    u = op_cache.get("used") or {}
    if u.get("m") != m:
        # в ноябре 2026 до подключения уже ушло 33 запроса на проверки (кабинет OddsPapi, 06.11) — учитываем с запасом
        u = {"m": m, "base": 40 if m == "2026-11" else 0}
        op_cache["used"] = u
    kind = "news" if os.environ.get("NEWS_ONLY") == "1" else "stats" if STATS else "full"
    u.setdefault(kind, 0)
    u["_k"] = kind
    return u


def op_spent() -> int:
    u = op_used()
    return int(u.get("base") or 0) + sum(int(u.get(k) or 0) for k in ("news", "stats", "full"))


def op_on_pace() -> bool:
    """Тратим не быстрее графика: к этому дню месяца — не больше доли лимита (запас на запросы после вето)."""
    import calendar
    days = calendar.monthrange(NOW.year, NOW.month)[1]
    return op_spent() <= OP_MONTH_BUDGET * NOW.day / days


def op_get(path: str, **q):
    """Запрос к OddsPapi: не чаще раза в 2.6 с; счётчик запросов за месяц (не больше OP_MONTH_BUDGET);
    429 — пауза и один повтор; отказ по ключу/лимиту — пауза (кончился месячный лимит — до 1-го числа).
    В журнал — только путь и код ошибки (в адресе ключ)."""
    if not ODDSPAPI_KEY or _op["off"]:
        return None
    off = parse_iso(op_cache.get("off_until"))
    if off and off > NOW:
        return None
    u = op_used()
    if op_spent() >= OP_MONTH_BUDGET:
        return None
    for k in range(2):
        u[u["_k"]] = int(u.get(u["_k"]) or 0) + 1
        wait = 2.6 - (time.time() - _op["last"])
        if wait > 0:
            time.sleep(wait)
        _op["last"] = time.time()
        stats["oddspapi_requests"] = stats.get("oddspapi_requests", 0) + 1
        try:
            return json.loads(http_get(OP_API + path + "?" + urllib.parse.urlencode({**q, "apiKey": ODDSPAPI_KEY}),
                                       {"Accept": "application/json"}, timeout=60, retry429=False))
        except urllib.error.HTTPError as e:
            try:
                body = e.read()[:400].decode("utf-8", "replace")
            except Exception:
                body = ""
            monthly = bool(re.search(r"(?i)quota|monthly|month|plan|limit exceeded|upgrade", body))
            if e.code == 429 and k == 0 and not monthly:
                time.sleep(8)
                continue
            if e.code in (401, 402, 403, 429):
                nxt = (NOW.replace(day=1) + timedelta(days=32)).replace(day=1, hour=0, minute=5, second=0, microsecond=0)
                op_cache["off_until"] = iso(nxt if monthly else NOW + timedelta(hours=6))
                _op["off"] = True
            clean = re.sub(r"apiKey=[^&\s]+", "apiKey=…", body)[:160]
            warn(f"OddsPapi {path}: HTTP {e.code} {clean}")
            return None
        except Exception as e:
            warn(f"OddsPapi {path}: {type(e).__name__}")
            return None
    return None


def op_markets() -> dict:
    """Нужные рынки CS2: id → [вид, номер карты, линия] и названия исходов. Каталог перечитываем раз в неделю."""
    c = op_cache.get("mk") or {}
    if c.get("m") and (parse_iso(c.get("t")) or NOW) > NOW - timedelta(days=60):
        return c
    rows = op_get("/markets")
    if not isinstance(rows, list):
        return c
    out, names = {}, {}
    for m in rows:
        if m.get("sportId") != 17:
            continue
        nm = m.get("marketName") or ""
        mm = re.match(r"(First|Second|Third|Fourth|Fifth) Map Winner", nm)
        kind = ("win", 0) if nm == "Winner" else ("map", OP_PER[mm.group(1)]) if mm else ("cs", 0) if nm == "Correct Map Score" else None
        if kind:
            out[str(m["marketId"])] = [kind[0], kind[1], m.get("handicap")]
            names[str(m["marketId"])] = {str(o["outcomeId"]): o.get("outcomeName") for o in m.get("outcomes") or []}
    c = {"t": iso(NOW), "m": out, "o": names}
    op_cache["mk"] = c
    return c


def op_fixtures(need: bool = False) -> list:
    """Матчи CS2 на 3 дня вперёд — из кэша; новый запрос, только если нужного матча в нём нет и список старше 12 ч."""
    c = op_cache.get("fx") or {}
    if c.get("list") is not None and (not need or (parse_iso(c.get("t")) or NOW) > NOW - timedelta(hours=12)):
        return c["list"]
    rows = op_get("/fixtures", sportId=17, **{"from": (NOW - timedelta(days=1)).strftime("%Y-%m-%d"), "to": (NOW + timedelta(days=3)).strftime("%Y-%m-%d")})
    if not isinstance(rows, list):
        return c.get("list") or []
    lst = [{"id": f.get("fixtureId"), "a": f.get("participant1Name"), "b": f.get("participant2Name"), "t": f.get("startTime"), "odds": f.get("hasOdds")}
           for f in rows if f.get("fixtureId")]
    op_cache["fx"] = {"t": iso(NOW), "list": lst}
    return lst


def op_find(teams: list, begin: str | None) -> tuple | None:
    """Матч OddsPapi для наших двух команд: (fixture, flip) — flip, если у них команды в обратном порядке."""
    def keys(t):
        n = t.get("name") or ""
        return {k for k in (norm(n), norm(t.get("acronym")), norm(re.sub(r"(?i)^(the|team)\s+|\s+(team|esports|gaming|club|cs2?)$", "", n))) if k}
    def same(ks, x):
        g = norm(x)
        g2 = norm(re.sub(r"(?i)^(the|team)\s+|\s+(team|esports|gaming|club|cs2?)$", "", x or ""))
        return any(k == g or k == g2 or (len(k) >= 4 and (k in g or g2 in k)) for k in ks if g)
    if len(teams) != 2:
        return None
    ka, kb = keys(teams[0]), keys(teams[1])
    bt = parse_iso(begin)
    for attempt in (False, True):
        hit = _op_scan(op_fixtures(attempt), ka, kb, bt, same)
        if hit:
            return hit
    return None


def _op_scan(lst, ka, kb, bt, same):
    for f in lst:
        ft = parse_iso(f.get("t"))
        if bt and ft and abs((ft - bt).total_seconds()) > 14 * 3600:
            continue
        if same(ka, f["a"]) and same(kb, f["b"]):
            return f, False
        if same(ka, f["b"]) and same(kb, f["a"]):
            return f, True
    return None


def op_veto_ready(d: dict) -> bool:
    return any(x.get("act") in ("pick", "decider") for x in (d.get("veto_now") or {}).get("steps") or [])


def op_lines(d: dict) -> dict | None:
    """Линии на матч: шанс первой команды карточки на серию, на каждую карту (1–3/5) и точный счёт серии.
    Pinnacle, если у него есть рынок, иначе медиана по всем букмекерам. Лимит — 240 запросов в месяц, поэтому
    только тир-1 и не больше двух запросов на матч: «до вето» — за 2 ч до начала, если тратим не быстрее графика
    (`op_on_pace`), и «после вето» — как только на dust2 появилось вето (линии уже под настоящие карты); вето нет,
    а до начала меньше 10 мин — «последний» запрос. После начала не перечитываем (прогноз заморожен)."""
    if not ODDSPAPI_KEY or str(d.get("tier") or "").lower() != "s" or len(d.get("teams") or []) != 2:
        return None
    st0 = parse_iso(d.get("begin_at"))
    soon = st0 is not None and NOW < st0 <= NOW + timedelta(hours=2)  # только до начала: после — линия уже «живая»
    ck = f"m:{d.get('id')}"
    if ck in op_cache and op_cache[ck].get("fid"):
        f = {"id": op_cache[ck]["fid"], "t": op_cache[ck].get("t0")}
        flip = op_cache[ck].get("flip", False)
    else:
        if not soon:
            return None
        hit = op_find(d.get("teams") or [], d.get("begin_at"))
        if not hit:
            return None
        f, flip = hit
        op_cache[ck] = {"fid": f["id"], "flip": flip, "t0": f.get("t"), "t": iso(NOW)}
    base = f"od:{f['id']}"
    have = {k: op_cache.get(f"{base}:{k}") for k in ("veto", "last", "pre")}
    stage = None
    if soon and f.get("odds") is not False:
        if op_veto_ready(d) and not have["veto"]:
            stage = "veto"
        elif not any(have.values()) and st0 - NOW <= timedelta(minutes=10):
            stage = "last"
        elif not any(have.values()) and op_on_pace():
            stage = "pre"
    c = next((v for v in have.values() if v), None) or {}
    if stage:
        mk = op_markets()
        od = op_get("/odds", fixtureId=f["id"])
        bo = (od or {}).get("bookmakerOdds") if isinstance(od, dict) else None
        if bo is not None and mk.get("m"):
            per: dict = {}  # (вид, номер) → {книга: p первой команды OddsPapi}; для счёта — {книга: {счёт: p}}
            for slug, b in bo.items():
                if b.get("suspended"):
                    continue
                for mid, m in (b.get("markets") or {}).items():
                    info = mk["m"].get(str(mid))
                    if not info:
                        continue
                    pr = {}
                    for oid, o in (m.get("outcomes") or {}).items():
                        x = ((o.get("players") or {}).get("0") or {})
                        if x.get("price") and x["price"] > 1 and x.get("active", True):
                            pr[mk["o"].get(str(mid), {}).get(str(oid), oid)] = 1 / x["price"]
                    if info[0] == "cs":
                        if len(pr) >= 3:
                            t = sum(pr.values())
                            per.setdefault(("cs", 0), {})[slug] = {k: v / t for k, v in pr.items()}
                    elif "1" in pr and "2" in pr:
                        per.setdefault((info[0], info[1]), {})[slug] = pr["1"] / (pr["1"] + pr["2"])
            def pick(k):
                v = per.get(k) or {}
                if "pinnacle" in v:
                    return v["pinnacle"], "pinnacle"
                xs = sorted(x for x in v.values() if isinstance(x, float))
                return (xs[len(xs) // 2], f"рынок ({len(xs)})") if xs else (None, None)
            win, src = pick(("win", 0))
            maps = {}
            for n in range(1, 6):
                pm, s2 = pick(("map", n))
                if pm is not None:
                    maps[str(n)] = [round(pm, 4), s2]
            cs = (per.get(("cs", 0)) or {})
            csp = cs.get("pinnacle") or (next(iter(cs.values())) if len(cs) == 1 else None)
            if csp is None and cs:  # медиана по книгам для каждого счёта, потом нормировка
                ks = {k for v in cs.values() for k in v}
                med = {k: sorted(v.get(k, 0.0) for v in cs.values())[len(cs) // 2] for k in ks}
                t = sum(med.values()) or 1
                csp = {k: v / t for k, v in med.items()}
            c = {"t": iso(NOW), "stage": stage, "lines": {"win": [round(win, 4), src] if win is not None else None, "maps": maps, "cs": csp, "books": len(bo)}}
            op_cache[f"{base}:{stage}"] = c
    L = c.get("lines")
    if not L:
        return None
    fl = lambda p: (1 - p) if flip else p
    out = {"win": fl(L["win"][0]) if L.get("win") else None, "win_src": (L.get("win") or [None, None])[1],
           "maps": {int(n): fl(v[0]) for n, v in (L.get("maps") or {}).items()},
           "map_src": next((v[1] for v in (L.get("maps") or {}).values()), None), "books": L.get("books")}
    if L.get("cs"):
        sc = {}
        for k, v in L["cs"].items():
            mt = re.match(r"(\d):(\d)$", str(k))
            if mt:
                a, b2 = int(mt.group(1)), int(mt.group(2))
                sc[(b2, a) if flip else (a, b2)] = v
        out["scores"] = [{"score": f"{a}:{b2}", "p": round(100 * v)} for (a, b2), v in sorted(sc.items(), key=lambda kv: -kv[1])]
    return out


def op_veto_sync() -> None:
    """Каждые 5 минут (вместе с вето dust2): у матча тир-1, где только что появилось вето (или вето нет, а до начала
    меньше 10 мин), пересчитываем прогноз — op_lines возьмёт линию под настоящие карты. Один запрос на матч."""
    if not ODDSPAPI_KEY:
        return
    n = 0
    for f in (OUT / "match").glob("*.json"):
        d = load_json(f, None)
        if not d or str(d.get("tier") or "").lower() != "s" or len(d.get("teams") or []) != 2:
            continue
        st0 = parse_iso(d.get("begin_at"))
        if not st0 or not (NOW < st0 <= NOW + timedelta(hours=2)):
            continue
        m = op_cache.get(f"m:{d.get('id')}") or {}
        base = f"od:{m.get('fid')}"
        have = m.get("fid") and any(op_cache.get(f"{base}:{k}") for k in ("veto", "last", "pre"))
        need = (op_veto_ready(d) and not (m.get("fid") and op_cache.get(f"{base}:veto"))) or (not have and st0 - NOW <= timedelta(minutes=10))
        if not need:
            continue
        hb = _hltv_blocked[0]
        _hltv_blocked[0] = True  # к HLTV — только в полном сборе: рейтинг VRS здесь берётся из кэша
        try:
            P = build_prediction(d, [t.get("bo3_id") for t in d["teams"]])
        except Exception as e:
            warn(f"Прогноз после вето {f.stem}: {e!r}")
            continue
        finally:
            _hltv_blocked[0] = hb
        if P:
            d["prediction"] = P
            save_json(f, d)
            n += 1
    print(f"OddsPapi: прогнозов по линии после вето — {n}, запросов в этом месяце {op_spent()} из {OP_MONTH_BUDGET}")


def build_prediction(d: dict, bids: list) -> dict | None:
    """Вероятное вето (по вето команд за 3 месяца), счёт на картах (по винрейту карт) и исходы серии."""
    V = d.get("veto") or {}
    vt = V.get("teams") or []
    table = {r["map"]: r for r in (d.get("maps") or {}).get("table") or []}
    if len(vt) < 2 or not all(vt) or not table:
        return None
    seen: dict = {}
    for t in vt:
        for key in ("picks", "bans", "deciders"):
            for mp, c in t.get(key) or []:
                seen[mp] = seen.get(mp, 0) + c
    pool = [mp for mp, _ in sorted(seen.items(), key=lambda kv: -kv[1])][:7]
    if len(pool) < 7:
        pool += [mp for mp in table if mp not in pool][:7 - len(pool)]
    def wr(i, mp):  # винрейт на карте со «сжатием» к 50%: при малом числе игр крайним значениям не верим
        r = table.get(mp)
        t = r["teams"][i] if r else {"won": 0, "played": 0}
        return (t["won"] + 1.5) / (t["played"] + 3)
    def pmap(mp):  # вероятность, что карту выиграет первая команда (log5)
        a, b = wr(0, mp), wr(1, mp)
        return a * (1 - b) / (a * (1 - b) + b * (1 - a))
    # Выбор на каждом шаге вето (проверено на ~390 сериях с настоящим вето dust2: десайдер угадывается в ~34% против 24%
    # у прежнего способа, пики — 43% против 41%; см. tools/veto_backtest.py):
    #   бан  = как часто команда банит карту (свежие матчи весомее) + её первый бан + насколько соперник на карте сильнее;
    #   пик  = как часто команда пикает карту + насколько она на карте сильнее соперника + что уже пикала именно против него.
    bans_done = [0, 0]
    opp_key = [norm(vt[1].get("team")), norm(vt[0].get("team"))]
    def choose(i, act, left):
        t = vt[i]
        if not t.get("pr") and not t.get("br"):  # старые данные без весов — как раньше
            cnt = dict(t.get("bans" if act == "ban" else "picks") or [])
            if act == "ban":
                for mp, c in t.get("first_bans") or []:
                    cnt[mp] = cnt.get(mp, 0) + c
            own = (lambda mp: wr(i, mp)) if act == "pick" else (lambda mp: -wr(i, mp))
            return max(left, key=lambda mp: (cnt.get(mp, 0), own(mp)))
        def sc(mp):
            dx = wr(i, mp) - wr(1 - i, mp)
            if act == "ban":
                v = (t.get("br") or {}).get(mp, 0) - 2 * dx
                if bans_done[i] == 0:
                    v += (t.get("fr") or {}).get(mp, 0)
                return v
            return (t.get("pr") or {}).get(mp, 0) + 2 * dx + 0.1 * ((t.get("vs") or {}).get(opp_key[i]) or {}).get(mp, 0)
        mp = max(left, key=sc)
        if act == "ban":
            bans_done[i] += 1
        return mp
    odds = bo3_odds(bids) if len(bids) == 2 and all(bids) else None
    st0 = _bo3_starter.get(tuple(bids), 0) if len(bids) == 2 else 0
    # в именных группах (Group A, B… — GSL у IEM, ESL, FISSURE) вето чаще начинает команда ниже в VRS:
    # сильный посев выбирает и уступает первый бан (проверка на 357 сериях: начинающий 72% → 79%, пики 33% → 35%)
    if re.search(r"(?i)\bgroup\s+[a-h]\b", d.get("stage") or "") and len(d.get("teams") or []) == 2:
        try:
            tab = vrs_table()
            rr = [(vrs_find(t, tab) or {}).get("rank") for t in d["teams"]]
            if all(rr) and rr[0] != rr[1]:
                st0 = 0 if rr[0] > rr[1] else 1
        except Exception as e:
            warn(f"Начинающий вето: {e!r}")
    bo = int(d.get("bo") or 3)
    order = {1: [(0, "ban"), (1, "ban"), (0, "ban"), (1, "ban"), (0, "ban"), (1, "ban")],
             3: [(0, "ban"), (1, "ban"), (0, "pick"), (1, "pick"), (0, "ban"), (1, "ban")],
             5: [(0, "ban"), (1, "ban"), (0, "pick"), (1, "pick"), (0, "pick"), (1, "pick")]}.get(bo)
    if not order:
        return None
    if st0 == 1:
        order = [(1 - i, act) for i, act in order]
    left, steps, maps = list(pool), [], []
    for i, act in order:
        if not left:
            break
        mp = choose(i, act, left)
        left.remove(mp)
        steps.append({"team": i, "act": act, "map": mp})
        if act == "pick":
            maps.append({"map": mp, "by": i})
    if left:
        steps.append({"team": None, "act": "decider", "map": left[0]})
        maps.append({"map": left[0], "by": None})
    # Без коэффициентов: основа — разница очков VRS (проверка на 122 сериях последних 45 дней: угадан победитель в 74%,
    # Брайер 0.18), а винрейты на картах лишь слегка сдвигают карту — сами по себе они почти не лучше монетки.
    # С коэффициентами — карты считаются от шанса букмекера на серию (так проценты карт с ним согласованы).
    pv = None
    ps = None
    try:
        opl = op_lines(d)
    except Exception as e:
        warn(f"OddsPapi линии: {e!r}")
        opl = None
    try:
        if opl and opl.get("win") is not None:
            ps = min(0.97, max(0.03, opl["win"]))  # Pinnacle (или рынок) точнее одной линии Thunderpick
        elif odds and odds.get("win"):
            ps = min(0.97, max(0.03, odds["win"][0] / 100))
        else:
            tbl = vrs_table()
            ra, rb = (vrs_find(t, tbl) if tbl else None for t in (d.get("teams") or [{}, {}])[:2])
            if ra and rb and ra.get("points") and rb.get("points"):
                ps = 1 / (1 + 10 ** (-(ra["points"] - rb["points"]) / 400))
        if ps is not None:
            lo, hi = 0.0, 1.0  # вероятность выиграть карту, при которой серия BO3 выигрывается с вероятностью ps
            for _ in range(40):
                mid = (lo + hi) / 2
                ser = mid if bo == 1 else mid ** 3 * (10 - 15 * mid + 6 * mid * mid) if bo == 5 else mid * mid * (3 - 2 * mid)
                if ser < ps:
                    lo = mid
                else:
                    hi = mid
            pv = (lo + hi) / 2
    except Exception as e:
        warn(f"Прогноз по VRS: {e!r}")
    def pmap2(mp):
        if pv is None:
            return pmap(mp)
        lg = math.log(pv / (1 - pv)) + 1.0 * (wr(0, mp) - wr(1, mp))
        return 1 / (1 + math.exp(-lg))
    probs = [pmap2(x["map"]) for x in maps]
    mline = (opl or {}).get("maps") or {}
    for i in range(len(probs)):  # линия на карту N (в порядке игры) — точнее винрейтов
        if mline.get(i + 1) is not None:
            probs[i] = min(0.97, max(0.03, mline[i + 1]))
    # Счёт карты — по реальным картам (2482 карты, 06.11): проигравший берёт 7–8 раундов почти независимо от разницы
    # в силе (медиана 8; при шансе фаворита на серию ≥85% — 7), овертайм ~15% при близких командах и ~11% при явном
    # фаворите. Прежняя формула через «шанс раунда» почти всегда давала 13:11 и была хуже даже постоянного 13:8.
    fav = max(ps, 1 - ps) if ps is not None else 0.6
    for i, (x, p) in enumerate(zip(maps, probs)):
        lose = 7 if fav >= 0.85 else 8
        if mline.get(i + 1) is not None and max(p, 1 - p) >= 0.8:
            lose = 5  # явный фаворит карты по линии: проигравший в среднем ~5 раундов (проверка 06.11)
        x["p"] = round(100 * p)
        x["score"] = [13, lose] if p >= 0.5 else [lose, 13]
        x["ot"] = 15 if fav < 0.8 else 11  # шанс допов на карте, %
    need = bo // 2 + 1
    dist: dict = {}
    def walk(k, a, b, pr):
        if a == need or b == need or k >= len(probs):
            dist[(a, b)] = dist.get((a, b), 0) + pr
            return
        walk(k + 1, a + 1, b, pr * probs[k])
        walk(k + 1, a, b + 1, pr * (1 - probs[k]))
    walk(0, 0, 0, 1.0)
    outcomes = [{"score": f"{a}:{b}", "p": round(100 * v)} for (a, b), v in sorted(dist.items(), key=lambda kv: -kv[1])]
    res = {"steps": steps, "maps": maps, "outcomes": outcomes, "source": "статистика", "t": iso(NOW)}
    if odds:
        res["odds"] = odds
        if odds.get("scores"):
            res["outcomes"], res["source"] = odds["scores"], "букмекеры"
            res["provider"] = odds.get("provider")
        elif odds.get("win"):  # 24.11: точного счёта у линии нет (BO1 мейджора) — исходы всё равно от линии, а не «по VRS»
            if bo == 1:
                res["outcomes"] = [{"score": "1:0", "p": odds["win"][0]}, {"score": "0:1", "p": odds["win"][1]}]
            res["source"], res["provider"] = "букмекеры", odds.get("provider")
    if opl:
        if opl.get("scores") and len(opl["scores"]) >= 3:
            res["outcomes"], res["source"], res["provider"] = opl["scores"], "букмекеры", opl.get("win_src")
        elif mline or opl.get("win") is not None:
            res["source"] = "букмекеры"  # исходы посчитаны из линий на карты и на серию
        if mline:
            res["map_lines"] = [round(100 * mline[n]) if mline.get(n) is not None else None for n in range(1, len(maps) + 1)]
        res["lines_src"] = opl.get("map_src") or opl.get("win_src")
        if opl.get("win") is not None:
            w = round(100 * min(0.97, max(0.03, opl["win"])))
            res["win"] = [w, 100 - w]  # шанс на серию в шапке матча — по Pinnacle/рынку
    top = res["outcomes"][0]["score"] if res["outcomes"] else ""
    if bo == 3 and top in ("2:0", "0:2") and len(maps) == 3:
        maps[2]["score"] = [0, 0]  # самый вероятный исход — 2:0, до десайдера дело не дойдёт
    return res


# временные названия на турнирах (PGL Major Singapore 2026: беттинг-спонсоров в Сингапуре нельзя) → обычное название команды
TEAM_TEMP_NAMES = {"gosh": "BC.Game", "theone": "1win", "bbteam": "BetBoom", "pvision": "PARIVISION"}
_roster_idx: list = []


def team_by_roster(players: list[dict], name: str | None = None) -> str | None:
    """Команда под другим названием (PandaScore «PVISION» = PARIVISION): ≥3 игроков совпадают с составом
    страницы команды из рейтинга. Возвращает название со страницы команды."""
    if not _roster_idx:
        for f in (OUT / "team").glob("*.json"):
            d = load_json(f, {}) or {}
            ks = {norm(p.get("nick")) for p in (d.get("roster") or [])} - {""}
            if d.get("name") and len(ks) >= 3:
                _roster_idx.append((d["name"], ks))
        _roster_idx.append(("", set()))  # индекс собран (даже пустой)
    best, bn = None, 0
    for tn, ks in _roster_idx:
        n = sum(1 for p in players if nick_find(p.get("nick") or "", ks))
        if n > bn:
            best, bn = tn, n
    if bn >= 3 and best and norm(best) != norm(name):
        return best
    return None


def fill_from_event(players: list, tname: str, names: list, ps_players: list) -> list:
    """27.11: на Liquipedia в составе меньше пяти (Astralis: аренда Anlelele на мейджор там не записана) — недостающих
    берём из заявки HLTV на этот турнир (страницы стадий в кэше, без новых запросов)."""
    if not players or len(players) >= 5 or not tname:
        return players
    keys = {norm(n) for n in names if n} - {""}
    lu = None
    for nm in (tname, f"{tname} Stage 1", f"{tname} Stage 2", f"{tname} Stage 3"):
        for tn, l in (((hltv_cache.get("event3:" + nm) or {}).get("data") or {}).get("lineups") or {}).items():
            if norm(tn) in keys and len(l) >= 5:
                lu = l
    if not lu:
        return players
    have = {norm(p.get("nick")) for p in players}
    by_ps = {norm(p.get("nick")): p for p in ps_players or []}
    for x in lu:
        if len(players) >= 5:
            break
        if norm(x["nick"]) in have:
            continue
        pp = by_ps.get(norm(x["nick"]), {})
        hltv_player_ids.setdefault(norm(x["nick"]), {"id": x["id"], "slug": x["slug"]})
        # 28.11: в составе команды на Liquipedia его нет — имя, страна, возраст, история и фото со страницы самого игрока
        pg = ""
        try:
            pg = (lp_pages([x["nick"]]) or {}).get(x["nick"], "") or ""
        except Exception as e:
            warn(f"Liquipedia, страница игрока {x['nick']}: {e!r}")
        mm = re.search(r"^\|\s*(?:romanized_name|name)\s*=\s*([^\n|}]+)", pg, re.M)
        nm = mm.group(1).strip() if mm else None
        ib_ = infobox(pg) if pg else ""
        birth = birth_date(pg) if pg else None
        owner = infobox_team(pg) if pg else None
        tags = ["В заявке на турнир"] + ([f"В аренде из {owner}"] if owner and norm(owner) not in keys else [])
        roles = player_roles(pg)[0] if pg else []
        players.append({"id": pp.get("id"), "nick": x["nick"],
                        "first_name": pp.get("first_name") or (nm.split(" ", 1)[0] if nm else None),
                        "last_name": pp.get("last_name") or (nm.split(" ", 1)[1] if nm and " " in nm else None),
                        "nationality": pp.get("nationality") or (infobox_cc(pg) if pg else None),
                        "age": age_from(birth) or pp.get("age"), "birth": birth, "image": pp.get("image"),
                        "lp_img": (lp_param(ib_, "image") or "").strip() or None,
                        "tags": tags + [r for r in roles if r not in tags],
                        "aka": (lp_aka(pg) if pg else None) or None, "hist": (lp_history(pg) if pg else None) or None,
                        "rel": (lp_rel(pg) if pg else None) or None})
        print(f"Состав {sorted(keys)[0]}: {x['nick']} — из заявки HLTV на {tname}")
    return players


def build_detail(m: dict, prev: dict | None) -> dict:
    brief = match_brief(m)
    teams, bids, hists = [], [], []
    for t in brief["teams"]:
        full = fetch_team(t["id"])
        players = [player_brief(p) for p in full.get("players") or [] if p.get("active", True)]
        alt = TEAM_TEMP_NAMES.get(norm(full.get("name") or t.get("name"))) or team_by_roster(players, full.get("name") or t.get("name"))  # «PVISION» у PandaScore — это PARIVISION
        if alt:
            t["_alt"] = alt
        lpr = lp_roster({**t, "name": full.get("name") or t.get("name")})
        if not lpr and alt:
            lpr = lp_roster({**t, "id": "n:" + norm(alt), "name": alt})
        ps_players = players
        players, coach = merge_roster(players, lpr)
        players = fill_from_event(players, tournament_label(m), [t.get("name"), full.get("name"), alt], ps_players)
        if not alt:  # у PandaScore состава нет — узнаём по составу с Liquipedia
            alt = team_by_roster(players, full.get("name") or t.get("name"))
            if alt:
                t["_alt"] = alt
        try:
            add_pronunciation(players + coach)
        except Exception as e:
            warn(f"Произношение: {e!r}")
        fix_names(players)
        bid = bo3_team_id({**t, "slug": full.get("slug") or t.get("slug")})
        if not bid and alt:
            bid = team_by_name(alt)
        hist = bo3_history(bid) if bid else []
        if not bo3_roster_ok(bid, hist, players):  # на bo3 под этим названием другая/пустая команда — ищем по составу
            b2 = bo3_by_roster([full.get("name") or t.get("name")] + ([alt] if alt else []) + team_name_cands(t.get("name"), players), players)
            if b2 and b2 != bid:
                print(f"bo3: {t.get('name')} — по составу это команда {b2} (было {bid})")
                bid, hist = b2, bo3_history(b2)
        add_alias(bid, t.get("name"), t.get("acronym"), t.get("slug"), full.get("name"), full.get("acronym"))
        if not coach and bid and len(players) > 5:  # состава с Liquipedia нет, а у PandaScore больше пятерых — оставляем тех, кто играл последние карты
            recent = set()
            for m0 in hist[:2]:
                for g in bo3_games(m0)[:3]:
                    det = details_cache.get(str(g.get("id"))) or {}
                    recent |= {norm(x.get("nick")) for x in det.get("players") or [] if x.get("tid") == bid}
            if len(recent) >= 5:
                kept = [p for p in players if norm(p.get("nick")) in recent]
                if len(kept) >= 5:
                    players = kept
        bids.append(bid)
        hists.append(hist)
        teams.append({**t, "bo3_id": bid, "players": players, "coach": coach, "form": build_form(bid, hist) if bid else []})
    detail = {**brief, "teams": teams, "updated": iso(NOW)}
    one = len(teams) < 2
    if one:  # соперник ещё не известен: карточка с одной командой, статистику пары не считаем
        nm = re.sub(r"^[^:]*:\s*", "", brief.get("name") or "")
        detail["tbd"] = True
        detail["tbd_side"] = 0 if re.match(r"(?i)^tbd\s+vs\b", nm) else 1
        if prev and prev.get("opp"):
            detail["opp"] = prev["opp"]
        if teams and bids[0]:  # карты и стороны известной команды — на её месте в паре, половина соперника пустая
            pb, ph = [None, None], [[], []]
            k = 1 - detail["tbd_side"]
            pb[k], ph[k] = bids[0], hists[0]
            try:
                detail["maps"] = build_maps(pb, ph)
                detail["sides"] = build_sides(pb, ph)
            except Exception as e:
                warn(f"Карты одной команды: {e!r}")
    if len(bids) == 2 and all(bids):
        detail["h2h"] = build_h2h(bids[0], bids[1], hists[0])
    else:
        detail["h2h"] = []
    if not one:
        detail["maps"] = build_maps(bids, hists)
        detail["sides"] = build_sides(bids, hists)
        try:
            detail["veto"] = build_veto(teams)
        except Exception as e:
            warn(f"Вето: {e!r}")
        try:
            detail["prediction"] = build_prediction(detail, bids)
        except Exception as e:
            warn(f"Прогноз: {e!r}")
        try:
            pick_log_put(detail)
        except Exception as e:
            warn(f"Журнал пика: {e!r}")
        # после начала матча прогноз не меняем: шанс на победу и исходы (2:0, 2:1…) — как перед матчем
        # (линия букмекера по ходу игры прыгает — владелец 06.11)
        bg = parse_iso(detail.get("begin_at") or "")
        started = (detail.get("status") in ("running", "finished")) or (bg is not None and bg <= NOW)
        if started and prev and prev.get("prediction"):
            P0 = dict(prev["prediction"])
            if not P0.get("frozen"):  # первая заморозка: линия из журнала до начала (карточка могла успеть поймать лайв)
                pm = odds_prematch(bids, detail.get("begin_at")) if len(bids) == 2 and all(bids) else None
                if pm and not P0.get("lines_src"):  # линия OddsPapi в прошлой карточке уже была до начала — её и оставляем
                    sc = pm["scores"] or series_outcomes(pm["win"][0] / 100, int(detail.get("bo") or 3))
                    P0["odds"] = {**(P0.get("odds") or {}), "win": pm["win"], "scores": sc, "provider": pm["provider"] or (P0.get("odds") or {}).get("provider")}
                    P0["outcomes"], P0["source"] = sc, "букмекеры"
                P0["frozen"] = iso(NOW)
            detail["prediction"] = P0
    for t, bid, hist in zip(teams, bids, hists):
        t["stats"] = build_player_stats(t, bid, hist)
        for p, isc in [(x, False) for x in t.get("players") or []] + [(x, True) for x in t.get("coach") or []]:  # тренеры — со страницы тренера HLTV
            try:
                info = hltv_player_info(p.get("nick") or "", coach=isc, who=pimg_key(p.get("nick") or "", p.get("first_name") or p.get("name")))
            except Exception as e:
                warn(f"Игрок HLTV {p.get('nick')}: {e!r}")
                info = None
            if info:
                p.update({k: v for k, v in info.items() if v}, hl=1)  # hl — данные HLTV есть (0 мейджоров — настоящий ноль)
    # подробности по каждой серии из «Формы» и личных встреч — открываются по нажатию
    series = {}
    for x in detail.get("h2h") or []:
        m0 = _h2h_matches.get(x.get("sid") or "")
        if m0 and x["sid"] not in series:
            try:
                sd = series_detail(m0)
            except Exception as e:
                warn(f"Серия {x['sid']}: {e!r}")
                sd = None
            if sd:
                series[x["sid"]] = sd
    for bid, hist in zip(bids, hists):
        for m0 in hist[:10] if bid else []:
            k = str(m0.get("id"))
            if k in series:
                continue
            try:
                sd = series_detail(m0)
            except Exception as e:
                warn(f"Серия {k}: {e!r}")
                sd = None
            if sd:
                series[k] = sd
    # и по матчам из «Последних игр на карте»
    by_id = {str(m0.get("id")): m0 for hist in hists for m0 in hist}
    for name, rows in ((detail.get("maps") or {}).get("recent") or {}).items():
        for i in (0, 1):
            for g in [r for r in rows if r.get("team") == i][:8]:
                k = str(g.get("sid"))
                if k in series or k not in by_id:
                    continue
                try:
                    sd = series_detail(by_id[k])
                except Exception as e:
                    warn(f"Серия {k}: {e!r}")
                    sd = None
                if sd:
                    series[k] = sd
    for sd in series.values():
        try:
            attach_veto(sd)
        except Exception as e:
            warn(f"Вето серии: {e!r}")
    # идущий матч: сыгранные карты со статистикой игроков — открываются из блока «Вето» (владелец 06.11)
    bg0 = parse_iso(detail.get("begin_at") or "")
    if len(bids) == 2 and all(bids) and ((detail.get("status") in ("running", "finished")) or (bg0 is not None and bg0 <= NOW)):
        mc = _bo3_cur.get(tuple(bids))
        if mc and mc.get("status") in ("current", "finished"):
            try:
                sd = series_detail(mc)
                if sd and sd.get("maps"):
                    try:
                        attach_veto(sd)
                    except Exception as e:
                        warn(f"Вето идущей серии: {e!r}")
                    series[str(mc["id"])] = sd
                    detail["cur_sid"] = str(mc["id"])
            except Exception as e:
                warn(f"Идущая серия: {e!r}")
    if "cur_sid" not in detail and prev and prev.get("cur_sid") and (prev.get("series") or {}).get(prev["cur_sid"]):
        detail["cur_sid"] = prev["cur_sid"]
        series.setdefault(prev["cur_sid"], prev["series"][prev["cur_sid"]])
    detail["series"] = series
    # место и очки VRS, оценка при разных исходах, призовые места за 3 месяца
    try:
        table = vrs_table()
    except Exception as e:
        warn(f"VRS: {e!r}")
        table = []
    rows = []
    for t, hist, bid in zip(teams, hists, bids):
        r = vrs_find(t, table) if table else None
        rows.append(r)
        if r:
            t["vrs"] = {"rank": r["rank"], "points": r["points"], "region": r.get("region"), "reg_rank": r.get("reg_rank")}
        try:
            t["prizes"] = prize_places((r or {}).get("hltv") or hltv_team_for(t), hist, bid=bid)
        except Exception as e:
            warn(f"Призовые места {t.get('name')}: {e!r}")
    if len(rows) == 2 and all(rows):
        try:
            try:
                o = vrs_outcomes_live(rows[0], rows[1], table, brief)
            except Exception as e:
                warn(f"VRS полный пересчёт: {e!r}")
                o = None
            detail["vrs_outcomes"] = o or vrs_outcomes_valve(rows[0], rows[1], table, hists=hists, bids=bids,
                                                        prize=(brief.get("serie") or {}).get("prize"), since=(brief.get("serie") or {}).get("begin") or "") or vrs_outcomes(rows[0], rows[1], table)
        except Exception as e:
            warn(f"VRS прогноз: {e!r}")
            detail["vrs_outcomes"] = vrs_outcomes(rows[0], rows[1], table)
        try:
            vrs_log_put(brief, bids, rows, detail.get("vrs_outcomes"))
        except Exception as e:
            warn(f"Журнал VRS: {e!r}")
    begin = parse_iso(brief["begin_at"])
    soon = begin is not None and begin - NOW <= timedelta(hours=DETAIL_HOURS)
    if STATS and prev and prev.get("news"):
        detail["news"] = prev["news"]  # новости обновляет свой быстрый сбор
    elif soon or not (prev and prev.get("news")):
        detail["news"] = build_news(teams)
    else:
        detail["news"] = prev["news"]
    if STATS and prev:
        for k in ("veto",):
            if prev.get(k) is not None:
                detail[k] = prev[k]
    if one:
        return detail
    try:  # факты для эфира — только связи игроков (владелец 11.11: прежние факты из новостей и статистики убраны)
        detail["facts"] = player_links(detail) or None
    except Exception as e:
        warn(f"Связи игроков: {e!r}")
    try:
        bf = player_beef(detail)
        if bf:
            detail["facts"] = bf + (detail.get("facts") or [])
    except Exception as e:
        warn(f"Конфликты игроков: {e!r}")
    return detail


TEAM_GAMES_NEW = [0]
_team_pron_new = [0]  # команд за сбор, для которых просим у нейросети русские имена (лимит ниже — до 100)
_team_lp_new = [0]


def team_by_name(name: str) -> int | None:
    key = "n:" + norm(name)
    if teams_map.get(key):
        return teams_map[key]
    n = norm(name)
    for b0, names in team_aliases.items():  # уже встречали эту команду под другим написанием (BETBOOM → BetBoom Team)
        if n in names or norm(re.sub(r"\s+(team|esports|gaming|clan)$", "", name, flags=re.IGNORECASE)) in names:
            teams_map[key] = b0
            return b0
    bid = None
    for nm in dict.fromkeys([name, name.title(), name + " Team", name.title() + " Team"]):
        bid = bo3_team_id({"id": key, "name": nm})
        if bid:
            break
    if bid:
        teams_map[key] = bid
    return bid


def build_team_page(r: dict) -> dict | None:
    """Страница команды из рейтинга: место, состав, форма, карты, призовые."""
    bid = team_by_name(r["name"])
    lpc = lp_roster({"id": "n:" + norm(r["name"]), "name": r["name"]}) or {}  # состав с Liquipedia — проверить, та ли команда на bo3
    lpp = lpc.get("players") or []
    hist = bo3_history(bid, pages=2) if bid else []
    if not bo3_roster_ok(bid, hist[:10], lpp):
        b2 = bo3_by_roster([r["name"]] + team_name_cands(r["name"], lpp), lpp)
        if b2 and b2 != bid:
            print(f"bo3: {r['name']} — по составу это команда {b2} (было {bid})")
            bid, hist = b2, bo3_history(b2, pages=2)
    if not bid:
        return None
    add_alias(bid, r["name"])
    form = build_form(bid, hist)
    series = {}
    for m0 in hist[:10]:
        try:
            sd = series_detail(m0)
        except Exception as e:
            warn(f"Серия {m0.get('id')}: {e!r}")
            sd = None
        if sd:
            series[str(m0.get("id"))] = sd
    maps = build_maps([bid], [hist], max_matches=30)
    for row in maps.get("table") or []:
        row["teams"] = row["teams"][:1]
    players = list((bo3_team_players(bid, hist) or {}).values())
    roster, coach, moves = [], [], []
    key = "n:" + norm(r["name"])
    # призовые и id игроков с HLTV — раньше состава: по этим id ищутся MVP и мейджоры игроков
    ach = []
    hl = r.get("hltv") if r.get("hltv") and (hltv_cache.get(f"ach:{r['hltv']['id']}") or TEAM_GAMES_NEW[0] < 30) else None
    if hl:
        TEAM_GAMES_NEW[0] += 1
    try:  # места по сеткам bo3 — у всех команд, HLTV — дополнительно, когда отвечает
        ach = prize_places(hl, hist, bid=bid)
    except Exception as e:
        warn(f"Призовые {r['name']}: {e!r}")
    if roster_cache.get(key) or _team_lp_new[0] < 40:
        if not roster_cache.get(key):
            _team_lp_new[0] += 1
        try:
            lpd = lp_roster({"id": key, "name": r["name"]})
            moves = (lpd or {}).get("moves") or []
            roster, coach = merge_roster([], lpd)
            fix_names(roster)
            for p, isc in [(x, False) for x in roster] + [(x, True) for x in coach]:
                info = hltv_player_info(p.get("nick") or "", coach=isc, who=pimg_key(p.get("nick") or "", p.get("first_name") or p.get("name")))
                if info:
                    p.update({k: v for k, v in info.items() if v}, hl=1)  # hl — данные HLTV есть (0 мейджоров — настоящий ноль)
            for p in roster:
                full = " ".join(x for x in (p.get("first_name"), p.get("last_name")) if x)
                pc = pron_cache.get(norm(p.get("nick")) + "|" + norm(full)) or {}
                if pc.get("name_ru") and not p.get("name_ru"):
                    p["name_ru"] = pc["name_ru"]
        except Exception as e:
            warn(f"Состав {r['name']}: {e!r}")
    # имена по-русски для всех, у кого есть настоящее имя (нейросеть один раз на человека, дальше — кэш навсегда)
    if roster and not STATS and _team_pron_new[0] < 100:
        need = [p for p in roster + coach if (p.get("first_name") or p.get("last_name") or p.get("name")) and not p.get("name_ru")]
        if need:
            _team_pron_new[0] += 1
            try:
                add_pronunciation(need)
            except Exception as e:
                warn(f"Имена по-русски {r['name']}: {e!r}")
    roster_src = "lp" if roster else "bo3"
    if not roster and players:  # состава с Liquipedia нет — строим строки из игроков bo3, чтобы было как во вкладке «Игроки»
        # только те, кто играл последний матч команды: запасные и ушедшие (они есть в истории карт) не попадают
        last = []
        for m0 in hist[:3]:
            sd = series.get(str(m0.get("id")))
            if not sd or not sd.get("players"):
                continue
            side = 0 if side_of(m0, bid) == 1 else 1
            last = [r[0] for r in (sd["players"][side] or [])]
            if len(last) >= 5:
                break
        if len(last) >= 5:
            keep = {norm(x) for x in last}
            players = [n for n in players if norm(n if isinstance(n, str) else n.get("nick")) in keep] or last
        roster = [{"nick": n if isinstance(n, str) else (n.get("nick") or "")} for n in players]
        roster = [p for p in roster if p["nick"]]
        for p in roster:
            info = hltv_player_info(p["nick"])
            if info:
                p.update({k: v for k, v in info.items() if v}, hl=1)  # hl — данные HLTV есть (0 мейджоров — настоящий ноль)
            pc = next((v for k, v in pron_cache.items() if k.startswith(norm(p["nick"]) + "|") and v.get("name_ru")), None)
            if pc:
                p["name_ru"] = pc["name_ru"]
    return {"updated": iso(NOW), "name": r["name"], "vrs": {k: r.get(k) for k in ("rank", "points", "region", "reg_rank", "hltv_rank")},
            "players": players or r.get("roster") or [], "roster": roster, "coach": coach, "logo": r.get("logo"), "roster_src": roster_src,
            "moves": moves,
            "stats": build_player_stats({"players": roster, "name": r["name"]}, bid, hist) if roster else [],
            "form": form, "series": series, "upcoming": bo3_upcoming(bid), "bid": bid,
            "maps": {"window_days": maps.get("window_days"), "table": maps.get("table") or [],
                     "recent": {k: v[:8] for k, v in (maps.get("recent") or {}).items()}},  # как в матче: последние игры на карте
            "sides": _team_sides(bid, hist), "prizes": ach}


def _team_sides(bid, hist) -> dict | None:
    """Стороны и пистолетки для страницы команды (одна команда)."""
    try:
        return build_sides([bid], [hist])
    except Exception as e:
        warn(f"Стороны команды {bid}: {e!r}")
        return None


def team_slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", norm(name) or name.lower()).strip("-") or "team"


TEAM_PAGES_TOP = 100  # владелец 18.11: страницы у всей сотни рейтинга; чего нет у PandaScore — добираем с Liquipedia
TEAM_PAGES_REG = 20


def build_ranking() -> dict:
    """Вкладка «Рейтинг»: топ-100 VRS (живой с HLTV, иначе официальный снимок Valve) и рейтинг HLTV."""
    vrs = vrs_table()
    src, date = "HLTV · живой рейтинг Valve", None
    if len(vrs) < 100:
        md = valve_md_table()
        if len(md.get("teams") or []) > len(vrs):
            vrs, src, date = md["teams"], "Valve · официальный рейтинг", md.get("date")
    vrs = vrs[:100]
    hl = []  # рейтинг HLTV не показываем — только VRS
    hm0 = {norm(r["name"]): r["rank"] for r in hl}
    for r in vrs:
        r["hltv_rank"] = hm0.get(norm(r["name"]))
    (OUT / "team").mkdir(parents=True, exist_ok=True)
    keep = set()
    # страницы команд — только топ-50 и те, у кого есть карточка матча (владелец 18.11: хвост рейтинга — тир-2/3 с пустыми данными)
    playing = {norm(t.get("name")) for f in (OUT / "match").glob("*.json") for t in ((load_json(f, {}) or {}).get("teams") or [])}
    # + топ-20 каждого региона: в фильтрах «Америка» и «Азия» открываются все команды из сотни
    vrs_all, vrs = vrs, [r for i, r in enumerate(vrs) if i < TEAM_PAGES_TOP or (r.get("reg_rank") or 99) <= TEAM_PAGES_REG or norm(r["name"]) in playing]
    if not STATS:  # составы команд рейтинга — тоже пачками (новых — не больше 40 за сбор, как в build_team_page)
        cand, new = [], 0
        for r in vrs:
            k = "n:" + norm(r["name"])
            if roster_cache.get(k) or new < 40:
                new += 0 if roster_cache.get(k) else 1
                cand.append({"id": k, "name": r["name"]})
        lp_prefetch(cand)
    for r in vrs:
        r["slug"] = team_slug(r["name"])
        path = OUT / "team" / f"{r['slug']}.json"
        try:
            page = build_team_page(r)
        except Exception as e:
            warn(f"Команда {r['name']}: {e!r}")
            page = None
        if page:
            save_json(path, page)
        if path.exists():
            keep.add(path.name)
            r["page"] = True
    for f in (OUT / "team").glob("*.json"):
        if f.name not in keep:
            f.unlink()
    for r in vrs_all:
        r.setdefault("slug", team_slug(r["name"]))
    return {"updated": iso(NOW), "vrs": {"source": src, "date": date, "teams": vrs_all}}


def finished_tournaments() -> list[dict]:
    """Сыгранные турниры тир-1 этого года — для вкладки «Завершённые»."""
    try:
        res = bo3("/tournaments", {"page[limit]": 30, "sort": "-start_date", "filter[tournaments.tier][in]": ",".join(sorted(TIERS)),
                                   "filter[tournaments.status][in]": "finished"}).get("results") or []
    except Exception as e:
        warn(f"bo3 завершённые турниры: {e!r}")
        return []
    out = []
    for t in res:
        b, e = parse_iso(t.get("start_date")), parse_iso(t.get("end_date"))
        if not b or b.year != NOW.year:
            continue
        if (t.get("tier") or "").lower() != "s":
            rj = load_json(OUT / "results" / f"bo3-{t['id']}.json", {}) or {}
            tms = [x.get("name") for m in rj.get("matches") or [] for x in m.get("teams") or []]
            if not tier2_ok(tms or bo3_tour_teams(t)):
                continue
        out.append({"id": "bo3-" + str(t["id"]), "name": (t.get("name") or "").replace("Intel Extreme Masters", "IEM"),
                    "tier": (t.get("tier") or "").lower(), "begin": iso(b), "end": iso(e) if e else None,
                    "prize": None, "prize_usd": t.get("prize"), "matches": 0, "next": None, "live": 0, "finished": True})
    return out


# ---------------------------------------------------------------- логотипы: цветные с bo3.gg, потом PandaScore, потом HLTV
LOGO_LOOKUPS = int(os.environ.get("LOGO_LOOKUPS", "150"))  # поисков команд на bo3.gg за запуск (bo3 — открытый API)


def logo_key(name: str | None) -> str:
    n = re.sub(r"^(the|team)\s+|\s+(team|esports|gaming)$", "", (name or "").lower())
    return re.sub(r"[^a-z0-9а-я]", "", n)


def logo_rank(url: str, src: str) -> int:
    if src == "bo3":
        return 0
    if src == "panda":
        return 3 if "lightmode" in url else 1  # «lightmode» у PandaScore — тёмный логотип для светлого фона
    return 2


def build_positions() -> None:
    """data/positions.json: позиции игроков по картам с ProRoles (GameSenseLab, по демо турниров).
    Один открытый файл, обновляем не чаще раза в 20 часов: 2 запроса в сутки."""
    path = OUT / "positions.json"
    old = load_json(path, None) or {}
    if old.get("updated") and old["updated"] > iso(NOW - timedelta(hours=20)):
        return
    base = "https://proroles.gamesenselab.pro"
    page = http_get(base + "/", {"User-Agent": "cs-prep/1.0 (+https://github.com/vladrimskij-a11y/cs-prep)"}).decode("utf-8", "replace")
    mv = re.search(r"PP_VER\s*=\s*'(\w+)'", page)
    raw = http_get(base + "/pp/index.json" + (f"?v={mv.group(1)}" if mv else ""), {"User-Agent": "cs-prep/1.0 (+https://github.com/vladrimskij-a11y/cs-prep)", "Accept": "application/json"})
    d = json.loads(raw)

    def top(lst, n):
        if not lst or not n:
            return None
        a, c = lst[0][0], lst[0][-1]
        return [a, round(100 * c / n)]

    teams: dict = {}
    days = []
    for m in d.get("maps") or []:
        mid = str(m.get("id") or "").lower()
        for s0 in m.get("src") or []:
            days.append(s0.get("day") or "")
        for p in m.get("players") or []:
            tn = p.get("team") or ""
            if not tn or tn.lower() in ("other team", "private"):
                continue
            ct, t = p.get("ct") or {}, p.get("t") or {}
            row = {"ct": (p.get("ctRole") or [""])[0], "t": (p.get("tRole") or [""])[0],
                   "cs": top(ct.get("setup"), ct.get("n")), "ts": top(t.get("early"), t.get("n")),
                   "cn": ct.get("n") or 0, "tn": t.get("n") or 0}
            if (p.get("awp") or 0) >= 0.3:
                row["awp"] = round(100 * p["awp"])
            if "Entry" in (p.get("roles") or []):
                row["entry"] = 1
            if p.get("open"):
                row["op"] = [p["open"], p.get("openwin") or 0]
            teams.setdefault(tn, {}).setdefault(mid, {})[p.get("name") or ""] = row
    out = {"updated": iso(NOW), "source": "ProRoles · GameSenseLab", "url": base,
           "maps": [str(m.get("id") or "").lower() for m in d.get("maps") or []], "teams": teams}
    save_json(path, out)
    print(f"Позиции ProRoles: команд {len(teams)}, карт {len(out['maps'])}")



LOGO_HQ_NEW = 40          # новых логотипов в хорошем качестве за полный сбор
LOGO_HQ_W = 360           # ширина картинки (px): в шапке матча логотип ~112 px, на телефоне ×3 — без пикселей


def build_hq_logos() -> None:
    """Логотипы команд в хорошем качестве — с Liquipedia (инфобокс команды: imagedark, иначе image).
    У bo3/PandaScore/HLTV логотипы маленькие (HLTV — 50 px), а в шапке матча они крупные — были «пиксельными» (владелец 25.11).
    SVG берём как есть (вектор), PNG — уменьшенной копией шириной LOGO_HQ_W. Файлы — в ветке data (logos_hq/), список — logos_hq.json.
    Скачанное держим 60 дней; не нашли — пробуем снова через 14 дней."""
    path = OUT / "logos_hq.json"
    H = load_json(path, {}) or {}
    have = H.get("logos") or {}
    miss = H.get("miss") or {}
    names = []
    for t in (((load_json(OUT / "ranking.json", {}) or {}).get("vrs") or {}).get("teams") or []):
        names.append(t.get("name"))
    for m in (load_json(OUT / "matches.json", {}) or {}).get("matches") or []:
        for t in m.get("teams") or []:
            if not t.get("tbd"):
                names.append(t.get("name"))
    todo = []
    for nm in dict.fromkeys(n for n in names if n):
        k = logo_key(nm)
        if not k or k in [logo_key(x[0]) for x in todo]:
            continue
        h = have.get(k)
        if h and (OUT / h["f"]).exists() and (parse_iso(h.get("t")) or NOW) > NOW - timedelta(days=60):
            continue
        if (parse_iso(miss.get(k)) or NOW - timedelta(days=30)) > NOW - timedelta(days=14):
            continue
        real = TEAM_TEMP_NAMES.get(k)  # временное имя на мейджоре → настоящее
        todo.append((nm, real or nm))
        if len(todo) >= LOGO_HQ_NEW:
            break
    if not todo:
        return
    # 1) страницы команд пачками (те же, что для составов) → имя файла логотипа из инфобокса
    cands = {nm: lp_names({"name": real}) for nm, real in todo}
    pages = lp_pages([c for cs in cands.values() for c in cs])
    files = {}
    for nm, _ in todo:
        for c in cands[nm]:
            txt = pages.get(c) or ""
            if "{{Infobox team" not in txt:
                continue
            ib = infobox(txt) or txt
            f = lp_param(ib, "imagedark") or lp_param(ib, "image")
            if f:
                f = f.strip()
                # «… full darkmode.png» — со словом-названием (широкий); рядом обычно лежит знак без надписи — он лучше
                nf = re.sub(r"(?i)[ _]full(?=[ _])", "", f)
                files[nm] = [nf, f] if nf != f else [f]
            break
    # 2) адреса картинок одним запросом на 50 файлов
    info = {}
    fl = sorted(set(x for v in files.values() for x in v))
    for i in range(0, len(fl), 50):
        part = fl[i:i + 50]
        url = LP_API + "?" + urllib.parse.urlencode({"action": "query", "prop": "imageinfo", "iiprop": "url|size|mime",
                                                     "iiurlwidth": LOGO_HQ_W, "titles": "|".join("File:" + x for x in part), "format": "json"})
        wait = 4.0 - (time.time() - _lp_last[0])
        if wait > 0:
            time.sleep(wait)
        _lp_last[0] = time.time()
        stats["liquipedia_requests"] += 1
        try:
            q = json.loads(http_get(url, {"User-Agent": LP_UA, "Accept": "application/json"}, retry429=False)).get("query") or {}
        except Exception as e:
            warn(f"Логотипы Liquipedia: {e!r}")
            break
        norm_ = {r["to"]: r["from"] for r in q.get("normalized") or []}
        for pg in (q.get("pages") or {}).values():
            ii = (pg.get("imageinfo") or [None])[0]
            if ii:
                t = norm_.get(pg["title"], pg["title"])
                info[t.split(":", 1)[1]] = ii
    # 3) скачиваем: не чаще раза в 2 с
    (OUT / "logos_hq").mkdir(exist_ok=True)
    got = 0
    for nm, _ in todo:
        k = logo_key(nm)
        ii = f = None
        for f in files.get(nm) or []:
            ii = info.get(f) or info.get(f.replace("_", " ")) or next((v for kk, v in info.items() if kk.replace("_", " ") == f.replace("_", " ")), None)
            if ii:
                break
        if not ii:
            miss[k] = iso(NOW)
            continue
        svg = "svg" in (ii.get("mime") or "")
        src = ii.get("url") if svg or (ii.get("width") or 0) <= LOGO_HQ_W else (ii.get("thumburl") or ii.get("url"))
        ext = "svg" if svg else ((src or "").rsplit(".", 1)[-1].split("?")[0].lower() or "png")
        if ext not in ("svg", "png", "webp", "jpg", "jpeg"):
            ext = "png"
        wait = 2.0 - (time.time() - _lp_last[0])
        if wait > 0:
            time.sleep(wait)
        _lp_last[0] = time.time()
        try:
            body = http_get(src, {"User-Agent": LP_UA}, retry429=False)
        except Exception as e:
            warn(f"Логотип {nm}: {e!r}")
            miss[k] = iso(NOW)
            continue
        if len(body) < 200 or len(body) > 400_000:
            miss[k] = iso(NOW)
            continue
        fn = f"logos_hq/{k}.{ext}"
        for old in (OUT / "logos_hq").glob(k + ".*"):
            old.unlink()
        (OUT / fn).write_bytes(body)
        have[k] = {"f": fn, "t": iso(NOW), "file": f}
        miss.pop(k, None)
        got += 1
    print(f"Логотипы в хорошем качестве (Liquipedia): новых {got}, всего {len(have)}")
    save_json(path, {"updated": iso(NOW), "logos": have, "miss": miss})


TOUR_HQ_NEW = 10   # новых логотипов турниров за полный сбор



def lp_tour_page(name: str) -> str | None:
    """Страница турнира на Liquipedia: у них адреса вида «PGL/2026/Singapore», «Intel Extreme Masters/2027/Kraków/Stage 1»,
    по полному названию поиск ничего не находит (проверено 25.11). Ищем «Бренд/год» и берём страницу, где есть
    «особые» слова названия (город, сезон), без отборочных."""
    import unicodedata
    def plain(x):
        return "".join(c for c in unicodedata.normalize("NFKD", x.lower()) if not unicodedata.combining(c))
    words = re.findall(r"[A-Za-zÀ-ž0-9]+", name)
    yr = next((w for w in words if re.fullmatch(r"(19|20)\d\d", w)), "")
    if not words or not yr:
        return None
    brand = {"iem": "Intel Extreme Masters", "epl": "ESL Pro League", "cct": "CCT"}.get(words[0].lower(), words[0])
    stop = {"major", "stage", "season", "masters", "series", "championship", "cup", "open", "global", "finals", "final", yr}
    special = [plain(w) for w in words[1:] if len(w) >= 3 and plain(w) not in stop and plain(w) != plain(brand)]
    pref = [f"{brand}/{yr}"] + ([f"{brand}/{words[1]}/{yr}"] if len(words) > 2 else [])
    best = None
    for q in pref:
        for t in lp_opensearch(q):
            pt = plain(t)
            if re.search(r"(?i)qualifier|/open|/closed|/europe|/asia|/americas|/oceania", t) or yr not in t:
                continue
            if special and not all(w in pt for w in special if not w.isdigit()):
                continue
            if not best or len(t) < len(best):
                best = t
        if best:
            break
    return best

PIMG_NEW = 120  # новых фото игроков с Liquipedia за полный сбор
PIMG_D2_NEW = 150  # заглушек dust2 (100×100) за сбор — тот же CDN HLTV, пауза 2.5 с
PIMG_HLTV_NEW = 60  # новых фото с HLTV за полный сбор (по правилу HLTV — не чаще раза в 2.5 с)


def pimg_key(nick: str, name: str | None) -> str:
    """Ключ фото в pimg.json: ник + латинские буквы имени (так же считает сайт в galHtml)."""
    w = re.sub(r"[^a-z]", "", (name or "").lower())[:24]
    return norm(nick) + ("~" + w if w else "")


def lp_photo_fresh(fname: str) -> bool:
    """Фото Liquipedia свежее, если в имени файла год этого или прошлого сезона («Torzsi at IEM Rio 2026.jpg»)."""
    ys = [int(y) for y in re.findall(r"(?<!\d)(20\d\d)(?!\d)", fname or "")]
    return bool(ys) and max(ys) >= NOW.year - 1


def build_player_photos() -> None:
    """Фото игроков для окна «📷» во вкладке «Игроки» (владелец 26.11: знать, как выглядят). Сначала портрет со страницы
    игрока HLTV (`photo` — разбирается вместе с MVP/мейджорами, страницу заново не запрашиваем, качаем только картинку),
    иначе фото из инфобокса Liquipedia (`lp_img`, миниатюра 300 px). Файлы pimg/<ник>.<ext>, список pimg.json
    {ник в нижнем регистре: {f, src}}. Сначала игроки ближайших матчей, потом страниц команд; промах — повтор через 7 дней."""
    path = OUT / "pimg.json"
    H = load_json(path, {}) or {}
    have, miss = H.get("p") or {}, H.get("miss") or {}
    want: dict = {}  # ник → (ник, фото HLTV, файл Liquipedia), по порядку важности

    def add(p):
        if not isinstance(p, dict) or not p.get("nick"):
            return
        k0 = norm(p["nick"])
        hp, lf = p.get("photo"), p.get("lp_img") or p.get("img")
        if not (hp or lf or k0 in d2_photos):
            return
        # один ник — разные люди (Brain в Betclic и тренер Brain в Nemesis, 26.11): ключ фото — ник + имя
        k = pimg_key(p["nick"], p.get("first_name") or p.get("name"))
        o = want.get(k)
        want[k] = (p["nick"], (o and o[1]) or hp, (o and o[2]) or lf) if o else (p["nick"], hp, lf)

    cards = []
    for f in (OUT / "match").glob("*.json"):
        d = load_json(f, {}) or {}
        cards.append((d.get("begin_at") or "9999", d))
    for _, d in sorted(cards, key=lambda x: x[0]):
        for t in d.get("teams") or []:
            for p in (t.get("players") or []) + (t.get("coach") or []):
                add(p)
    for f in sorted((OUT / "team").glob("*.json")):
        d = load_json(f, {}) or {}
        for p in (d.get("roster") or []) + (d.get("players") or []) + (d.get("coach") or []):
            add(p)
    todo_h, todo_l, todo_d = [], [], []
    # 03.12: один портрет HLTV у людей с разными никами — у тренера чужое фото (B1ad3 → Aleksib); такую запись сбрасываем,
    # если сейчас у человека портрет HLTV другой или его нет (остаётся у того, чей он)
    dropped = 0
    by_url: dict = {}
    for k_, h_ in have.items():
        if h_.get("src") in ("hltv", "d2") and h_.get("url"):
            by_url.setdefault(h_["url"].split("?")[0], set()).add(k_.split("~")[0])
    for k, (nick, hp, lf) in want.items():
        h_ = have.get(k) or {}
        if h_.get("src") in ("hltv", "d2") and h_.get("url") and h_["url"] != hp \
                and len(by_url.get(h_["url"].split("?")[0], ())) > 1:
            if h_.get("f") and (OUT / h_["f"]).exists():
                (OUT / h_["f"]).unlink()
            have.pop(k, None)
            dropped += 1
            if have.get(norm(nick), {}).get("url") == h_["url"]:
                have.pop(norm(nick), None)
    for k, (nick, hp, lf) in want.items():
        k0 = norm(nick)
        if k != k0 and k not in have and have.get(k0):
            # старая запись только по нику: переносим под новый ключ, если это фото этого же человека
            o = have[k0]
            if (o.get("src") == "lp" and lf and o.get("file") == lf) or (o.get("src") == "hltv" and hp and o.get("url") == hp) \
                    or (o.get("src") == "d2" and not hp and not lf):
                have[k] = dict(o)
        h = have.get(k) or {}
        ok = h.get("f") and (OUT / h["f"]).exists() and h.get("src") != "d2"  # заглушку dust2 меняем на любое настоящее фото
        m = miss.get(k) or {}
        fresh_miss = lambda key: m.get(key) and (parse_iso(m.get(key)) or NOW - timedelta(days=30)) > NOW - timedelta(days=7)
        lp_new = lf and lp_photo_fresh(lf) and not (m.get("file") == lf and fresh_miss("t"))
        if lp_new and not hp:  # владелец 29.11: сначала портрет HLTV (на сайте крупно — лицо и грудь), свежее Liquipedia — если HLTV нет
            if not (ok and h.get("src") == "lp" and h.get("file") == lf) and len(todo_l) < PIMG_NEW:
                todo_l.append((k, nick, lf))
            continue
        if hp and not (ok and h.get("src") == "hltv" and h.get("url") == hp) and not fresh_miss("th"):
            if len(todo_h) < PIMG_HLTV_NEW:
                todo_h.append((k, nick, hp))
            continue
        if lf and not ok and not (m.get("file") == lf and fresh_miss("t")):
            if len(todo_l) < PIMG_NEW:
                todo_l.append((k, nick, lf))
            continue
        # ни HLTV, ни Liquipedia — маленький портрет из состава на странице матча dust2 (пока не придёт настоящее)
        dp = (d2_photos.get(k0) or {}).get("url")
        if dp and not ok and not (h.get("src") == "d2" and h.get("f") and (OUT / h["f"]).exists()) and not fresh_miss("td") \
                and len(todo_d) < PIMG_D2_NEW:
            todo_d.append((k, nick, dp))
    if not (todo_h or todo_l or todo_d):
        if dropped:
            print(f"Фото игроков: сброшено чужих портретов {dropped}")
            save_json(path, {"updated": iso(NOW), "p": have, "miss": miss})
        return
    (OUT / "pimg").mkdir(exist_ok=True)

    def save(k, body, ext, rec):
        slug = re.sub(r"[^a-z0-9_-]", "_", k) or "p"
        for old in (OUT / "pimg").glob(slug + ".*"):
            old.unlink()
        fn = f"pimg/{slug}.{ext}"
        (OUT / fn).write_bytes(body)
        have[k] = {"f": fn, "t": iso(NOW), **rec}

    got_h = got_l = got_d = 0
    # HLTV (портрет со страницы игрока) и заглушки dust2 (тот же CDN HLTV) — с той же паузой, что и страницы HLTV
    for k, nick, url, kind in [x + ("hltv",) for x in todo_h] + [x + ("d2",) for x in todo_d]:
        if _hltv_blocked[0]:
            break
        wait = 2.5 - (time.time() - _hltv_last[0])
        if wait > 0:
            time.sleep(wait)
        _hltv_last[0] = time.time()
        stats["hltv_requests"] = stats.get("hltv_requests", 0) + 1
        mk = "th" if kind == "hltv" else "td"
        try:
            body = http_get(url, {"User-Agent": HLTV_UA, "Accept": "image/avif,image/webp,image/*,*/*;q=0.8",
                                  "Referer": (HLTV if kind == "hltv" else D2) + "/"}, retry429=False)
        except Exception as e:
            warn(f"Фото {'HLTV' if kind == 'hltv' else 'dust2'} {nick}: {e!r}")
            miss.setdefault(k, {})[mk] = iso(NOW)
            if re.search(r"\b(403|429|503)\b", str(e)):
                break  # отказ — до следующего сбора картинки HLTV не трогаем
            continue
        if len(body) < 500 or len(body) > 1_500_000:
            miss.setdefault(k, {})[mk] = iso(NOW)
            continue
        ext = "png" if body[:4] == b"\x89PNG" else "webp" if body[8:12] == b"WEBP" else "jpg"
        save(k, body, ext, {"src": kind, "url": url})
        if kind == "hltv":
            got_h += 1
        else:
            got_d += 1
    for i in range(0, len(todo_l), 50):
        part = [x for x in todo_l[i:i + 50] if not (have.get(x[0]) or {}).get("src") == "hltv"]
        if not part:
            continue
        fl = sorted({x[2] for x in part})
        url = LP_API + "?" + urllib.parse.urlencode({"action": "query", "prop": "imageinfo", "iiprop": "url|mime", "iiurlwidth": 400,
                                                     "titles": "|".join("File:" + x for x in fl), "format": "json"})
        wait = 4.0 - (time.time() - _lp_last[0])
        if wait > 0:
            time.sleep(wait)
        _lp_last[0] = time.time()
        stats["liquipedia_requests"] += 1
        try:
            q = json.loads(http_get(url, {"User-Agent": LP_UA, "Accept": "application/json"}, retry429=False)).get("query") or {}
        except Exception as e:
            warn(f"Фото игроков (Liquipedia): {e!r}")
            break
        nm_ = {r["to"]: r["from"] for r in q.get("normalized") or []}
        info = {}
        for pg in (q.get("pages") or {}).values():
            ii = (pg.get("imageinfo") or [None])[0]
            if ii:
                info[nm_.get(pg["title"], pg["title"]).split(":", 1)[1].replace("_", " ")] = ii
        for k, nick, fimg in part:
            ii = info.get(fimg.replace("_", " "))
            src = ii and (ii.get("thumburl") or ii.get("url"))
            if not src or "svg" in (ii.get("mime") or ""):
                miss.setdefault(k, {}).update(file=fimg, t=iso(NOW))
                continue
            ext = src.rsplit(".", 1)[-1].split("?")[0].lower()
            ext = ext if ext in ("png", "webp", "jpg", "jpeg") else "jpg"
            wait = 1.0 - (time.time() - _lp_last[0])
            if wait > 0:
                time.sleep(wait)
            _lp_last[0] = time.time()
            try:
                body = http_get(src, {"User-Agent": LP_UA}, retry429=False)
            except Exception as e:
                warn(f"Фото {nick}: {e!r}")
                miss.setdefault(k, {}).update(file=fimg, t=iso(NOW))
                if "429" in str(e):
                    break
                continue
            if len(body) < 500 or len(body) > 600_000:
                miss.setdefault(k, {}).update(file=fimg, t=iso(NOW))
                continue
            save(k, body, ext, {"src": "lp", "file": fimg})
            got_l += 1
    print(f"Фото игроков: новых с HLTV {got_h}, с Liquipedia {got_l}, заглушек dust2 {got_d}, всего {len(have)} "
          f"(HLTV {sum(1 for v in have.values() if v.get('src') == 'hltv')}, dust2 {sum(1 for v in have.values() if v.get('src') == 'd2')})")
    save_json(path, {"updated": iso(NOW), "p": have, "miss": miss})


def build_tour_hq() -> None:
    """Логотип турнира в хорошем качестве для шапки турнира (владелец 25.11: баннер bo3 маленький, при растяжении мылится).
    Страница турнира на Liquipedia — та же, что для призовых (`lp_prize_slots` → `lp_prize_cache[...]["title"]`),
    инфобокс `imagedark`/`image`, imageinfo шириной 1000 px (SVG — как есть). Файлы — tour_hq/<id>.<ext>, список — tour_hq.json.
    Берём идущие и ближайшие (3 мес.) тир-1 турниры; найденное держим, пока турнир в списке; промах — повтор через 3 дня."""
    path = OUT / "tour_hq.json"
    H = load_json(path, {}) or {}
    have, miss = H.get("tours") or {}, H.get("miss2") or {}  # miss2: 25.11 поиск страниц переделан — старые промахи не в счёт
    lst = load_json(OUT / "matches.json", {}) or {}
    todo = []
    for t in lst.get("tournaments") or []:
        tid, nm = str(t.get("id") or ""), t.get("name") or ""
        if not tid or not nm or t.get("finished") or t.get("tier") != "s":
            continue
        b = parse_iso(t.get("begin") or t.get("next"))
        if b and b > NOW + timedelta(days=92):
            continue
        h = have.get(tid)
        if h and (OUT / h["f"]).exists():
            continue
        if (parse_iso(miss.get(tid)) or NOW - timedelta(days=30)) > NOW - timedelta(days=3):
            continue
        todo.append((tid, withyear_name(nm, t)))
        if len(todo) >= TOUR_HQ_NEW:
            break
    if not todo:
        return
    files = {}
    for tid, nm in todo:
        title = lp_tour_page(nm)
        txt = lp_pages([title]).get(title, "") if title else ""
        ib = infobox(txt) or txt
        f = lp_param(ib, "imagedark") or lp_param(ib, "image")
        if f:
            files[tid] = f.strip()
        else:
            miss[tid] = iso(NOW)
    info = {}
    fl = sorted(set(files.values()))
    if fl:
        url = LP_API + "?" + urllib.parse.urlencode({"action": "query", "prop": "imageinfo", "iiprop": "url|size|mime", "iiurlwidth": 1000,
                                                     "titles": "|".join("File:" + x for x in fl), "format": "json"})
        wait = 4.0 - (time.time() - _lp_last[0])
        if wait > 0:
            time.sleep(wait)
        _lp_last[0] = time.time()
        stats["liquipedia_requests"] += 1
        q = json.loads(http_get(url, {"User-Agent": LP_UA, "Accept": "application/json"}, retry429=False)).get("query") or {}
        nm_ = {r["to"]: r["from"] for r in q.get("normalized") or []}
        for pg in (q.get("pages") or {}).values():
            ii = (pg.get("imageinfo") or [None])[0]
            if ii:
                info[nm_.get(pg["title"], pg["title"]).split(":", 1)[1].replace("_", " ")] = ii
    (OUT / "tour_hq").mkdir(exist_ok=True)
    got = 0
    for tid, f in files.items():
        ii = info.get(f.replace("_", " "))
        if not ii:
            miss[tid] = iso(NOW)
            continue
        svg = "svg" in (ii.get("mime") or "")
        src = ii.get("url") if svg or (ii.get("width") or 0) <= 1000 else (ii.get("thumburl") or ii.get("url"))
        ext = "svg" if svg else ((src or "").rsplit(".", 1)[-1].split("?")[0].lower() or "png")
        if ext not in ("svg", "png", "webp", "jpg", "jpeg"):
            ext = "png"
        wait = 2.0 - (time.time() - _lp_last[0])
        if wait > 0:
            time.sleep(wait)
        _lp_last[0] = time.time()
        try:
            body = http_get(src, {"User-Agent": LP_UA}, retry429=False)
        except Exception as e:
            warn(f"Логотип турнира {tid}: {e!r}")
            miss[tid] = iso(NOW)
            continue
        if len(body) < 200 or len(body) > 1_500_000:
            miss[tid] = iso(NOW)
            continue
        fn = f"tour_hq/{tid}.{ext}"
        for old in (OUT / "tour_hq").glob(tid + ".*"):
            old.unlink()
        (OUT / fn).write_bytes(body)
        have[tid] = {"f": fn, "t": iso(NOW), "file": f, "w": ii.get("thumbwidth") or ii.get("width"), "h": ii.get("thumbheight") or ii.get("height")}
        miss.pop(tid, None)
        got += 1
    print(f"Логотипы турниров (Liquipedia): новых {got}, всего {len(have)}")
    save_json(path, {"updated": iso(NOW), "tours": have, "miss2": miss})


def withyear_name(nm: str, t: dict) -> str:
    """Название с годом для поиска на Liquipedia (у PandaScore бывает без года)."""
    if re.search(r"\b(19|20)\d\d\b", nm):
        return nm
    b = parse_iso(t.get("begin") or t.get("next"))
    return f"{nm} {b.year}" if b else nm

def build_logos() -> None:
    """data/logos.json: название команды → лучший (цветной) логотип. Недостающие ищем на bo3.gg."""
    path = OUT / "logos.json"
    L = load_json(path, {}) or {}
    logos, srcs, tried = L.get("logos") or {}, L.get("src") or {}, L.get("tried") or {}

    def put(name, url, src):
        k = logo_key(name)
        if not k or not url:
            return
        if k not in logos or logo_rank(url, src) < logo_rank(logos[k], srcs.get(k, "")) or (src == srcs.get(k) and url != logos[k]):
            logos[k], srcs[k] = url, src

    names = set()
    for f in (OUT / "results").glob("*.json"):
        for m in (load_json(f, {}) or {}).get("matches") or []:
            for t in m.get("teams") or []:
                put(t.get("name"), t.get("logo"), "bo3"); names.add(t.get("name"))
    lst = load_json(OUT / "matches.json", {}) or {}
    for m in lst.get("matches") or []:
        for t in m.get("teams") or []:
            put(t.get("name"), t.get("image"), "panda"); names.add(t.get("name"))
    for t in (((load_json(OUT / "ranking.json", {}) or {}).get("vrs") or {}).get("teams") or []):
        put(t.get("name"), t.get("logo"), "hltv"); names.add(t.get("name"))
    # временные названия на мейджоре (THE ONE = 1win, GOSH = BC.Game…): логотип основной команды — у PandaScore
    # «THE ONE» чёрный (lightmode) и сливается с тёмным фоном (владелец 27.11)
    for nm in list(names):
        real = TEAM_TEMP_NAMES.get(norm(nm or ""))
        rk, k = logo_key(real or ""), logo_key(nm or "")
        if real and k and logos.get(rk) and "lightmode" in (logos.get(k) or "lightmode"):  # свои цветные (GOSH) не трогаем
            logos[k], srcs[k] = logos[rk], srcs.get(rk, "")
    # у кого нет логотипа с bo3 — ищем там по названию (неудачи повторяем раз в неделю)
    left = LOGO_LOOKUPS
    for nm in sorted(n for n in names if n):
        k = logo_key(nm)
        if srcs.get(k) == "bo3" or left <= 0:
            continue
        if (parse_iso(tried.get(k)) or NOW - timedelta(days=30)) > NOW - timedelta(days=7):
            continue
        tried[k] = iso(NOW)
        for params in ({"filter[teams.name][eq]": nm}, {"filter[teams.slug][eq]": re.sub(r"[^a-z0-9]+", "-", nm.lower()).strip("-")}):
            left -= 1
            try:
                res = bo3("/teams", params).get("results") or []
            except Exception as e:
                warn(f"bo3 логотип {nm}: {e}")
                break
            res = [r for r in res if r.get("image_url")]
            if len(res) == 1 or (res and logo_key(res[0].get("name")) == k):
                put(nm, res[0]["image_url"], "bo3")
                break
    save_json(path, {"updated": iso(NOW), "logos": logos, "src": srcs, "tried": tried})
    print(f"Логотипов: {len(logos)}, с bo3: {sum(1 for v in srcs.values() if v == 'bo3')}")


def prune_caches() -> None:
    cutoff = iso(NOW - timedelta(days=NEWS_DAYS + 7))
    for k in [k for k, v in tr_cache.items() if (v.get("t") or "") < cutoff]:
        del tr_cache[k]
    if len(games_cache) > 6000:
        for k in sorted(games_cache, key=int)[:-5000]:
            del games_cache[k]


def main() -> int:
    if not TOKEN:
        print("Нет PANDASCORE_TOKEN. Добавь его в Settings → Secrets → Actions.", file=sys.stderr)
        return 1
    if STATS:  # быстрый сбор: только то, что бесплатно и не блокируют
        _hltv_blocked[0] = _lp_blocked[0] = True  # dust2 не блокирует — вето ищем и в быстром сборе
        _giga["off"] = _gem["off"] = True
    if not STATS and not FAST:  # проверка имён — первой, пока дневной лимит Gemini не потрачен на новости (26.11: 429)
        try:
            pron_recheck()
        except Exception as e:
            warn(f"Проверка имён: {e!r}")
    matches = fetch_upcoming()
    # тир-2: оставляем только турниры, где половина участников — уровня тир-1
    ps_teams = {str(x["id"]): x.get("teams") or [] for x in fetch_future_tournaments()}
    for m in matches:
        sid = str((m.get("serie") or {}).get("id") or "")
        if sid and not ps_teams.get(sid):
            ps_teams.setdefault(sid, [])
            for o in m.get("opponents") or []:
                nm = (o.get("opponent") or {}).get("name")
                if nm and nm not in ps_teams[sid]:
                    ps_teams[sid].append(nm)
    t2_ok = {sid: tier2_ok(v) for sid, v in ps_teams.items()}
    n0 = len(matches)
    matches = [m for m in matches if ((m.get("tournament") or {}).get("tier") or "").lower() == "s"
               or t2_ok.get(str((m.get("serie") or {}).get("id") or ""), False)]
    if n0 != len(matches):
        print(f"Тир-2 без команд уровня тир-1 — скрыто матчей: {n0 - len(matches)}")
    CURRENT_TOURS[:] = list(dict.fromkeys(tournament_label(m) for m in matches))
    try:  # статистика игроков HLTV (Rating 3.0) с dust2 — до карточек: по ней серии и игроки за период
        d2_stats_sync()
    except Exception as e:
        warn(f"dust2 статистика: {e!r}")
    # id игроков HLTV из составов на страницах ближайших турниров (нужны для Rating 3.0)
    hltv_ids_from_cache()
    seen_tours = set()
    for m in matches:
        tname = tournament_label(m)
        if tname in seen_tours or ((m.get("tournament") or {}).get("tier") or "").lower() != "s":
            continue
        seen_tours.add(tname)
        # у мейджора на основной странице HLTV — составы только приглашённых в Stage 3; команды Stage 1/2 — на страницах
        # стадий («… Stage 1»): без них игроки Stage 1 не попадали в очередь MVP/мажоров (06.11: NIP, M80, Lynn Vision…)
        names = [tname] + ([f"{tname} Stage 1", f"{tname} Stage 2"] if "major" in tname.lower() else [])
        for nm in names:
            ex = tournament_extras(nm) or {}
            for lineup in (ex.get("lineups") or {}).values():
                for p in lineup:
                    hltv_player_ids[norm(p["nick"])] = {"id": p["id"], "slug": p["slug"]}
            cpl = (hltv_cache.get("cpl") or {}).get("data") or {}
            for c in ex.get("coach_ids") or []:
                for k in {norm(c["nick"]), norm(c["slug"])} - {""}:
                    hltv_coach_ids[k] = cpl[k] = {"id": c["id"], "slug": c["slug"]}
            if cpl:
                hltv_cache["cpl"] = {"t": iso(NOW), "data": cpl}
            for tn, ti in (ex.get("team_ids") or {}).items():
                hltv_team_ids[norm(tn)] = {**ti, "name": tn}
    if not STATS:  # команды из рейтинга Valve (заодно id игроков составов) — до очереди игроков
        try:
            for r in vrs_table():
                if r.get("hltv") and r.get("name"):
                    hltv_team_ids.setdefault(norm(r["name"]), {**r["hltv"], "name": r["name"]})
        except Exception as e:
            warn(f"VRS для вето: {e!r}")
    if not STATS:  # очередь игроков HLTV — до сборки карточек, чтобы они сразу взяли свежие MVP и мажоры
        try:
            hltv_players_warm()
        except Exception as e:
            warn(f"Очередь HLTV: {e!r}")
    listing = []
    keep_ids = set()
    if not STATS:  # составы всех команд недели с Liquipedia — пачками, а не по два запроса на команду
        lp_prefetch([t for m in matches for t in match_brief(m)["teams"]])
    for m in matches:
        b = match_brief(m)
        begin = parse_iso(b["begin_at"])
        # карточка — для каждого матча недели, где известны обе команды. Дальше 3 дней она «лёгкая»
        # (без фактов от нейросети, новости один раз), за 3 дня до матча — полная (см. soon в build_detail)
        detailed = len(b["teams"]) >= 1 and begin is not None  # с одной командой — тоже: соперник «победитель X/Y», статистика потом
        if detailed:
            path = OUT / "match" / f"{m['id']}.json"
            prev = load_json(path, None)
            try:
                print(f"→ {b['name']} ({b['begin_at']})")
                save_json(path, build_detail(m, prev))
                keep_ids.add(m["id"])
            except Exception as e:
                warn(f"Матч {m['id']}: {e!r}")
                detailed = path.exists()
                if detailed:
                    keep_ids.add(m["id"])
        b["has_detail"] = detailed
        if len(b["teams"]) == 1:
            nm0 = re.sub(r"^[^:]*:\s*", "", b.get("name") or "")
            b["tbd"], b["tbd_side"] = True, 0 if re.match(r"(?i)^tbd\s+vs\b", nm0) else 1
            c0 = load_json(OUT / "match" / f"{m['id']}.json", {}) or {}
            if c0.get("opp"):
                b["opp"] = c0["opp"]
        listing.append(b)

    for f in (OUT / "match").glob("*.json"):
        if int(f.stem) not in keep_ids:
            f.unlink()

    if not STATS:
        try:
            save_json(OUT / "feed.json", build_feed())
        except Exception as e:
            warn(f"Лента: {e!r}")
    tours: dict = {}
    for b in listing:
        sid = str((b.get("serie") or {}).get("id") or re.sub(r"\W+", "-", b["tournament"]).strip("-").lower())
        tr = tours.setdefault(sid, {"id": sid, "name": b["tournament"], "tier": b["tier"], "image": b["serie"].get("image"),
                                    "begin": b["serie"].get("begin"), "end": b["serie"].get("end"),
                                    "prize": b["serie"].get("prize"), "matches": 0, "next": None, "live": 0})
        tr["matches"] += 1
        if b.get("status") == "running":
            tr["live"] += 1
        if b.get("tier") == "s":
            tr["tier"] = "s"
        if not tr["prize"] and b["serie"].get("prize"):
            tr["prize"] = b["serie"]["prize"]
        if b.get("status") != "running" and (tr["next"] is None or (b["begin_at"] or "") < tr["next"]):
            tr["next"] = b["begin_at"]
    # турниры без матчей в ближайшую неделю — по расписанию турниров PandaScore и bo3.gg на 3 месяца вперёд
    future = [t for t in fetch_future_tournaments() if t.get("tier") == "s" or tier2_ok(t.get("teams"))]
    for t in future:
        t.pop("teams", None)
    have = {tour_norm(t["name"]) for t in list(tours.values()) + future}
    for tr in fetch_bo3_tournaments():
        if not any(tour_same(tr["name"], h) for h in have):
            future.append(tr)
            have.add(tour_norm(tr["name"]))
    for tr in hltv_future_tournaments():  # чего нет ни у PandaScore, ни у bo3.gg (BLAST Bounty 2027 Season 1)
        twin = hltv_twin(tr, future)
        if twin is not None:
            # тот же турнир под другим названием («BLAST Bounty Winter 2027» у bo3 = «BLAST Bounty 2027 Season 1» у HLTV):
            # одна карточка, даты — с HLTV (26.11 bo3 дал 14–24 дек. вместо 14–25 янв.)
            if (twin.get("begin"), twin.get("end")) != (tr["begin"], tr["end"]) and not ((parse_iso(twin.get("begin")) or NOW) <= NOW):
                print(f"Турнир {twin['name']}: даты {str(twin.get('begin'))[:10]}–{str(twin.get('end'))[:10]} → по HLTV "
                      f"{tr['begin'][:10]}–{tr['end'][:10]}")
            tb = parse_iso(twin.get("begin"))
            if tb and tb <= NOW:
                # турнир уже идёт: начало оставляем своё (у HLTV в списке будущих — только последняя стадия:
                # 26.11 Сингапур «начался» бы 28.11), конец — позднейший
                twin["end"] = max(x for x in (twin.get("end"), tr["end"]) if x)
            else:
                twin["begin"], twin["end"] = tr["begin"], tr["end"]
            twin["prize_usd"] = twin.get("prize_usd") or tr.get("prize_usd")
            twin["hltv_name"] = tr["name"]
            continue
        if not any(tour_same(tr["name"], h) or tour_same(h, tour_norm(tr["name"])) for h in have):
            future.append(tr)
            have.add(tour_norm(tr["name"]))
    for tr in future:
        cur = tours.get(tr["id"])
        if cur:
            cur["begin"] = min(x for x in (cur.get("begin"), tr["begin"]) if x) if (cur.get("begin") or tr["begin"]) else None
            cur["end"] = max(x for x in (cur.get("end"), tr["end"]) if x) if (cur.get("end") or tr["end"]) else None
            cur["prize"] = cur.get("prize") or tr.get("prize")
        else:
            tours[tr["id"]] = tr
    tour_list = [t for t in tours.values() if not t.get("end") or (parse_iso(t["end"]) or NOW) >= NOW - timedelta(hours=12)]
    for tr in finished_tournaments():
        if not any(tour_same(tr["name"], tour_norm(t["name"])) for t in tour_list):
            tour_list.append(tr)
    tour_list.sort(key=lambda x: (x.get("begin") or x.get("next") or "9999"))
    for tr in tour_list:
        try:
            tr["bg"] = tr.get("bg") or bo3_tour_bg(tr["name"])
        except Exception as e:
            warn(f"Фон турнира {tr.get('name')}: {e!r}")
    new_ev = 0
    for tr in tour_list:
        b = parse_iso(tr.get("begin"))
        if b and b - NOW > timedelta(days=60):
            continue  # призовые и участники с HLTV — для идущих, ближайших (2 мес.) и сыгранных
        fin = bool(tr.get("finished"))
        if fin and not hltv_cache.get("event3:" + tr["name"]):
            continue  # сыгранные турниры не дособираем (решение владельца) — их обзор берётся из того, что собрали, пока они шли
        if not hltv_cache.get("event3:" + tr["name"]):
            if new_ev >= 8:
                continue  # новых страниц событий — не больше 8 за сбор, остальные в следующий раз
            new_ev += 1
        ex = tournament_extras(tr["name"], final=fin)
        print(f"Призовые/участники {tr['name']}: " + (f"мест {len((ex or {}).get('places') or [])}, команд {len((ex or {}).get('teams') or [])}" if ex else "нет (событие на HLTV не найдено или страница недоступна)"))
        if ex:
            if ex.get("places"):  # места 1–4 без команд (HLTV запомнили до финала) — по нашей сетке
                ex = {**ex, "places": _fill_top_places(ex["places"], tr["name"])}
            if "major" in tr["name"].lower():
                ex = _major_stage_prizes(ex, tr["name"])
            tr["hltv"] = ex
            if ex.get("prize"):
                tr["prize_usd"] = ex["prize"]
    # сыгранные матчи идущих (и только что закончившихся) турниров — вкладка «Завершённые»
    (OUT / "results").mkdir(parents=True, exist_ok=True)
    keep_res = set()
    for tr in tour_list:
        b, e = parse_iso(tr.get("begin")), parse_iso(tr.get("end"))
        if not b or b > NOW + timedelta(days=30):
            continue
        fid = re.sub(r"[^\w-]", "-", str(tr["id"]))
        path = OUT / "results" / f"{fid}.json"
        if e and e < NOW - timedelta(days=2) and path.exists():
            keep_res.add(path.name)  # итоги давно закончившегося турнира уже не меняются, кроме недостающего вето
            rj = load_json(path, {}) or {}
            sides_added = 0
            for sd in rj.get("matches") or []:  # раунды по сторонам — из кэша карт, без новых запросов
                gs = games_cache.get(str(sd.get("id"))) or []
                for i, mp in enumerate(sd.get("maps") or []):
                    if mp.get("sides") is None and i < len(gs):
                        sdv = map_sides(details_cache.get(str(gs[i].get("id"))), mp.get("winner"))
                        if sdv:
                            mp["sides"] = sdv
                            sides_added += 1
                    if i < len(gs) and (mp.get("rounds") is None or any(x.endswith("?") for x in mp.get("rounds") or [])):
                        rdv = map_rounds(details_cache.get(str(gs[i].get("id"))), mp.get("winner"))  # история раундов (25.11)
                        if rdv and rdv != mp.get("rounds"):
                            mp["rounds"] = rdv
                            sides_added += 1
            if sides_added:
                save_json(path, rj)
            if not STATS:
                added = 0
                for sd in rj.get("matches") or []:
                    if not sd.get("veto"):
                        sd.pop("veto", None)
                        try:
                            attach_veto(sd)
                        except Exception as ex:
                            warn(f"Вето итога: {ex!r}")
                        added += bool(sd.get("veto"))
                if added:
                    save_json(path, rj)
                if not rj.get("stages"):  # итоги собраны до появления сетки — достраиваем сетку один раз (bo3 не блокирует)
                    try:
                        res = build_results(tr)
                        if res and res.get("stages"):
                            rj["stages"] = res["stages"]
                            save_json(path, rj)
                    except Exception as ex:
                        warn(f"Сетка {tr['name']}: {ex!r}")
            n_d2 = 0
            for sd in rj.get("matches") or []:  # статистика игроков — HLTV Rating 3.0 из архива dust2, без запросов
                if sd.get("src") != "dust2":
                    before = json.dumps(sd.get("maps"), sort_keys=True)
                    try:
                        d2_enrich(sd)
                    except Exception as ex:
                        warn(f"dust2 в итогах: {ex!r}")
                    n_d2 += json.dumps(sd.get("maps"), sort_keys=True) != before
            if n_d2:
                save_json(path, rj)
            # матчи без счёта/статистики карт (итоги собрали раньше, чем bo3 выложил карты) — дособираем:
            # до 3 турниров за сбор, у каждого не больше 6 попыток (06.11: 114 из 398 матчей были пустыми, весь Cologne Major)
            holes = [x for x in rj.get("matches") or [] if not x.get("maps") or any(g.get("score") is None or not g.get("players") for g in x["maps"])]
            if holes and _refill_n[0] < 3 and (rj.get("refill") or 0) < 6:
                _refill_n[0] += 1
                try:
                    res = build_results(tr)
                except Exception as ex:
                    warn(f"Дозаполнение итогов {tr['name']}: {ex!r}")
                    res = None
                if res and res.get("matches"):
                    fresh = {str(x.get("id")): x for x in res["matches"]}
                    fixed = 0
                    for i, x in enumerate(rj.get("matches") or []):
                        y = fresh.get(str(x.get("id")))
                        if x in holes and y and sum(bool(g.get("players")) for g in y.get("maps") or []) > sum(bool(g.get("players")) for g in x.get("maps") or []):
                            if x.get("veto") and not y.get("veto"):
                                y["veto"] = x["veto"]
                            rj["matches"][i] = y
                            fixed += 1
                    known = {str(x.get("id")) for x in rj.get("matches") or []}
                    rj["matches"] += [y for k, y in fresh.items() if k not in known]  # матчи, которых раньше не было
                    rj["refill"] = (rj.get("refill") or 0) + 1
                    save_json(path, rj)
                    print(f"Итоги {tr['name']}: дособрано карт в {fixed} из {len(holes)} матчей")
            tr["results"] = len(rj.get("matches") or [])
            tr["bracket"] = bool(rj.get("stages"))  # вкладка «Обзор» у сыгранного турнира: сетка, призовые, участники
            continue
        try:
            res = build_results(tr)
        except Exception as ex:
            warn(f"Итоги {tr['name']}: {ex!r}")
            res = None
        if res and (res["matches"] or res.get("stages")):
            save_json(path, res)
        if path.exists():
            keep_res.add(path.name)
            rj = load_json(path, {}) or {}
            tr["results"] = len(rj.get("matches") or [])
            tr["bracket"] = bool(rj.get("stages"))
    for f in (OUT / "results").glob("*.json"):
        if f.name not in keep_res:
            f.unlink()
    rosters = {}
    for f in (OUT / "match").glob("*.json"):
        for t in (load_json(f, {}) or {}).get("teams") or []:
            if t.get("players"):
                rosters[norm(t["name"])] = [p["nick"] for p in t["players"]]
                if t.get("acronym"):
                    rosters[norm(t["acronym"])] = rosters[norm(t["name"])]
    try:
        attach_major(tour_list, rosters)
    except Exception as e:
        warn(f"Мейджор: {e!r}")
    major_next = None
    if not any(t.get("major", {}).get("final") and (parse_iso(t.get("end")) or NOW) >= NOW for t in tour_list if re.search(r"major", t.get("name") or "", re.I)):
        try:
            major_next = major_view(build_major(rosters))  # инвайты на следующий мейджор ещё не разосланы — прогноз по VRS
        except Exception as e:
            warn(f"Прогноз мейджора: {e!r}")
    try:
        rk = load_json(OUT / "ranking.json", None)
        active = any((x.get("tier") == "s") and x.get("has_detail") for x in listing)
        stale = not rk or (parse_iso(rk.get("updated")) or NOW) < NOW - timedelta(hours=3 if active else 12)
        if not STATS and stale:  # без турниров рейтинг и страницы команд — раз в 12 часов
            save_json(OUT / "ranking.json", build_ranking())
    except Exception as e:
        warn(f"Рейтинг: {e!r}")
    try:  # тиммейты в истории команд игроков — по готовым карточкам и страницам команд
        squads_enrich(sorted((OUT / "match").glob("*.json")) + sorted((OUT / "team").glob("*.json")))
    except Exception as e:
        warn(f"Тиммейты: {e!r}")
    save_json(SQUAD_F, squad_cache)
    try:
        moves_now(sorted((OUT / "team").glob("*.json")))
    except Exception as e:
        warn(f"Где игроки сейчас: {e!r}")
    for k in [k for k, v in tg_cache.items() if (v.get("t") or "") < iso(NOW - timedelta(days=NEWS_DAYS + 3))]:
        del tg_cache[k]
    save_json(TG_CACHE_F, tg_cache)
    save_json(PRON_CACHE_F, pron_cache)
    save_json(FACTS_CACHE_F, facts_cache)
    save_json(HLTV_CACHE_F, hltv_cache)
    save_json(VETO_CACHE_F, veto_cache)
    save_json(D2_STATS_F, d2_stats)
    save_json(D2_PHOTOS_F, d2_photos)
    for k in [k for k in giga_usage if not k.startswith("_") and k.split(":")[-1] < (NOW - timedelta(days=40)).strftime("%Y-%m-%d")]:
        del giga_usage[k]
    save_json(GIGA_USAGE_F, giga_usage)
    save_json(HLTV_STATS_CACHE_F, hltv_stats_cache)
    try:
        odds_log_resolve()
    except Exception as e:
        warn(f"Журнал прогнозов: {e!r}")
    try:
        if pick_log or PICK_LOG_F.exists():
            pick_log_resolve()
    except Exception as e:
        warn(f"Журнал пика: {e!r}")
    try:
        if vrs_log or VRS_LOG_F.exists():
            vrs_log_resolve(vrs_table_raw())  # только настоящие очки HLTV (без сдвига по модели) — иначе поправка учится сама на себе
    except Exception as e:
        warn(f"Журнал прогнозов: {e!r}")
    prune_caches()
    save_json(GAMES_CACHE_F, games_cache)
    save_json(DETAILS_CACHE_F, details_cache)
    save_json(BO3_PLAYERS_F, bo3_players)
    save_json(BO3_PLACES_F, bo3_places_cache)
    for k in [k for k, v in op_cache.items() if (k.startswith("od:") or k.startswith("m:")) and (v.get("t") or "") < iso(NOW - timedelta(days=3))]:
        del op_cache[k]
    if op_cache:
        save_json(OP_CACHE_F, op_cache)
    save_json(TEAMS_CACHE_F, teams_map)
    save_json(TR_CACHE_F, tr_cache)
    save_json(ROSTER_CACHE_F, roster_cache)
    save_json(PHIST_F, phist_cache)
    save_json(BEEF_F, beef_cache)
    save_json(LP_PRIZE_F, lp_prize_cache)
    for k in [k for k, v in art_cache.items() if (v.get("t") or "") < iso(NOW - timedelta(days=NEWS_DAYS + 7))]:
        del art_cache[k]
    save_json(ART_CACHE_F, art_cache)
    for k in [k for k, v in dedup_cache.items() if (v.get("t") or "") < iso(NOW - timedelta(days=2))]:
        del dedup_cache[k]
    save_json(DEDUP_CACHE_F, dedup_cache)
    try:
        d2_sync(listing)
    except Exception as e:
        warn(f"dust2 матчи: {e!r}")
    try:
        op_veto_sync()
    except Exception as e:
        warn(f"OddsPapi после вето: {e!r}")
    try:
        live_series_sync()
    except Exception as e:
        warn(f"Идущие матчи: {e!r}")
    save_json(OUT / "matches.json", {
        "updated": iso(NOW),
        "tiers": sorted(TIERS),
        "tournaments": tour_list,
        "matches": listing,
        "major_next": major_next,
        "meta": stats,
    }, pretty=True)
    try:
        build_logos()
    except Exception as e:
        warn(f"Логотипы: {e!r}")
    if not STATS:
        try:
            build_tour_hq()
        except Exception as e:
            warn(f"Логотипы турниров: {e!r}")
        try:
            build_player_photos()
        except Exception as e:
            warn(f"Фото игроков: {e!r}")
    # build_hq_logos() — отключено 25.11: владелец убрал логотипы из шапки матча (функция осталась, файлы logos_hq в ветке data)
    try:
        build_positions()
    except Exception as e:
        warn(f"Позиции ProRoles: {e!r}")
    # «Будущие игры» на страницах команд — на каждом сборе (страницы целиком пересобираются раз в 3–12 ч, а расписание меняется чаще)
    # и сверка со свежими карточками матчей: состав, трофеи, MVP и мажоры у команды должны совпадать с тем, что в матче
    PFIELDS = ("mvp", "mvp_events", "majors", "major_wins", "major_events", "trophies", "event_wins", "event_seconds", "win_teams", "name_ru", "tags", "photo", "hl")
    by_team: dict = {}
    for mf in (OUT / "match").glob("*.json"):
        md = load_json(mf, {}) or {}
        for t in md.get("teams") or []:
            if t.get("name"):
                by_team[logo_key(t["name"])] = t
    n_up = n_sync = 0
    for f in (OUT / "team").glob("*.json"):
        d = load_json(f, None)
        if not d or not d.get("name"):
            continue
        try:
            bid = team_by_name(d["name"])
            if bid:
                d["upcoming"] = bo3_upcoming(bid)
                n_up += 1
        except Exception as e:
            warn(f"Будущие игры {d.get('name')}: {e!r}")
        mt = by_team.get(logo_key(d["name"]))
        if mt and mt.get("players"):
            mp = {norm(p.get("nick")): p for p in mt["players"]}
            if (not d.get("roster_src") == "lp" or len(d.get("roster") or []) < 5 <= len(mt["players"])) and mt.get("players"):
                # у матча состав точнее (Liquipedia + расписание): берём его, со всеми полями
                d["roster"] = [dict(p) for p in mt["players"]]
                d["coach"] = mt.get("coach") or d.get("coach") or []
            else:
                for p in d.get("roster") or []:
                    q = mp.get(norm(p.get("nick")))
                    if q:
                        for k in PFIELDS:
                            if q.get(k) and not p.get(k):
                                p[k] = q[k]
            if mt.get("prizes") and not d.get("prizes"):
                d["prizes"] = mt["prizes"]
            n_sync += 1
        # MVP и мажоры из памяти HLTV — без новых запросов
        for p, isc in [(x, False) for x in d.get("roster") or []] + [(x, True) for x in d.get("coach") or []]:
            pl, kp, _ = hltv_ref(p.get("nick") or "", isc, pimg_key(p.get("nick") or "", p.get("first_name") or p.get("name")))
            c = pl and (hltv_cache.get(f"{kp}:{pl['id']}") or (kp == "pinfo5" and hltv_cache.get(f"pinfo4:{pl['id']}")))
            if c and c.get("data"):
                for k, v in c["data"].items():
                    if v and not p.get(k):
                        p[k] = v
        save_json(f, d)
    print(f"Будущие игры обновлены у {n_up} команд, сверено с матчами: {n_sync}")
    if not STATS:
        try:
            pron_recheck()
        except Exception as e:
            warn(f"Проверка имён: {e!r}")
    for f in list((OUT / "team").glob("*.json")) + list((OUT / "match").glob("*.json")):  # ручные имена — и в старых файлах
        d = load_json(f, None)
        if d is not None and (NAME_RU or FIRST_RU):
            before = json.dumps(d, ensure_ascii=False)
            apply_name_ru(d)
            if json.dumps(d, ensure_ascii=False) != before:
                save_json(f, d)
    print(time_report())
    print(f"Готово: {len(listing)} матчей, PandaScore: {stats['panda_requests']}, bo3: {stats['bo3_requests']}, "
          f"переводов: {stats['translations']}, предупреждений: {len(stats['warnings'])}")
    if stats.get("gemini_models") or _gem_spent():
        print("Нейросеть Google за прогон: " + (", ".join(f"{k} {v}" for k, v in (stats.get("gemini_models") or {}).items()) or "—")
              + (" · исчерпаны на сегодня: " + ", ".join(k for k, v in _gem_spent().items() if v != "нет") if _gem_spent() else ""))
    if stats.get("alt_models"):
        print("Запасная нейросеть за прогон: " + ", ".join(f"{k} {v}" for k, v in stats["alt_models"].items()))
    return 0


def sched_sync(L: dict) -> None:
    """Владелец 24.11: после жеребьёвки мейджора новые пары — за 5–10 минут, а не через 30–60.
    Только пока идёт турнир тир-1 (есть его матч в ближайшие/последние сутки): один запрос к PandaScore.
    Новые матчи и пары, где появились команды, попадают в список (`t_sched`); карточку соберёт ближайший сбор статистики."""
    ms = L.get("matches") or []
    live = {m.get("tournament") for m in ms if m.get("tier") == "s" and m.get("begin_at")
            and abs((parse_iso(m["begin_at"]) or NOW) - NOW) < timedelta(hours=24)}
    if not live or not TOKEN:
        return
    try:
        batch = panda("/csgo/matches/upcoming", {"sort": "begin_at", "per_page": 100,
                                                 "range[begin_at]": f"{iso(NOW - timedelta(hours=6))},{iso(NOW + timedelta(days=4))}"})
    except Exception as e:
        warn(f"PandaScore расписание: {e!r}")
        return
    by = {str(m.get("id")): m for m in ms}
    added = changed = 0
    for m in batch:
        if ((m.get("tournament") or {}).get("tier") or "").lower() != "s":
            continue
        b = match_brief(m)
        if b["tournament"] not in live:
            continue
        old = by.get(str(b["id"]))
        names = [t.get("name") for t in b["teams"]]
        if old is None:
            if not names:
                continue
            b.update({"has_detail": False, "t_sched": iso(NOW)})
            ms.append(b)
            added += 1
        elif [t.get("name") for t in old.get("teams") or []] != names or old.get("begin_at") != b["begin_at"]:
            old.update({"teams": b["teams"], "begin_at": b["begin_at"], "name": b["name"], "stage": b["stage"], "t_sched": iso(NOW)})
            changed += 1
    if added or changed:
        ms.sort(key=lambda x: x.get("begin_at") or "")
        L["matches"] = ms
        save_json(OUT / "matches.json", L)
    print(f"Расписание: новых матчей {added}, обновлено пар {changed}")


def news_main() -> int:
    """Каждые ~20 минут: свежие посты каналов → лента и новости уже собранных матчей. Статистику не трогаем."""
    L = load_json(OUT / "matches.json", {}) or {}
    CURRENT_TOURS[:] = list(dict.fromkeys(m.get("tournament") for m in L.get("matches") or [] if m.get("tournament")))
    try:
        save_json(OUT / "feed.json", build_feed())
    except Exception as e:
        warn(f"Лента: {e!r}")
    for f in (OUT / "match").glob("*.json"):
        d = load_json(f, None)
        if not d or not d.get("teams"):
            continue
        try:
            d["news"] = build_news(d["teams"])
            save_json(f, d)
        except Exception as e:
            warn(f"Новости {f.stem}: {e!r}")
    try:
        sched_sync(L)  # в дни тир-1 турнира — новые пары сразу после жеребьёвки
    except Exception as e:
        warn(f"Новые матчи: {e!r}")
    try:
        d2_sync()  # каждые 5 минут: вето перед матчем и время начала
    except Exception as e:
        warn(f"dust2 матчи: {e!r}")
    try:
        op_veto_sync()  # вето появилось — линия Pinnacle под настоящие карты
    except Exception as e:
        warn(f"OddsPapi после вето: {e!r}")
    if op_cache:
        save_json(OP_CACHE_F, op_cache)
    try:
        live_series_sync()  # и сыгранные карты идущих матчей со статистикой
    except Exception as e:
        warn(f"Идущие матчи: {e!r}")
    try:
        quick_stages_sync(L)  # сетки идущих тир-1 турниров — раз в 5 минут
    except Exception as e:
        warn(f"Сетки: {e!r}")
    save_json(TG_CACHE_F, tg_cache)
    save_json(GIGA_USAGE_F, giga_usage)
    save_json(DEDUP_CACHE_F, dedup_cache)
    save_json(TR_CACHE_F, tr_cache)
    save_json(D2_STATS_F, d2_stats)
    print(f"Новости обновлены, предупреждений: {len(stats['warnings'])}")
    return 0


if __name__ == "__main__":
    sys.exit(news_main() if FAST else main())
