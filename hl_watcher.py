#!/usr/bin/env python3
"""
Astral: Hyperliquid trader takip ve sinyal botu
-----------------------------------------------
GitHub Actions'ta 5 dakikada bir başlar, her seferinde yaklaşık 100 saniye arayla 3 kez bakar (2 dakikadan sık). Hiç işlem açmaz, hiçbir cüzdana bağlanmaz.

- hl_traders.json'daki trader'ların Hyperliquid pozisyonlarını okur (herkese açık API). Listeyi yalnızca o dosya belirler;
  bot kendiliğinden kimseyi eklemez ya da çıkarmaz.
- Yeni pozisyonları ve onların büyütülmesini, küçültülmesini, kapatılmasını Telegram'a bildirir; aynı yönde en az
  3 kişi olunca "yüksek ihtimalli poz" der (signal_alerts).
- Sinyal kaydı (card_*): süren sinyalleri ve sonuçlarını tutar; ⭐ işareti, /durum ve "sinyal bitti" mesajı bunu kullanır.
- Haftalık yeni trader taraması (hl_weekly.py): pazar arar, pazartesi listeler.
- Trader sıralaması: 3 gün, 1 hafta, 1 ay (refresh_board; sitede ve /siralama komutunda gösterilir).
- Telegram komutları: /durum, /adaylar (Cloudflare Worker kuruluysa cevabı o verir; /siralama yalnızca Worker'da).

Simülasyondur; gerçek sonuçlar farklı olabilir. Yatırım tavsiyesi değildir.

Ortam değişkenleri: TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID
Dosyalar: hl_traders.json (ayarlar), hl_state.json (bot tarafından tutulur), hl_rotation.py (ölçüm formülleri)
"""

from __future__ import annotations

import collections
import datetime as dt
import html
import json
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import requests

import hl_rotation as rot_mod
import hl_scanner as scan_mod
import hl_weekly as weekly_mod

HERE = Path(__file__).resolve().parent
CONFIG_PATH = HERE / "hl_traders.json"
STATE_PATH = HERE / "hl_state.json"
SKILL_BASE_PATH = HERE / "hl_skill_base.json"     # eski işlem sayıları (bkz. refresh_skill)
DB_PATH = HERE / "hl_db.json"          # aday veritabanı (GitHub Actions önbelleğinde tutulur)
API = "https://api.hyperliquid.xyz/info"
IST = dt.timezone(dt.timedelta(hours=3))
SIZE_TOL = 0.001          # %0,1'den küçük boyut değişimlerini yok say
DISCLAIMER = "<i>Simülasyondur, yatırım tavsiyesi değildir.</i>"
LIGHT_TYPES = {"clearinghouseState", "spotClearinghouseState", "allMids", "l2Book", "orderStatus"}

session = requests.Session()
WEIGHT = {"used": 0}
_wlock = threading.Lock()
RATE_PER_MIN = 1000          # Hyperliquid sınırı dakikada 1200 ağırlık; payı bırakıyoruz
_recent = collections.deque()  # (zaman, ağırlık)


def _throttle(w: int) -> None:
    """Son 60 saniyedeki toplam ağırlık sınırı aşmayacak şekilde bekler."""
    while True:
        with _wlock:
            now = time.time()
            while _recent and now - _recent[0][0] > 60:
                _recent.popleft()
            used = sum(x[1] for x in _recent)
            if used + w <= RATE_PER_MIN or not _recent:
                _recent.append((now, w))
                return
            wait = 60 - (now - _recent[0][0]) + 0.05
        time.sleep(max(0.05, wait))


# --------------------------------------------------------------------------- #
# Yardımcılar
# --------------------------------------------------------------------------- #

def e(x) -> str:
    return html.escape(str(x), quote=False)


def usd(x: float, sign: bool = False) -> str:
    s = "+" if sign and x > 0 else ("−" if x < 0 else "")
    a = abs(x)
    if a >= 1e6:
        return f"{s}{a / 1e6:,.2f}M$"
    if a >= 1e4:
        return f"{s}{a / 1e3:,.1f}K$"
    return f"{s}{a:,.2f}$"


def pct(x: float) -> str:
    return f"{'+' if x > 0 else ('−' if x < 0 else '')}%{abs(x) * 100:.1f}"


def px(x: float | None) -> str:
    if not x:
        return "-"
    return f"{x:,.2f}" if x >= 100 else f"{x:,.4f}" if x >= 1 else f"{x:.6g}"


def side(s: float) -> str:
    return "LONG" if s > 0 else "SHORT"


def now_ist() -> dt.datetime:
    return dt.datetime.now(IST)


def iso(t: dt.datetime | None = None) -> str:
    return (t or now_ist()).isoformat(timespec="minutes")


def link(addr: str, label: str) -> str:
    return f'<a href="https://hyperdash.com/address/{addr}">{e(label)}</a>'


# --------------------------------------------------------------------------- #
# Hyperliquid (herkese açık /info)
# --------------------------------------------------------------------------- #

def post(body: dict):
    last = None
    t = body.get("type")
    # userFills 2000 kayda kadar döndüğü için pahalıdır; kısa aralıklı userFillsByTime ucuzdur
    _throttle(2 if t in LIGHT_TYPES else 120 if t == "userFills" else 40 if t == "userFillsByTime" else 20)
    for attempt in range(3):
        try:
            r = session.post(API, json=body, timeout=30)
            if r.status_code == 200:
                data = r.json()
                if data is not None:
                    w = 2 if body.get("type") in LIGHT_TYPES else 20
                    if body.get("type") in {"userFills", "userFillsByTime"} and isinstance(data, list):
                        w += len(data) // 20
                    with _wlock:
                        WEIGHT["used"] += w
                    return data
            last = f"HTTP {r.status_code}"
            if r.status_code == 429:
                time.sleep(10)
        except requests.RequestException as ex:
            last = str(ex)
        time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(f"Hyperliquid API yanıt vermedi: {last}")


def fetch_account(address: str, dexes: list[str]) -> dict:
    """Hesap değeri (perp hesapları + spot'taki serbest USDC) ve açık pozisyonlar."""
    equity, positions = 0.0, {}
    for dex in dexes:
        st = post({"type": "clearinghouseState", "user": address, "dex": dex})
        equity += float(st["marginSummary"]["accountValue"])
        for ap in st.get("assetPositions", []):
            p = ap["position"]
            szi = float(p["szi"])
            if szi == 0:
                continue
            positions[p["coin"]] = {
                "szi": szi,
                "entry": float(p.get("entryPx") or 0),
                "lev": float((p.get("leverage") or {}).get("value") or 1),
                "liq": float(p["liquidationPx"]) if p.get("liquidationPx") else None,
                "value": abs(float(p.get("positionValue") or 0)),
                "iso": (p.get("leverage") or {}).get("type") == "isolated",
                "margin": float(p.get("marginUsed") or 0),
            }
    try:
        spot = post({"type": "spotClearinghouseState", "user": address})
        for b in spot.get("balances", []):
            if b.get("coin") == "USDC":
                equity += max(0.0, float(b["total"]) - float(b.get("hold", 0)))
    except Exception:
        pass
    return {"equity": equity, "positions": positions}


def fetch_accounts(addrs: list[str], dexes: list[str]) -> dict:
    with ThreadPoolExecutor(max_workers=6) as ex:
        results = list(ex.map(lambda a: fetch_account(a, dexes), addrs))
    return dict(zip(addrs, results))


def fetch_mids(dexes: list[str]) -> dict[str, float]:
    out = {}
    for dex in dexes:
        for k, v in post({"type": "allMids", "dex": dex}).items():
            try:
                out[k] = float(v)
            except (TypeError, ValueError):
                pass
    return out


def fetch_portfolio(address: str):
    return post({"type": "portfolio", "user": address})


def fetch_fills(address: str):
    return post({"type": "userFills", "user": address, "aggregateByTime": True})


def fetch_fills_since(address: str, start_ms: int):
    return post({"type": "userFillsByTime", "user": address, "startTime": int(start_ms), "aggregateByTime": True})


def fetch_leaderboard() -> list:
    r = session.get(rot_mod.LEADERBOARD_URL, timeout=120)
    r.raise_for_status()
    return r.json().get("leaderboardRows", [])


# --------------------------------------------------------------------------- #
# Telegram
# --------------------------------------------------------------------------- #

class Telegram:
    def __init__(self, token: str, chat_id: str):
        self.url = f"https://api.telegram.org/bot{token}"
        self.chat_id = str(chat_id)
        self.errors: list[str] = []
        self.sent = 0

    def send(self, text: str) -> None:
        for chunk in [text[i:i + 3900] for i in range(0, len(text), 3900)]:
            try:
                r = session.post(self.url + "/sendMessage", json={
                    "chat_id": self.chat_id, "text": chunk, "parse_mode": "HTML",
                    "disable_web_page_preview": True}, timeout=20)
                body = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
                if r.status_code != 200 or not body.get("ok"):
                    err = f"HTTP {r.status_code}: {body.get('description', r.text[:120])}"
                    self.errors.append(err)
                    print(f"[hata] Telegram mesajı reddedildi: {err}", file=sys.stderr)
                else:
                    self.sent += 1
            except requests.RequestException as ex:
                self.errors.append(str(ex))
                print(f"[hata] Telegram'a ulaşılamadı: {ex}", file=sys.stderr)
            time.sleep(0.5)

    def commands(self, offset: int) -> tuple[list[str], int]:
        try:
            r = session.get(self.url + "/getUpdates", params={"offset": offset, "timeout": 0},
                            timeout=20).json()
        except Exception:
            return [], offset
        cmds = []
        for u in r.get("result", []):
            offset = max(offset, u["update_id"] + 1)
            msg = u.get("message") or {}
            if str((msg.get("chat") or {}).get("id")) == self.chat_id:
                t = (msg.get("text") or "").strip().split("@")[0].lower()
                if t.startswith("/"):
                    cmds.append(t)
        return cmds, offset


# --------------------------------------------------------------------------- #
# Olay tespiti
# --------------------------------------------------------------------------- #

def classify(prev: float, now: float) -> str | None:
    if prev == 0 and now == 0:
        return None
    if prev == 0:
        return "OPEN"
    if now == 0:
        return "CLOSE"
    if (prev > 0) != (now > 0):
        return "FLIP"
    if abs(abs(now) - abs(prev)) <= abs(prev) * SIZE_TOL:
        return None
    return "INCREASE" if abs(now) > abs(prev) else "DECREASE"


# --------------------------------------------------------------------------- #
# Durum
# --------------------------------------------------------------------------- #

def load_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def init_state() -> dict:
    return {
        "version": 2,
        "started": iso(),
        "snapshots": {},
        "roles": {},         # listedekiler: active = sinyallere girer, bench = yalnızca okunur (ayarda "copy": false)
        "metrics": {},
        "rotation": {"changes": [], "dropped": {}},
        "tg_offset": 0,
        "fail_count": 0,
    }


def migrate(state: dict) -> None:
    """Eksik alanları tamamlar ve kaldırılan sanal portföyün kayıtlarını siler."""
    for k, v in init_state().items():
        state.setdefault(k, v)
    for k in ("closed", "closed_pnl", "last_report", "watch_events", "alerts", "patches", "snap_ms"):
        state.pop(k, None)
    # Cloudflare'deki site güncellenene kadar eski site sürümü bu alanları boş da olsa arar
    state.update(subs={}, shadow={}, history=[])
    state["rotation"] = {k: state["rotation"].get(k) or v for k, v in (("changes", []), ("dropped", {}))}


def actives(state: dict) -> list[str]:
    return [a for a, r in state["roles"].items() if r["role"] == "active"]


CONSENSUS_DEFAULTS = {"enabled": True, "min_traders": 3, "cut_steps": [0.25, 0.50, 0.75], "single_dexes": ["xyz"], "min_usd": 100, "dust_usd": 10,
                      "grow_step": 0.50, "strong_ratio": 2, "strong_share": 0.05, "high_lev": 10,
                      "size_min": 0.02, "size_big": 0.10, "card_cost": 0.0029, "card_keep": 500,
                      "crumb": 0.01, "crumb_out": 0.007,          # bakiyenin bu oranından küçük pozisyon kırıntıdır, kişi sayımına girmez
                      "end_ratio": 1.5,                           # o yöndekiler ters yöndekilerin bu katının altına inince sinyal biter
                      "exit_hours": 24, "exit_min": 2, "exit_share": 0.25, "exit_hold_min": 60}


def ago_text(ms: float | None, now_ms: int) -> str:
    if not ms:
        return "daha önce açmıştı"
    m = max(0, now_ms - ms) / 60_000
    if m < 10:
        return "şimdi açtı"
    return f"{m:.0f} dk önce açtı" if m < 90 else f"{m / 60:.0f} sa önce açtı" if m < 2880 else f"{m / 1440:.0f} gün önce açtı"


# --- Sinyal kaydı: her ortak yön sinyaline sanal olarak girilir, o yönde min_traders'tan az kişi kalınca çıkılır.
#     Güçlü ve zayıf sinyaller ayrı tutulur; aynı varlık ve yönde her türden aynı anda tek kayıt açık olur.
#     Kayıt: k varlık|yön, g 1 güçlü / 0 zayıf, t giriş ms, p giriş fiyatı, h o andaki trader'lar, m en kötü an,
#     l son getiri, d 1 günlük getiri, r sonuç, e çıkış ms. Getiriler brüt; masraf raporda düşülür (fonlama hariç).

def card_open(st: dict, gk: str, strong: bool, mid: float | None, holders: list, now_ms: int) -> None:
    book = st.setdefault("card", {"open": [], "hist": [], "week": None})
    if mid and not any(x["k"] == gk and x["g"] == int(strong) for x in book["open"]):
        book["open"].append({"k": gk, "g": int(strong), "t": now_ms, "p": mid, "h": [a[:8] for a in holders], "m": 0.0, "l": 0.0})


def card_ret(x: dict, mid: float) -> float:
    return (mid / x["p"] - 1) * (1 if x["k"].endswith("|L") else -1)


def card_result(st: dict, gk: str, mid: float | None, al: dict) -> str:
    xs = [x for x in (st.get("card") or {}).get("open", []) if x["k"] == gk]
    if not xs or not mid:
        return ""
    return ", ".join(f"{'güçlü' if x['g'] else 'zayıf'} sinyalde {pct(card_ret(x, mid) - al['card_cost'])}" for x in sorted(xs, key=lambda x: -x["g"])) \
        + " (masraf dahil, kaldıraçsız)"


def alive(groups: dict, coin: str, sd: str, al: dict) -> bool:
    """Sinyal sürüyor mu: o yönde yeterli kişi var ve trader'lar bölünmemiş."""
    n, o = len(groups.get((coin, sd), [])), len(groups.get((coin, "S" if sd == "L" else "L"), []))
    return n >= al["min_traders"] and n >= al["end_ratio"] * o


def card_update(st: dict, groups: dict, mids: dict, al: dict, now_ms: int) -> None:
    book = st.get("card")
    if not book:
        return
    keep = []
    for x in book["open"]:
        coin, sd = x["k"].rsplit("|", 1)
        mid = mids.get(coin)
        if mid:
            x["l"] = round(card_ret(x, mid), 5)
            x["m"] = min(x["m"], x["l"])
        if not alive(groups, coin, sd, al):
            x["r"], x["e"] = x["l"], now_ms
            book["hist"].append(x)
        else:
            keep.append(x)
    book["open"] = keep
    for x in keep + book["hist"]:
        if "d" not in x and now_ms - x["t"] >= 86_400_000:
            mid = mids.get(x["k"].rsplit("|", 1)[0])
            x["d"] = round(card_ret(x, mid), 5) if mid and now_ms - x["t"] < 2 * 86_400_000 else None
    book["hist"] = book["hist"][-al["card_keep"]:]


def signal_alerts(state: dict, cfg: dict, mids: dict, opened: set, now_ms: int) -> list[str]:
    """Telegram'a giden işlem bildirimleri. Yalnızca aktif listedekilerin kendi hesaplarındaki pozisyonlara bakılır.
    1) Her açılış: bir trader pozisyon açtığında (ya da yön değiştirdiğinde) kaç kişi olduğuna bakılmadan bildirim gider.
    2) Yüksek ihtimalli poz: açılış anında aynı varlıkta aynı yönde en az min_traders kişi varsa VE bunlar ters yöndekilerin en az
       strong_ratio katıysa bildirim bu başlıkla gider; 4., 5. ... kişi açtıkça yinelenir. Trader'lar bölünmüşse açılış normal
       "yeni pozisyon" olarak gider. Kırıntılar (bakiyenin crumb oranından küçük pozisyonlar) kişi sayımına girmez; kırıntı olarak
       açılıp 24 saat içinde büyüyen pozisyon, sayıma girdiği anda yeni açılmış gibi değerlendirilir.
    3) Takip: yalnızca bildirimi gitmiş YENİ pozisyonlar (told) büyütülür, küçültülür ya da kapatılırsa bildirim gider. Bu kural
       başlamadan (since) önce açılmış pozisyonlar ve listeye sonradan eklenen trader'ların o anki pozisyonları "eski"dir:
       ortak yön sayımına girerler ama kendi hareketleri bildirilmez. Küçültme en büyük boyuta göre cut_steps basamaklarında
       (%25, %50, %75), büyütme son bildirilen boyuta göre her grow_step (%50) artışta bir kez yazılır.
    4) Güçlü sinyal (⭐): yüksek ihtimalli poz VE yeni açanın pozisyonu hesap değerinin en az strong_share'i.
       💎: yeni açan "nadir ama isabetli" ise (rare_ok) bildirim bu başlıkla başlar.
    5) Bildirimi gitmiş bir sinyal sürmüyorsa (alive: kişi azaldı ya da trader'lar bölündü) "sinyal bitti" bildirimi gider. Sinyal kaydı: card_* fonksiyonları.
    6) Toplu çıkış: son exit_hours saatte aynı varlık ve yönden en az exit_min kişi (o yöndekilerin en az exit_share'i) çıktıysa
       uyarı gider, her yeni çıkışta yinelenir. En az exit_hold_min dakika tutulan ve kırıntı olmayan pozisyonlar sayılır.
    Çok küçük tutarlar yok sayılır: yeni pozisyon min_usd'ye ulaşınca "açıldı", dust_usd'nin altına inince "kapandı" sayılır.
    opened: bu çalışmada açılanlar, {(adres, varlık)}.
    state["signals"]: pos = {"adres|varlık": [yön, açılış ms, en büyük boyut, giriş, bildirilen basamak, son boyut]}, groups = {"varlık|yön": [adresler]},
    told = {"adres|varlık": son bildirilen boyut}"""
    al = {**CONSENSUS_DEFAULTS, **(cfg.get("consensus") or {})}
    if not al["enabled"]:
        return []
    first = "signals" not in state
    st = state.setdefault("signals", {"pos": {}, "groups": {}})
    overview = st.get("v") != 2                 # özet mesajının ayrıntılı hali bir kez gönderilir
    st["v"] = 2
    if first:                                   # önceki sürümün açılış zamanlarını devral
        for k, v in ((state.pop("consensus", None) or {}).get("since") or {}).items():
            st["pos"][k] = [v[0], v[1], None, None, 0, None]
    if "told" not in st:                        # yeni kural başlıyor: önceden bildirilenlerin takibi bırakılır
        st.update(told={}, since=now_ms, groups={}, live={})
    told, since = st["told"], st["since"]
    act = actives(state)
    roster = set(act)
    single = lambda c: ":" in c and c.split(":", 1)[0] in al["single_dexes"]
    name = lambda c: e(c.split(":", 1)[-1])
    yon = lambda sd: side(1 if sd == "L" else -1)

    cur, pos, groups, drops, small = {}, {}, {}, {}, set()     # groups: sayıma girenler
    every = {}                                  # kırıntılar dahil hepsi
    was_small, opened = set(st.get("small") or []), set(opened)
    for a in act:
        for coin, p in ((state["snapshots"].get(a) or {}).get("positions") or {}).items():
            if not p.get("szi"):
                continue
            k, sd = f"{a}|{coin}", "L" if p["szi"] > 0 else "S"
            tracked = st["pos"].get(k)
            if p["value"] < (al["dust_usd"] if tracked and tracked[0] == sd else al["min_usd"]):
                small.add(k)
                if overview:                        # sürüm geçişi: önceden sayılan kırıntılar sessizce düşer
                    st["pos"].pop(k, None)
                continue
            if k in was_small:                      # kırıntıyken büyüdü: şimdi açılmış say
                opened.add((a, coin))
            cur[k] = (sd, abs(p["szi"]), p)
    st["small"] = sorted(small)
    # kırıntı: bakiyesine göre çok küçük pozisyon. Sınırda gidip gelmesin diye sayıma girmişse daha düşük bir eşikte çıkar.
    was_crumb, old_rule = set(st.get("crumbs") or []), "crumbs" not in st
    crumbs = set()
    for k, (sd, _, p) in cur.items():
        eq_ = (state["snapshots"].get(k.split("|", 1)[0]) or {}).get("equity") or 0
        seen_ = k in st["pos"] and st["pos"][k][0] == sd and k not in was_crumb and not old_rule
        if eq_ > 0 and p["value"] / eq_ < (al["crumb_out"] if seen_ else al["crumb"]):
            crumbs.add(k)
    st["crumbs"] = sorted(crumbs)
    left_now = {}                                         # bu bakışta çıkanlar: {(varlık, yön): [(adres, giriş, ne oldu)]}
    # kapanan, yön değiştiren ve küçülenler
    for k, (sd, t, peak, entry, step, size) in st["pos"].items():
        a, coin = k.split("|", 1)
        if a not in roster:
            continue
        c = cur.get(k)
        if c is None or c[0] != sd:
            if k not in was_crumb and not old_rule and (t is None or now_ms - t >= al["exit_hold_min"] * 60_000):
                left_now.setdefault((coin, sd), []).append((a, entry, "close" if c is None else "flip"))
            if k in told:
                drops.setdefault((coin, sd), []).append((a, "close" if c is None else "flip", size, 0.0, entry))
            continue
        ent = c[2].get("entry")
        if not peak or c[1] > peak:                       # yeni zirve: basamaklar baştan sayılır
            peak, step = c[1], 0
        hit = sum(1 for x in al["cut_steps"] if c[1] <= peak * (1 - x) * (1 + 1e-9))
        if hit > step:
            step = hit
            if k in told:
                told[k] = c[1]
                drops.setdefault((coin, sd), []).append((a, "cut", peak, c[1], ent))
        elif k in told and c[1] >= told[k] * (1 + al["grow_step"]) * (1 - 1e-9):
            drops.setdefault((coin, sd), []).append((a, "grow", told[k], c[1], ent))
            told[k], step = c[1], hit                     # büyüttükten sonra yeniden küçültürse yine bildirilir
        pos[k] = [sd, t, peak, ent, step, c[1]]
    for k, (sd, sz, p) in cur.items():
        a, coin = k.split("|", 1)
        if k not in pos:
            pos[k] = [sd, now_ms if (a, coin) in opened else None, sz, p.get("entry"), 0, sz]
        every.setdefault((coin, sd), []).append((a, p, pos[k][1]))
        if k not in crumbs:
            groups.setdefault((coin, sd), []).append((a, p, pos[k][1]))
    st["pos"] = pos
    # kırıntı olarak açılıp büyüyen yeni pozisyon: sayıma şimdi girdi
    grown = {tuple(k.split("|", 1)) for k in was_crumb - crumbs if k in pos and pos[k][1] and pos[k][1] >= since and now_ms - pos[k][1] < 86_400_000}
    for k in [k for k in told if k not in pos or pos[k][1] is None or pos[k][1] == now_ms]:
        del told[k]                                       # kapandı, yön değiştirdi ya da listeden çıktı

    def follow(a, coin):
        """Bildirimde adı geçen yeni pozisyon bundan sonra takip edilir; eski pozisyonlar edilmez."""
        k = f"{a}|{coin}"
        if (pos[k][1] or 0) >= since:
            told[k] = pos[k][5]

    def terms(a, p):
        """Giriş fiyatı, kaldıraç, bakiyenin (hesap değerinin) teminat olarak bağlanan payı, büyüklük."""
        eq = (state["snapshots"].get(a) or {}).get("equity") or 0
        lev = p.get("lev") or 1
        mg = p.get("margin") or p["value"] / lev
        r = mg / eq * 100 if eq > 0 else None
        part = f" · bakiyenin %{r:.0f} kadarı" if r is not None and r >= 1 else " · bakiyenin %1'inden azı" if r is not None else ""
        return f"giriş {px(p.get('entry'))} · {lev:g}x{part} · {usd(p['value'])}"

    def row(a, p, t, new, coin):
        sk = skill_of(state, a, coin)
        return (f"{'🆕' if new else '•'} {link(a, label_of(state, a))} · {ago_text(t, now_ms)}\n   {terms(a, p)}"
                + (f"\n   {skill_line(coin, sk)}" if sk else "") + (f"\n   {rare_line(rr)}" if (rr := rare_of(state, a)) else ""))

    mid_of = lambda v: (sorted(v)[(len(v) - 1) // 2] + sorted(v)[len(v) // 2]) / 2

    def shares(g):
        """[(pozisyon / hesap değeri, adres)] büyükten küçüğe"""
        eq = lambda a: (state["snapshots"].get(a) or {}).get("equity") or 0
        return sorted(((p["value"] / eq(a), a) for a, p, _ in g if eq(a) > 0), reverse=True)

    def size_text(g):
        """Trader'lar bakiyelerine göre ne kadar büyük girmiş; bakiyesi bilinen yoksa boş."""
        ex, out = shares(g), []
        if ex:
            m = mid_of([x for x, _ in ex])
            big = [(x, a) for x, a in ex if x >= al["size_big"]]
            low = sum(x < al["size_min"] for x, _ in ex)
            parts = [f"{len(big)} kişi büyük girmiş (" + ", ".join(f"{e(a[:6])}: pozisyonu bakiyesinin %{x * 100:.0f} kadarı" for x, a in big[:3])
                     + (" …" if len(big) > 3 else "") + ")"] if big else []
            parts += [f"{n} kişi {t}" for n, t in ((len(ex) - len(big) - low, "orta"), (low, "küçük")) if n]
            out.append(f"👥 <b>Ne kadar ciddiler?</b> {'Yüksek' if m >= al['size_big'] else 'Orta' if m >= al['size_min'] else 'Düşük'}: " + ", ".join(parts))
        return "\n".join(out)

    def late_text(coin, sd, g, new):
        """Şu anki fiyat, yeni açanın ve önceden açanların girişine göre nerede (yalnızca bilgi; geçmiş testte sonucu kötüleştirmedi)."""
        mid, sg = mids.get(coin), 1 if sd == "L" else -1
        d = [(sg * (mid / p["entry"] - 1) * 100, a in new) for a, p, _ in g if mid and p.get("entry")]
        n, o = [x for x, y in d if y], [x for x, y in d if not y]
        if not n:
            return None
        x = mid_of(n)
        t = ("Hayır, fiyat yeni açanın girişine yakın" if abs(x) < 1 else f"Hayır, fiyat yeni açanın girişinden %{-x:.1f} daha iyi" if x < 0
             else f"{'Biraz' if x < 3 else 'Evet'}, fiyat yeni açanın girişinden %{x:.1f} ilerlemiş")
        if o:
            y = mid_of(o)
            t += ". Önceden açanlar " + ("girişlerine yakın" if abs(y) < 1 else f"yaklaşık %{abs(y):.1f} {'kârda' if y > 0 else 'zararda'}")
        return f"⏱ <b>Geç mi kaldın?</b> {t}."

    msgs = []
    live = st.setdefault("live", {k: 1 for k in st["groups"] if len(groups.get(tuple(k.rsplit("|", 1)), [])) >= al["min_traders"]})
    ended = {k for k in live if not alive(groups, *k.rsplit("|", 1), al)}
    for k in ended:
        del live[k]
    if old_rule:                                # yeni sayım kuralına geçiş: eski kuralın sinyalleri sessizce düşer
        ended = set()

    def end_text(gk):
        coin, sd = gk.rsplit("|", 1)
        n = len(groups.get((coin, sd), []))
        res = card_result(st, gk, mids.get(coin), al)
        o = len(groups.get((coin, "S" if sd == "L" else "L"), []))
        why = f"trader'lar bölündü ({n} {yon(sd)}, {o} {yon('S' if sd == 'L' else 'L')})" if n >= al["min_traders"] else f"bu yönde {n} trader kaldı"
        return (f"🏁 <b>Sinyal bitti: {name(coin)} {yon(sd)}</b> · {why}"
                + (f"\nSinyal fiyatından bu yana: {res}" if res else ""))

    # Toplu çıkış
    exits, warn_exit = st.setdefault("exits", {}), {}
    for gk in list(exits):
        exits[gk] = [x for x in exits[gk] if now_ms - x[0] < al["exit_hours"] * 3_600_000 and x[1] in roster]
        if not exits[gk]:
            del exits[gk]
    for (coin, sd), xs in left_now.items():
        gk, mid = f"{coin}|{sd}", mids.get(coin)
        for a, entry, what in xs:
            ret = (mid / entry - 1) * (1 if sd == "L" else -1) if mid and entry else None
            exits[gk] = [x for x in exits.get(gk, []) if x[1] != a] + [[now_ms, a, None if ret is None else round(ret, 4), what]]
        stay = {a for a, _, _ in groups.get((coin, sd), [])}
        gone = [x for x in exits[gk] if x[1] not in stay]           # kapatıp yeniden açan sayılmaz
        if len(gone) >= al["exit_min"] and len(gone) >= al["exit_share"] * (len(gone) + len(stay)):
            o = len(groups.get((coin, "S" if sd == "L" else "L"), []))
            warn_exit[(coin, sd)] = "\n".join(
                [f"🚪 <b>TOPLU ÇIKIŞ: {name(coin)} {yon(sd)}</b>", f"Son {al['exit_hours']} saatte {len(gone)} trader bu yönden çıktı:"]
                + [f"• {link(a, label_of(state, a))} " + ("yön değiştirdi" if what == "flip" else "kapattı")
                   + (" · şimdi" if now_ms - t < 600_000 else f" · {max(1, round((now_ms - t) / 3_600_000))} sa önce") + (f" · girişine göre {pct(ret)}" if ret is not None else "")
                   for t, a, ret, what in sorted(gone, key=lambda x: -x[0])[:8]]
                + [f"Bu yönde kalan: {len(stay)} trader, ters yönde {o}. Bu pozisyondaysan gözden geçir."])

    # A) kapatma / küçültme / büyütme (yalnızca bildirimi gitmiş yeni pozisyonlar)
    for (coin, sd), items in sorted(drops.items()):
        gk = f"{coin}|{sd}"
        mid = mids.get(coin)
        kinds = {"close" if x[1] == "flip" else x[1] for x in items}
        lines = [("🔴" if "close" in kinds else "📉" if "cut" in kinds else "📈") + f" <b>{name(coin)} {yon(sd)}: "
                 + " ve ".join(t for q, t in (("close", "kapanış"), ("cut", "küçültme"), ("grow", "büyütme")) if q in kinds) + "</b>"]
        for a, what, ref, now, entry in items:
            res = ""
            if entry:
                res = f" · giriş {px(entry)}"
            if mid and entry:
                res += f" · girişe göre kâr-zarar {pct((mid / entry - 1) * (1 if sd == 'L' else -1))}"
            if what == "cut":
                sizes = f" ({usd(ref * mid)} → {usd(now * mid)})" if mid else ""
                lines.append(f"• {link(a, label_of(state, a))} pozisyonunu zirvesine göre %{(1 - now / ref) * 100:.0f} küçülttü{sizes}{res}")
            elif what == "grow":
                sizes = f" ({usd(ref * mid)} → {usd(now * mid)})" if mid else ""
                lines.append(f"• {link(a, label_of(state, a))} pozisyonunu %{(now / ref - 1) * 100:.0f} büyüttü{sizes}{res}")
            else:
                size = f" (~{usd(ref * mid)})" if mid and ref else ""
                lines.append(f"• {link(a, label_of(state, a))} " + ("kapattı" if what == "close" else
                             f"yön değiştirdi: {yon(sd)} → {yon('S' if sd == 'L' else 'L')}") + size + res)
        left = [a for a, _, _ in groups.get((coin, sd), [])]
        lines.append(f"Bu yönde {'kalan' if 'close' in kinds else 'şu an'}: {len(left)} trader" + (f" ({e(', '.join(a[:6] for a in left[:8]))}"
                     + (" …" if len(left) > 8 else "") + ")" if left else ""))
        if gk in ended:
            lines.append(end_text(gk))
            ended.discard(gk)
        if (coin, sd) in warn_exit:                      # aynı haber iki mesaj olmasın
            lines = [warn_exit.pop((coin, sd)), ""] + lines
        msgs.append("\n".join(lines))
    for (coin, sd), t in sorted(warn_exit.items()):
        gk = f"{coin}|{sd}"
        msgs.append(t + ("\n" + end_text(gk) if gk in ended else ""))
        ended.discard(gk)
    msgs += [end_text(gk) for gk in sorted(ended)]      # ör. listeden trader çıkarılınca
    # grup üyeliği: pozisyonu kalmayanlar düşer
    for gk in list(st["groups"]):
        coin, sd = gk.rsplit("|", 1)
        hold = {a for a, _, _ in groups.get((coin, sd), [])}
        st["groups"][gk] = [a for a in st["groups"][gk] if a in hold]
        if not st["groups"][gk]:
            del st["groups"][gk]
    # B) açılışlar
    def high_odds(coin, sd):
        n, o = len(groups.get((coin, sd), [])), len(groups.get((coin, "S" if sd == "L" else "L"), []))
        return n >= al["min_traders"] and n >= al["strong_ratio"] * o

    for (coin, sd), ev in sorted(every.items(), key=lambda x: (not high_odds(*x[0]), x[0])):   # önce yüksek ihtimalliler
        fresh = [a for a, _, _ in ev if (a, coin) in opened]
        g = groups.get((coin, sd), [])
        new = [a for a, _, _ in g if (a, coin) in opened or (a, coin) in grown]      # sayıma girenlerden yeni olanlar
        joint = high_odds(coin, sd) and bool(new)
        if joint:
            new += [a for a in fresh if a not in new]
            g = g + [x for x in ev if x[0] in fresh and x[0] not in {y[0] for y in g}]
        elif fresh:
            new, g = fresh, ev
        else:
            continue
        n = len(groups.get((coin, sd), []))
        tiny = {a for a in new if f"{a}|{coin}" in crumbs}
        other = len(groups.get((coin, "S" if sd == "L" else "L"), []))
        share = max(p["value"] / max((state["snapshots"].get(a) or {}).get("equity") or 0, 1e-9) for a, p, _ in g if a in new)
        split = not joint and n >= al["min_traders"]
        strong = joint and share >= al["strong_share"]
        if joint:
            gk = f"{coin}|{sd}"
            st["groups"][gk] = [a for a, _, _ in groups[(coin, sd)]]
            live[gk] = 1
            card_open(st, gk, strong, mids.get(coin), st["groups"][gk], now_ms)
            lines = [f"⭐ <b>YÜKSEK İHTİMALLİ POZ (güçlü sinyal): {n} trader {name(coin)} {yon(sd)}</b>" if strong else
                     f"🎯 <b>YÜKSEK İHTİMALLİ POZ: {n} trader {name(coin)} {yon(sd)}</b>"]
        else:
            lines = [f"🏛 <b>Kripto dışı: {name(coin)} {yon(sd)}</b>" if single(coin) else f"🆕 <b>Yeni pozisyon: {name(coin)} {yon(sd)}</b>"]
        rare = [a for a in new if rare_of(state, a)]
        if rare:                                   # telefonda ilk satırda görünsün
            lines.insert(0, f"💎 <b>NADİR AMA İSABETLİ TRADER POZ AÇTI: {e(', '.join(a[:6] for a in rare))}</b>")
        for a, _, _ in g:
            if joint or a in new:
                follow(a, coin)
        rows = [row(a, p, t, a in new, coin) for a, p, t in sorted(g, key=lambda x: (x[0] not in new, -(x[2] or 0))) if a in new or not split]
        if not joint:
            lines += rows
        lines.append((f"Şu anki fiyat {px(mids.get(coin))} · " if mids.get(coin) else "")
                     + (f"ters yönde {other} trader var" if other else "ters yönde kimse yok"))
        if tiny:
            lines.append(f"Küçük pozisyon: {e(', '.join(sorted(a[:6] for a in tiny)))} pozisyonu, kaldıraçla birlikte bile bakiyesinin %1'inden küçük. Kişi sayımına katılmadı.")
        if split:
            lines.append(f"🚧 Trader'lar bölünmüş ({n} {yon(sd)}, {other} {yon('S' if sd == 'L' else 'L')}), ortak bir yön yok.")
        elif joint and not strong:
            lines.append(f"Zayıf sinyal: yeni açanın pozisyonu bakiyesine göre küçük (%{share * 100:.1f}).")
        if joint:
            lines += [x for x in (size_text(g), late_text(coin, sd, g, new)) if x] + ["", "<b>Trader'lar</b>"] + rows
        high = sorted(((p.get("lev") or 1, a) for a, p, _ in g if (p.get("lev") or 1) >= al["high_lev"] and (a in new or not split)), reverse=True)
        if high:
            lines.append("📌 Not: yüksek kaldıraç: " + ", ".join(f"{e(a[:6])} {lv:g}x" for lv, a in high)
                         + f". {high[0][0]:g}x ile girersen fiyatın yaklaşık %{100 / high[0][0]:.0f} terse gitmesi pozisyonunu siler.")
        msgs.append("\n".join(lines))
    # C) ilk çalışma: zaten en az min_traders kişinin olduğu durumlar takibe alınır ve ayrıntılı özet gönderilir
    if first or overview:
        have = sorted(((len(g), coin, sd, g) for (coin, sd), g in groups.items() if high_odds(coin, sd)),
                      key=lambda x: (-x[0], x[1]))
        parts = [f"📋 <b>Şu an en az {al['min_traders']} trader'ın aynı yönde olduğu {len(have)} durum</b>"] if have else []
        for n, coin, sd, g in have:
            now_px = f" · şu an {px(mids.get(coin))}" if mids.get(coin) else ""
            block = "\n".join([f"<b>{name(coin)} {yon(sd)}: {n} trader</b>{now_px}"]
                              + [f"• {e(a[:6])} · {terms(a, p)}" for a, p, _ in sorted(g, key=lambda x: -x[1]["value"])])
            if len(parts[-1]) + len(block) > 3600:      # Telegram sınırı 4096 karakter
                parts.append(block)
            else:
                parts[-1] += "\n\n" + block
        msgs += parts
    card_update(st, groups, mids, al, now_ms)
    return msgs


def icon_of(state: dict, a: str) -> str:
    """Adın başındaki simge (sitedeki iconFor ile aynı kural). 👑 BTC'de 🏅 şartını sağlayan; ✅ ANT'te başarılı: en az 5 işlem,
    en az %60 kazanç, net kâr; 🤴 ANT'te başarılı ve BTC'de de 7'den fazla işlemin yarısından çoğunu kazanıp net kârda olan.
    Liste dosyasında "crown": true yazılan trader BTC'de başarılı sayılır (elle verilen taç)."""
    crown = (state.get("roles", {}).get(a) or {}).get("crown")
    c = ((state.get("skill") or {}).get(a) or {}).get("c") or {}
    btc, ant = c.get("BTC"), c.get("xyz:ANT")
    if ant and ant[0] >= 5 and ant[1] / ant[0] >= 0.6 and ant[2] > 0:
        return "🤴 " if crown or btc and btc[0] > SKILL_MIN and btc[1] / btc[0] > 0.5 and btc[2] > 0 else "✅ "
    return "👑 " if crown or btc and skill_ok(btc) else ""


def label_of(state: dict, a: str) -> str:
    return icon_of(state, a) + ((state["roles"].get(a) or {}).get("label") or a[:8])


# --------------------------------------------------------------------------- #
# Liste değişiklikleri
# --------------------------------------------------------------------------- #


def remove_trader(state: dict, a: str, reason: str) -> str:
    label = (state["roles"].pop(a, None) or {}).get("label", a[:8])
    state["snapshots"].pop(a, None)
    state["metrics"].pop(a, None)
    state["rotation"]["dropped"][a] = iso()
    state["rotation"]["changes"] = (state["rotation"]["changes"] + [[iso(), "remove", a, label]])[-200:]
    return f"🗑 {link(a, label)} listeden çıkarıldı ({e(reason)})"


def sync_config(state: dict, cfg: dict) -> list[str]:
    """Ayar dosyasındaki listeyi uygular: silinenler çıkar, yeniler girer. Bot kendiliğinden kimseyi eklemez ya da çıkarmaz."""
    want = {t["address"].lower(): t for t in cfg["traders"]}
    notes = [remove_trader(state, a, "ayar dosyasından silindi") for a in list(state["roles"]) if a not in want]
    for a, t in want.items():
        if a not in state["roles"] and state["snapshots"]:
            state["rotation"]["changes"].append([iso(), "new", a, t.get("label") or a[:8]])     # sitedeki değişiklik listesi için
        r = state["roles"].setdefault(a, {"label": a[:8], "source": "config", "since": iso()})
        r.update(role="active" if t.get("copy", True) else "bench", label=t.get("label") or r["label"], pin=bool(t.get("pin")), crown=bool(t.get("crown")))
        state["rotation"]["dropped"].pop(a, None)
    return notes


# --------------------------------------------------------------------------- #
# Trader ölçümleri
# --------------------------------------------------------------------------- #

def budget_left(rot: dict) -> int:
    return rot["weight_budget"] - WEIGHT["used"]


SMALL_ACCOUNT = 50_000        # son 1 ayda bakiyesi bunu hiç aşmayan hesap küçük sayılır


def scale_small(portfolio):
    """hl_rotation'daki ölçüm 20.000 $'ın altındaki bakiyeyi hesaba katmaz; küçük hesaplar bu yüzden ölçülemez. Bakiye ve kâr
    aynı sayıyla (20) çarpılınca oranlar (getiri, düşüş, Sharpe) aynı kalır, sınır ise bu hesaplar için 1.000 $'a iner.
    Büyük hesaplara dokunulmaz."""
    av = [float(v) for _, v in rot_mod._period(portfolio, "month").get("accountValueHistory") or []]
    if not av or max(av) >= SMALL_ACCOUNT:
        return portfolio
    return [[k, {**(d or {}), **{h: [[t, float(v) * 20] for t, v in (d or {}).get(h) or []]
                                 for h in ("accountValueHistory", "pnlHistory")}}] for k, d in portfolio]


def refresh_metrics(state: dict, rot: dict, now_ms: int) -> None:
    """Her çalışmada, API sınırına takılmadan, ölçümü en eski olan birkaç trader'ı günceller."""
    def age_key(a):                      # "net": son 3 ay para giriş çıkışından arındırılmış; eski ölçümler hemen yenilenir
        m = state["metrics"].get(a) or {}
        return m.get("t", 0) if m.get("net") else 0

    order = sorted(state["roles"], key=age_key)
    for a in order:
        if now_ms - age_key(a) < 20 * rot_mod.HOUR_MS:
            break
        if budget_left(rot) < 160:
            break
        try:
            since = (state["roles"].get(a) or {}).get("since")
            since_ms = int(dt.datetime.fromisoformat(since).timestamp() * 1000) if since else None
            pf = fetch_portfolio(a)
            m = rot_mod.analyze(scale_small(pf), fetch_fills(a), now_ms, since_ms)
            m.update(ret_90=net_return(pf, now_ms, 90), net=1)
            state["metrics"][a] = m
            state["metrics"][a]["since"] = since
        except Exception as ex:
            print(f"[uyarı] {a[:8]} ölçümü alınamadı: {ex}", file=sys.stderr)
            break


BOARD_DAYS = (3, 7, 30)       # sıralama dönemleri (gün)
BOARD_MIN = 1_000             # bundan küçük bakiyede yüzde anlamsız


def period_series(portfolio, start: float) -> tuple[list, list]:
    """start'ı kapsayan en sık (kâr, bakiye) kayıtları; yoksa ([], [])."""
    for pk, ak, slack in (("perpDay", "day", 0), ("perpWeek", "week", 6), ("perpMonth", "month", 24), ("perpAllTime", "allTime", 1e9)):
        pnl = [(int(t), float(v)) for t, v in rot_mod._period(portfolio, pk).get("pnlHistory") or []]
        av = [(int(t), float(v)) for t, v in rot_mod._period(portfolio, ak).get("accountValueHistory") or []]
        if len(pnl) > 1 and av and pnl[0][0] <= start + slack * rot_mod.HOUR_MS:
            return pnl, av
    return [], []


def value_at(xs: list, t: float) -> float:
    if t <= xs[0][0]:
        return xs[0][1]
    for (t0, v0), (t1, v1) in zip(xs, xs[1:]):
        if t <= t1:
            return v0 + (v1 - v0) * (t - t0) / (t1 - t0) if t1 > t0 else v1
    return xs[-1][1]


def board_return(portfolio, start: float, now_ms: int) -> float | None:
    """Trader'ın start'tan bu yana kendi getirisi (açık pozisyonlar dahil). Her aralığın kârı o aralıktaki bakiyeye bölünüp
    zincirlenir; böylece para yatırma ve çekme getiriyi bozmaz. start'ı kapsayan en sık kayıt kullanılır."""
    pnl, av = period_series(portfolio, start)
    if not pnl:
        return None
    at = value_at
    idx, seen = 1.0, False
    prev_t, prev_p = start, at(pnl, start)
    for t, v in [x for x in pnl if x[0] > start]:
        base = max(at(av, prev_t), at(av, t) - (v - prev_p))      # aralıkta para yatırıldıysa yatırılmış haliyle
        if base >= BOARD_MIN:
            idx *= 1 + max(-0.99, (v - prev_p) / base)
            seen = True
        prev_t, prev_p = t, v
    return round(idx - 1, 5) if seen else None


def long_series(portfolio):
    """Uzun dönem kayıtları seyrek olduğu için son 1 ayı sık kayıtlarla değiştirir; board_return'ün okuduğu biçimde döner."""
    get = lambda k, h: sorted((int(t), float(v)) for t, v in rot_mod._period(portfolio, k).get(h) or [])
    pnl, av = get("perpAllTime", "pnlHistory"), get("allTime", "accountValueHistory")
    mp, ma = get("perpMonth", "pnlHistory"), get("month", "accountValueHistory")
    if len(pnl) > 1 and len(mp) > 2 and len(ma) > 2 and pnl[0][0] < mp[0][0]:
        base = value_at(pnl, mp[0][0]) - mp[0][1]        # aylık kâr 0'dan başlar: uzun dönemin üstüne ekle
        pnl = [x for x in pnl if x[0] < mp[0][0]] + [(t, base + v) for t, v in mp]
        av = [x for x in av if x[0] < ma[0][0]] + ma
    return [["perpAllTime", {"pnlHistory": pnl}], ["allTime", {"accountValueHistory": av}]]


def net_return(portfolio, now_ms: int, days: int) -> float | None:
    """Son 'days' günün getirisi; para yatırma ve çekme ayıklanır (board_return). Geçmiş yetmiyorsa None."""
    pf = long_series(portfolio)
    pnl, start = pf[0][1]["pnlHistory"], now_ms - days * rot_mod.DAY_MS
    if len(pnl) < 2 or pnl[0][0] > start + 14 * rot_mod.DAY_MS:
        return None
    return board_return(pf, max(start, pnl[0][0]), now_ms)


FULL_DAYS = (3, 7, 30, 90)    # Sıralama2: listeye giriş gününe bakılmaz


def full_board(portfolio, now_ms: int) -> tuple[list, list]:
    """Sıralama2 için ([getiri], [dolar kâr/zarar]); hesap dönemin başında yoksa None. Dolar tutarı işlemlerden gelen
    kâr/zarardır (açık pozisyonlar dahil), para yatırma ve çekme içinde değildir."""
    r, u, long_ = [], [], long_series(portfolio)
    first = min((x[0] for x in long_[0][1]["pnlHistory"]), default=None)
    for d in FULL_DAYS:
        start = now_ms - d * rot_mod.DAY_MS
        if first is None or first > start + d * rot_mod.DAY_MS * 0.15:
            r.append(None)
            u.append(None)
            continue
        pf = long_ if d > 30 else portfolio
        pnl, _ = period_series(pf, start)
        r.append(board_return(pf, start, now_ms))
        u.append(round(pnl[-1][1] - value_at(pnl, start)) if pnl else None)
    return r, u


def refresh_board(state: dict, rot: dict, now_ms: int) -> None:
    """Sıralama verisi: her çalışmada birkaç trader; herkes yaklaşık saatte bir güncellenir. state["board"][adres] =
    {"t": ölçüm anı, "r": [3 gün, 1 hafta, 1 ay]}. Dönem, trader'ın listeye girdiği andan önce başlamaz.
    "f" ve "u": listeye girişten bağımsız getiri ve dolar kâr/zarar (Sıralama2: 3 gün, 1 hafta, 1 ay, 3 ay)."""
    board = state.setdefault("board", {})
    for a in [a for a in board if a not in state["roles"]]:
        del board[a]
    due = sorted((board[a]["t"] if "f" in board.get(a, {}) else 0, a) for a in actives(state))
    for t, a in due[:15 if due and not due[0][0] else 5]:
        if now_ms - t < 50 * 60_000 or budget_left(rot) < 200:
            break
        try:
            pf = fetch_portfolio(a)
            since = dt.datetime.fromisoformat(state["roles"][a]["since"]).timestamp() * 1000
            full, usd_ = full_board(pf, now_ms)
            board[a] = {"t": now_ms, "r": [board_return(pf, max(since, now_ms - d * 86_400_000), now_ms) for d in BOARD_DAYS],
                        "f": full, "u": usd_}
        except Exception as ex:
            print(f"[uyarı] {a[:8]} sıralama verisi alınamadı: {ex}", file=sys.stderr)
            break


# --- Paritesinde başarılı trader: bir paritede SKILL_MIN'den fazla işlem kapatıp SKILL_RATE'ten fazlasını kazanan
#     ve o paritede net kârda olanlar.
#     Bir işlem, pozisyonun sıfırdan açılıp tamamen kapanmasıdır (ya da yön değiştirmesi); masraf düşüldükten sonra kârdaysa
#     kazançtır. Hyperdash'teki "Performans > Varlık Performansı" tablosuyla aynı sayım; kaynak Hyperliquid'in resmi işlem
#     kayıtlarıdır (Hyperdash bazı işlemleri atlayabiliyor, bu yüzden sayılar biraz farklı olabilir).
SKILL_MIN, SKILL_RATE = 7, 0.80
SKILL_SHOW = 5                # sitede en az bu kadar işlemi olan pariteler görünür
SKILL_WEIGHT = 400            # bir çalışmada bu kadar API ağırlığı harcanınca kalan trader'lar sonraki çalışmaya kalır
SKILL_EVERY = 6 * 3_600_000   # her trader yaklaşık 6 saatte bir güncellenir


def skill_add(rec: dict, fills: list, base: dict, base_t: int) -> None:
    """Yeni işlem kayıtlarını rec'e ekler. rec: {"f": son kayıt ms, "o": {parite: [kâr, masraf]} süren işlemler,
    "c": {parite: [işlem, kazanç, net kâr]}}. base'deki sayılar base_t'ye kadar olan işlemleri zaten içerir."""
    open_, done = rec["o"], rec["c"]
    for x in sorted(fills, key=lambda x: x["time"]):
        rec["f"] = max(rec["f"], int(x["time"]))
        c = str(x.get("coin") or "")
        if not c or c[0] in "@#" or "/" in c:            # spot
            continue
        prev, sz = float(x["startPosition"]), float(x["sz"]) * (1 if x["side"] == "B" else -1)
        now = prev + sz
        tol = 1e-9 * max(1.0, abs(prev), abs(sz))
        z0, z1 = abs(prev) <= tol, abs(now) <= tol
        flip = not z0 and not z1 and (prev > 0) != (now > 0)

        def close():
            pnl, fee = open_.pop(c)
            if c in base and x["time"] <= base_t:
                return
            r = done.setdefault(c, [0, 0, 0])
            r[0] += 1
            r[1] += pnl - fee > 0
            r[2] = round(r[2] + pnl - fee)

        if z0:
            if c in open_:                               # kapanışı kayıtlarda olmayan işlem (kademeli emir)
                close()
            open_[c] = [0.0, 0.0]
        if c in open_:
            open_[c][0] += float(x.get("closedPnl") or 0)
            open_[c][1] += float(x.get("fee") or 0)
            if z1 or flip:
                close()
        if flip:
            open_[c] = [0.0, 0.0]


def skill_ok(r: list) -> bool:
    return r[0] > SKILL_MIN and r[1] / r[0] > SKILL_RATE and r[2] > 0


def skill_of(state: dict, a: str, coin: str) -> list | None:
    """Trader bu paritede başarılı sayılıyorsa [işlem, kazanç, net kâr]"""
    r = (((state.get("skill") or {}).get(a) or {}).get("c") or {}).get(coin)
    return r if r and skill_ok(r) else None


def skill_line(coin: str, r: list) -> str:
    return (f"🏅 {e(coin.split(':')[-1])} paritesinde başarılı trader: {r[0]} işlemde {r[1]} kazanç (%{round(r[1] / r[0] * 100)})")


def refresh_skill(state: dict, db: dict, now_ms: int, base: dict, fetch) -> list[str]:
    """İşlem performansını günceller, yeni "başarılı trader"lar için mesaj döner. İlk okumada Hyperliquid'in verdiği bütün
    geçmiş (en çok son 10.000 kayıt), sonra yalnızca yeni kayıtlar okunur. Geçmişi bundan uzun trader'ların eski sayıları
    base dosyasındadır: {"t": ms, "d": {adres: {parite: [işlem, kazanç, net kâr]}}}. fetch(adres, başlangıç ms) -> kayıtlar.
    Ayrıntı db'de (önbellek; silinirse baştan okunur), sitenin göreceği özet state["skill"] içindedir."""
    recs, pub, act = db.setdefault("skill", {}), state.setdefault("skill", {}), actives(state)
    for d in (recs, pub):
        for a in [a for a in d if a not in state["roles"]]:
            del d[a]
    start = WEIGHT["used"]                               # diğer okumaların payından ayrı sayılır; hız sınırını _throttle korur
    for a in sorted(act, key=lambda a: (recs.get(a) or {}).get("t", 0)):
        rec = recs.get(a)
        if rec and now_ms - rec["t"] < SKILL_EVERY:
            break
        if WEIGHT["used"] - start >= SKILL_WEIGHT:
            break
        b = base.get("d", {}).get(a) or {}
        if not rec:
            rec = recs[a] = {"t": 0, "f": 0, "o": {}, "c": {c: list(v) for c, v in b.items()}}
        try:
            for _ in range(12):                          # boş sayfa gelene kadar; Hyperliquid toplam 10.000 kayıt verir
                xs = fetch(a, rec["f"] + 1)
                if not xs:
                    rec["ok"] = 1
                    break
                end = max(x["time"] for x in xs)         # sayfanın sonundaki an bölünmüş olabilir: sonraki sayfaya bırak
                skill_add(rec, [x for x in xs if x["time"] < end] if len(xs) >= 100 and min(x["time"] for x in xs) < end else xs,
                          b, base.get("t", 0))
            rec["t"] = now_ms if rec.get("ok") else now_ms - SKILL_EVERY     # bitmediyse sonraki çalışmada sürer
        except Exception as ex:
            print(f"[uyarı] {a[:8]} işlem performansı alınamadı: {ex}", file=sys.stderr)
            rec["t"] = now_ms - SKILL_EVERY + 3_600_000   # bir saat sonra yeniden denenir
            break
        if rec.get("ok"):
            pub[a] = {"t": now_ms, "c": {c: r for c, r in sorted(rec["c"].items(), key=lambda kv: -kv[1][0]) if r[0] >= SKILL_SHOW}}
    # bildirim: herkes bir kez ölçülünce toplu liste, sonra yalnızca yeni başarılılar
    told = state.get("skill_told")
    if told is None and any(a not in recs for a in act):
        return []
    first, told = told is None, {a: v for a, v in (told or {}).items() if a in state["roles"]}
    new = []
    for a in act:
        for c, r in ((pub.get(a) or {}).get("c") or {}).items():
            if skill_ok(r) and c not in told.get(a, []):
                told.setdefault(a, []).append(c)
                new.append((a, c, r))
    state["skill_told"] = told
    if not new:
        return []
    row = lambda a, c, r: (f"• {link(a, label_of(state, a))} · <b>{e(c.split(':')[-1])}</b> · {r[0]} işlemde {r[1]} kazanç (%{round(r[1] / r[0] * 100)}) · "
                           f"net {usd(r[2], True)}")
    head = "🏅 <b>Paritesinde başarılı trader'lar</b>" if first else "🏅 <b>Yeni başarılı trader</b>"
    out = [f"{head}\nBir paritede {SKILL_MIN}'den fazla işlem yapıp %{SKILL_RATE * 100:.0f}'den fazlasını kazanan ve net kârda olanlar:\n"]
    for x in sorted(new, key=lambda x: (x[0], -x[2][0])):
        if len(out[-1]) > 3500:                          # Telegram sınırı 4096 karakter
            out.append(head + " (devamı)\n")
        out[-1] += "\n" + row(*x)
    return out


# --- Nadir ama isabetli trader (💎): son RARE_DAYS günde ayda ortalama en fazla RARE_MONTH pozisyon açan, kapattığı en az
#     RARE_MIN işlemin en az RARE_RATE'ini kazanan ve net kârda olanlar (bütün pariteler birlikte, masraf düşülmüş).
RARE_DAYS, RARE_MONTH, RARE_MIN, RARE_RATE = 90, 15, 5, 0.65
RARE_WEIGHT = 300             # bir çalışmada bu kadar API ağırlığı harcanınca kalanlar sonraki çalışmaya kalır
RARE_EVERY = 24 * 3_600_000   # her trader günde bir ölçülür


def rare_count(fills: list) -> tuple[int, int, int, float]:
    """(açılan, kapanan, kazanan, net kâr). 100 $'a hiç ulaşmayan kırıntılar sayılmaz. Dönemden önce açılıp dönemde kapananlar
    kapananlara girer, açılanlara girmez."""
    live, opened, closed, won, net = {}, 0, 0, 0, 0.0
    for x in sorted(fills, key=lambda x: x["time"]):
        c = str(x.get("coin") or "")
        if not c or c[0] in "@#" or "/" in c:                # spot
            continue
        prev, sz = float(x["startPosition"]), float(x["sz"]) * (1 if x["side"] == "B" else -1)
        now, usd_ = prev + sz, float(x.get("px") or 0)
        tol = 1e-9 * max(1.0, abs(prev), abs(sz))
        z0, z1 = abs(prev) <= tol, abs(now) <= tol
        flip = not z0 and not z1 and (prev > 0) != (now > 0)
        t = live.get(c)
        if z0 or t is None:                                  # [yeni mi, en büyük tutar, kâr]
            t = live[c] = [z0, abs(prev) * usd_, 0.0]
        t[2] += float(x.get("closedPnl") or 0) - float(x.get("fee") or 0)
        t[1] = max(t[1], (abs(prev) if flip else abs(now)) * usd_)
        if z1 or flip:
            del live[c]
            if t[1] >= 100:
                opened += t[0]
                closed += 1
                won += t[2] > 0
                net += t[2]
        if flip:
            live[c] = [True, abs(now) * usd_, 0.0]
    opened += sum(1 for t in live.values() if t[0] and t[1] >= 100)
    return opened, closed, won, net


def rare_ok(r: dict | None) -> bool:
    return bool(r) and r["d"] >= 30 and r["n"] >= RARE_MIN and r["w"] / r["n"] >= RARE_RATE and r["p"] > 0 and r["o"] * 30 / r["d"] <= RARE_MONTH


def rare_of(state: dict, a: str) -> dict | None:
    r = (state.get("rare") or {}).get(a)
    return r if rare_ok(r) else None


def rare_line(r: dict) -> str:
    return (f"💎 Nadir ama isabetli: son {'3 ayda' if r['d'] >= 85 else str(r['d']) + ' günde'} {r['n']} işlemde {r['w']} kazanç "
            f"(%{round(r['w'] / r['n'] * 100)}), ayda yaklaşık {max(1, round(r['o'] * 30 / r['d']))} poz açıyor")


def refresh_rare(state: dict, now_ms: int, fetch) -> None:
    """Ne kadar sık pozisyon açtığını ve isabetini ölçer: state["rare"] = {adres: {"t": ms, "d": gün, "o": açılan, "n": kapanan,
    "w": kazanan, "p": net kâr, "lo": son pozisyon açılışı ms (90 günde yoksa 0)}}. fetch(adres, başlangıç ms) -> kayıtlar (eskiden yeniye, sayfalı)."""
    out = state.setdefault("rare", {})
    for a in [a for a in out if a not in state["roles"]]:
        del out[a]
    begin = WEIGHT["used"]
    for a in sorted(actives(state), key=lambda a: (out.get(a) or {}).get("t", 0)):
        old = out.get(a)
        if old and now_ms - old["t"] < RARE_EVERY or WEIGHT["used"] - begin >= RARE_WEIGHT:
            break
        try:
            t0, xs, seen = now_ms - RARE_DAYS * 86_400_000, [], set()
            at = t0
            for pages in range(1, 14):
                page = fetch(a, at)
                fresh = [x for x in page if (k := (x["time"], x.get("tid"), x.get("oid"), x.get("coin"), x.get("startPosition"))) not in seen and not seen.add(k)]
                xs += fresh
                often = rare_count(xs)[0] > RARE_MONTH * RARE_DAYS / 30
                if not fresh or often:                       # bitti ya da zaten sık açıyor
                    break
                at = max(x["time"] for x in page)            # aynı andaki kayıtlar bölünmüş olabilir: tekrar okunur, yinelenen atılır
            else:
                raise RuntimeError("kayıtlar bitmedi")
            days = RARE_DAYS
            if len(xs) >= 9000 or pages > 5:                 # Hyperliquid yalnızca son 10.000 kaydı verir: gerçek dönem daha kısa olabilir
                days = min(days, (now_ms - min(x["time"] for x in xs)) / 86_400_000)
            hist = (state["metrics"].get(a) or {}).get("history_days")
            days = min(days, hist) if hist else days
            o, n, w, p = rare_count(xs)
            last = last_open(xs)
            if often:                                        # kayıtlar sona kadar okunmadı: son 2 haftaya ayrıca bakılır
                last = max(last, last_open(fetch(a, now_ms - HEALTH_IDLE * 86_400_000)))
            out[a] = {"t": now_ms, "d": round(days), "o": o, "n": n, "w": w, "p": round(p), "lo": last}
        except Exception as ex:
            print(f"[uyarı] {a[:8]} pozisyon sıklığı ölçülemedi: {ex}", file=sys.stderr)
            out[a] = {**(old or {"d": 0, "o": 0, "n": 0, "w": 0, "p": 0}), "t": now_ms - RARE_EVERY + 3_600_000}   # bir saat sonra yeniden
            break


# --- Liste sağlığı: haftada bir (pazartesi 09:00'dan sonra) "çıkarmayı düşün" listesi. Kimseyi kendiliğinden çıkarmaz.
#     Ölçütler: HEALTH_IDLE gündür pozisyon açmamış; açık zararı HEALTH_HOURS saattir bakiyesinin HEALTH_LOSS'undan büyük;
#     hesabında HEALTH_HOURS saattir HEALTH_EMPTY dolardan az var.
HEALTH_IDLE, HEALTH_LOSS, HEALTH_EMPTY, HEALTH_HOURS = 14, 0.10, 1_000, 24


def last_open(fills: list) -> int:
    """En son pozisyon açılışı (ms); yoksa 0."""
    return max((q["t0"] for xs in weekly_mod.trades(fills) for q in xs if q["t0"] is not None), default=0)


def open_loss(snap: dict) -> float:
    """Açık kâr/zararın bakiyeye oranı."""
    up = sum((q["value"] - abs(q["szi"]) * q["entry"]) * (1 if q["szi"] > 0 else -1)
             for q in (snap.get("positions") or {}).values() if q.get("szi") and q.get("entry"))
    return up / max(snap.get("equity") or 0, 1.0)


def track_health(state: dict, now_ms: int) -> None:
    """Her bakışta: derin zarar ve boş hesap ne zamandır sürüyor. state["health"] = {"deep": {adres: ms}, "low": {adres: ms}, "sent": tarih}"""
    h = state.setdefault("health", {"deep": {}, "low": {}, "sent": None})
    for a, snap in state["snapshots"].items():
        low, loss = (snap.get("equity") or 0) < HEALTH_EMPTY, open_loss(snap)
        for key, on in (("low", low), ("deep", not low and loss <= -(HEALTH_LOSS * 0.8 if a in h["deep"] else HEALTH_LOSS))):
            if on:
                h[key].setdefault(a, now_ms)
            else:
                h[key].pop(a, None)
    for key in ("deep", "low"):
        h[key] = {a: t for a, t in h[key].items() if a in state["roles"]}


def health_list(state: dict, now_ms: int) -> list:
    """[(adres, [nedenler])], en çok nedeni olan önce."""
    h, out = state.get("health") or {}, []
    seen = {}                                                # botun kendi gördüğü açılışlar, günlük ölçümden daha yeni olabilir
    for k, v in ((state.get("signals") or {}).get("pos") or {}).items():
        a = k.split("|", 1)[0]
        seen[a] = max(seen.get(a, 0), v[1] or 0)
    for a in actives(state):
        snap, why = state["snapshots"].get(a) or {}, []
        since = lambda key: (now_ms - (h.get(key) or {}).get(a, now_ms)) / 3_600_000
        if since("low") >= HEALTH_HOURS:
            why.append(f"hesabında yalnızca {usd(snap.get('equity') or 0)} kaldı")
        if since("deep") >= HEALTH_HOURS:
            d = since("deep") / 24
            why.append(f"{'1 günden uzun süredir' if d < 2 else f'{d:.0f} gündür'} derin zararda, şu an açık zararı bakiyesinin %{-open_loss(snap) * 100:.0f} kadarı")
        r = (state.get("rare") or {}).get(a) or {}
        if "lo" in r:
            last = max(r["lo"], seen.get(a, 0))
            idle = (now_ms - last) / 86_400_000
            if idle >= HEALTH_IDLE:
                why.append(f"{idle:.0f} gündür yeni pozisyon açmadı" if last else f"{max(r.get('d') or 0, HEALTH_IDLE)} gündür hiç pozisyon açmadı")
        if why:
            out.append((a, why, idle if "lo" in r else 0))
    return [(a, why) for a, why, i in sorted(out, key=lambda x: (-len(x[1]), -x[2]))]


def health_message(state: dict, now_ms: int, now: dt.datetime) -> str | None:
    h = state["health"]
    day = now.date().isoformat()
    if now.weekday() != 0 or now.hour < 9 or h.get("sent") == day:
        return None
    h["sent"] = day
    xs, n = health_list(state, now_ms), len(actives(state))
    if not xs:
        return f"🩺 <b>Haftalık liste kontrolü</b>\n{n} trader'ın hepsi iyi durumda, çıkarmanı önereceğim kimse yok."
    return "\n".join(["🩺 <b>Haftalık liste kontrolü</b>", f"{n} trader içinde çıkarmayı düşünebileceğin {len(xs)} kişi var:"]
                     + [f"• {link(a, label_of(state, a))} {e(', '.join(why))}" for a, why in xs[:25]]
                     + ["", "Kimse çıkarılmadı, karar senin. Ayrıntı için: /incele adres"])


def change_message(notes: list[str]) -> str:
    return "🔁 <b>Liste değişikliği</b>\n\n" + "\n\n".join(notes)


def status_text(state: dict, cfg: dict, mids: dict) -> str:
    """/durum: son çalışma ve süren sinyaller (site sürümü: cloudflare_worker.js statusText)"""
    al = {**CONSENSUS_DEFAULTS, **(cfg.get("consensus") or {})}
    lines = ["📡 <b>Bot durumu</b>", f"Son çalışma {(state.get('last_run') or '–')[11:16]} · {len(actives(state))} trader izleniyor", ""]
    xs = sorted(((state.get("signals") or {}).get("card") or {}).get("open") or [], key=lambda x: (-x["g"], -x["t"]))
    lines.append(f"<b>Süren sinyaller ({len(xs)})</b>" if xs else "Süren sinyal yok.")
    now_ms = int(time.time() * 1000)
    for x in xs[:20]:
        coin, sd = x["k"].rsplit("|", 1)
        ret = card_ret(x, mids[coin]) if mids.get(coin) else x["l"]
        lines.append(f"{'⭐' if x['g'] else '🎯'} <b>{e(coin.split(':')[-1])} {'LONG' if sd == 'L' else 'SHORT'}</b> · "
                     f"{ago_text(x['t'], now_ms).replace(' açtı', '')} · {pct(ret - al['card_cost'])}")
    if xs:
        lines.append("\n<i>Yüzdeler sinyal fiyatından bu yana; kaldıraçsız, masraf dahil.</i>")
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# Mesajlar
# --------------------------------------------------------------------------- #


def candidates_text(state: dict, limit: int = 15) -> str:
    c = state.get("candidates") or {}
    if not c or not (c.get("total") or c.get("last_finished_ms")):
        return "📚 Aday veritabanı henüz oluşturuluyor. İlk tam tarama yaklaşık 1 gün sürer."
    lines = ["📚 <b>Aday veritabanı</b>"]
    if c.get("last_finished_ms"):
        d = dt.datetime.fromtimestamp(c["last_finished_ms"] / 1000, IST)
        lines.append(f"Son tam tarama: {d:%d.%m %H:%M} · {c.get('n_ranked', 0)} uygun aday")
    if c.get("phase") == "scan":
        lines.append(f"Tarama sürüyor: {c['scanned']:,}/{c['total']:,} hesap")
    elif c.get("phase") == "deep":
        lines.append(f"Ayrıntılı inceleme sürüyor: {c['deep_done']}/{c['deep_total']} hesap")
    top = c.get("top") or []
    if not top:
        lines.append("Henüz sıralama yok (ilk tarama bitince oluşur).")
    for i, x in enumerate(top[:limit], 1):
        role = (state["roles"].get(x["a"]) or {}).get("role")
        tag = " · <b>listende</b>" if role else ""
        lines.append(f"{i}. {link(x['a'], x['a'][:6])}{tag}\n   {e(x.get('desc') or '')}")
    lines.append("\n<i>Bot kimseyi kendiliğinden eklemez; eklemek istediklerini sen seçersin.</i>")
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# Ana akış
# --------------------------------------------------------------------------- #


def run(cfg: dict, state: dict, tg: Telegram, db: dict | None = None, deadline: float | None = None) -> None:
    rot = cfg["_rot"]
    dexes = cfg.get("dexes", [""])
    now_ms = int(time.time() * 1000)
    first_run = not state["snapshots"]

    mids = fetch_mids(dexes)
    notes = sync_config(state, cfg)
    addrs = list(state["roles"])
    snaps = fetch_accounts(addrs, dexes)

    if first_run:
        tg.send(f"🤖 <b>Hyperliquid takip botu başladı</b>\n{len(addrs)} trader izleniyor. Şu an açık olan pozisyonlar bildirilmez; "
                "yalnızca bundan sonra açılanlar bildirilir.\n\nKomutlar: /durum · /adaylar · /incele")
        state["snapshots"] = snaps
        state["last_run"] = iso()
        return

    opened = set()                          # bu çalışmada yeni açılan / yön değiştiren pozisyonlar (ortak yön bildirimi)
    for a in addrs:
        old, new = state["snapshots"].get(a), snaps[a]
        if old is not None:                 # sonradan eklenen trader'ın ilk kaydı: sadece başlangıç
            opened |= {(a, c) for c, p in new["positions"].items()
                       if classify((old["positions"].get(c) or {}).get("szi") or 0.0, p["szi"]) in {"OPEN", "FLIP"}}
        state["snapshots"][a] = new
    try:
        for m in signal_alerts(state, cfg, mids, opened, now_ms):
            tg.send(m + "\n\n" + DISCLAIMER)
    except Exception as ex:                   # bildirim hatası takibi durdurmasın
        print(f"[uyarı] işlem bildirimleri hesaplanamadı: {ex}", file=sys.stderr)
    try:
        track_health(state, now_ms)
        m = health_message(state, now_ms, now_ist())
        if m:
            tg.send(m)
    except Exception as ex:
        print(f"[uyarı] liste kontrolü: {ex}", file=sys.stderr)
    refresh_board(state, rot, now_ms)         # trader sıralaması (site ve /siralama)
    refresh_metrics(state, rot, now_ms)       # sitedeki trader ölçümleri
    if notes:
        tg.send(change_message(notes))

    # Haftalık yeni trader taraması: yalnızca pazartesi listesi gönderir, listeye ekleme yapmaz
    if db is not None:
        def paged(a, t):
            _throttle(80)                     # dolu sayfa yaklaşık 120 ağırlık; post() bunun 40'ını sayıyor
            return fetch_fills_since(a, t)
        def candles(coin, t0, t1):
            _throttle(36)                     # 90 günlük saatlik mum yaklaşık 56 ağırlık; post() bunun 20'sini sayıyor
            return [(int(k["t"]), float(k["h"]), float(k["l"]), float(k["c"])) for k in
                    post({"type": "candleSnapshot", "req": {"coin": coin, "interval": "1h", "startTime": int(t0), "endTime": int(t1)}})]
        try:
            for m in refresh_skill(state, db, now_ms, load_json(SKILL_BASE_PATH, {}), paged):
                tg.send(m + "\n\n" + DISCLAIMER)
        except Exception as ex:               # ölçüm hatası takibi durdurmasın
            print(f"[uyarı] işlem performansı: {ex}", file=sys.stderr)
        try:
            refresh_rare(state, now_ms, paged)
        except Exception as ex:
            print(f"[uyarı] pozisyon sıklığı: {ex}", file=sys.stderr)
        wapi = type("Api", (), {})()
        wapi.candles = candles
        wapi.leaderboard, wapi.portfolio, wapi.fills, wapi.fills_since = fetch_leaderboard, fetch_portfolio, fetch_fills, paged
        wapi.account, wapi.mids = (lambda a: fetch_account(a, dexes)), (lambda: mids)
        try:
            for m in weekly_mod.step(state, db, cfg, wapi, now_ms, now_ist(), deadline or (time.time() + 170), (e, link, usd, pct)):
                tg.send(m)
        except Exception as ex:               # tarama hatası takibi durdurmasın
            print(f"[uyarı] haftalık tarama: {ex}", file=sys.stderr)

    # Komutlar (Cloudflare Worker kuruluysa komutlara o cevap verir)
    cmds, state["tg_offset"] = tg.commands(state["tg_offset"])
    for c in cmds:
        if c == "/durum":
            tg.send(status_text(state, cfg, mids) + "\n\n" + DISCLAIMER)
        elif c == "/adaylar":
            tg.send(candidates_text(state))
        elif c in {"/start", "/yardim", "/help"}:
            tg.send("Komutlar: /durum · /adaylar · /incele")

    state["last_run"] = iso()           # panel "son güncelleme" için


# Bir çalışmada kaçıncı saniyelerde bakılacağı. Çalışma 5 dakikada bir başladığı için iki bakış arası yaklaşık 100 saniye olur.
# Kayıt (commit) çalışmanın sonunda bir kez yapılır; bildirimler her bakışta hemen gider.
CHECKS = (0, 100, 200)
FAIL_WARN = 10                # art arda bu kadar başarısız bakışta (yaklaşık 15 dakika) Telegram'a haber verilir


def checks_for(event: str | None, last_run: str | None) -> tuple:
    """GitHub'ın kendi zamanlayıcısı yedektir: bot az önce çalıştıysa yalnızca bir kez bakar, gereksiz yere beklemez."""
    try:
        recent = now_ist() - dt.datetime.fromisoformat(last_run) < dt.timedelta(minutes=6)
    except (TypeError, ValueError):
        recent = False
    return CHECKS[:1] if event == "schedule" and recent else CHECKS


def check_once(cfg: dict, state: dict, tg, db: dict | None, deadline: float) -> None:
    """Bir bakış: pozisyonları okur, bildirimleri gönderir, durumu dosyaya yazar. Hata takibi durdurmaz."""
    WEIGHT["used"] = 0                                    # ölçümlerin sorgu payı her bakışta yeniden başlar
    try:
        run(cfg, state, tg, db, deadline)
        if state["fail_count"] >= FAIL_WARN:
            tg.send("✅ Hyperliquid bağlantısı yeniden kuruldu, takip sürüyor.")
        state["fail_count"] = 0
    except Exception as ex:
        state["fail_count"] = state.get("fail_count", 0) + 1
        print(f"[hata] {ex}", file=sys.stderr)
        if state["fail_count"] == FAIL_WARN:
            tg.send(f"⚠️ Bot yaklaşık 15 dakikadır veri okuyamıyor: {e(str(ex)[:200])}\nDenemeye devam ediyor.")
    finally:
        STATE_PATH.write_text(json.dumps(state, indent=1, ensure_ascii=False), encoding="utf-8")


def main() -> int:
    cfg = load_json(CONFIG_PATH, None)
    if not cfg:
        print("hl_traders.json bulunamadı veya bozuk.", file=sys.stderr)
        return 1
    cfg["_rot"] = rot_mod.merged_config(cfg)
    token, chat = os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat:
        print("TELEGRAM_BOT_TOKEN ve TELEGRAM_CHAT_ID gerekli.", file=sys.stderr)
        return 1

    started = time.time()
    tg = Telegram(token, chat)
    state = load_json(STATE_PATH, None) or init_state()
    migrate(state)
    db = scan_mod.load(DB_PATH) if scan_mod.merged(cfg["_rot"])["enabled"] or weekly_mod.merged(cfg)["enabled"] else None
    plan = checks_for(os.environ.get("GITHUB_EVENT_NAME"), state.get("last_run"))
    try:
        for i, at in enumerate(plan):
            late = time.time() - started
            if i and late > CHECKS[-1] + 30:              # önceki bakış uzadı: kalanı bir sonraki çalışma yapar
                break
            time.sleep(max(0.0, at - late))
            # haftalık tarama bir sonraki bakışa yer bırakır
            check_once(cfg, state, tg, db, started + (plan[i + 1] - 5 if i + 1 < len(plan) else at + 25 if len(plan) > 1 else 170))
    finally:
        if db is not None:
            try:
                scan_mod.save(DB_PATH, db)
            except Exception as ex:
                print(f"[uyarı] aday veritabanı kaydedilemedi: {ex}", file=sys.stderr)
    errors = getattr(tg, "errors", [])
    print(f"Telegram: {getattr(tg, 'sent', 0)} mesaj gönderildi, {len(errors)} hata. API ağırlığı: {WEIGHT['used']}")
    if errors:
        print("Telegram mesajları gönderilemedi. TELEGRAM_BOT_TOKEN ve TELEGRAM_CHAT_ID secret'larını kontrol et "
              "(token yenilendiyse GitHub'daki secret'ı da güncellemek gerekir).", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
