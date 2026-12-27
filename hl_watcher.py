#!/usr/bin/env python3
"""
Hyperliquid Trader Takip + Sanal Portföy + Otomatik Kadro Botu
--------------------------------------------------------------
GitHub Actions'ta birkaç dakikada bir çalışır. Hiç işlem açmaz, hiçbir cüzdana bağlanmaz.

- Trader'ların Hyperliquid pozisyonlarını okur (herkese açık API) ve hareketlerini Telegram'a bildirir.
- "Hyperdash Copytrade ile kopyalasaydın" sorusunu sanal bir portföyle hesaplar: her ana kopya
  trader'ına eşit pay, hesap oranında büyüklük, ücret + kayma, 10$ altı emirler atlanır,
  toplam kaldıraç max_leverage ile sınırlı.
- Kadroyu otomatik yönetir (hl_rotation.py):
    * Ana kopya: sanal portföyde kopyalanan trader'lar (sabit sayıda yer).
    * Gözlem: ana listeden çıkarılanlar ve yedekler; "gölge portföy" ile kopyalanmaya devam eder
      ama sonuçları ana portföye katılmaz. Düzelirlerse otomatik geri alınır.
    * Boş yer kalırsa Hyperliquid sıralama listesinden yeni aday bulunur.
  Çıkarılan trader'ın açık sanal pozisyonları o anki fiyattan kapatılır, sonucu portföyde kalır.
- Haftalık rapor: pazartesi 09:00 (İstanbul) sonrası ilk çalışma.
- Telegram komutları: /durum, /rapor, /gozlem

Simülasyondur; gerçek sonuçlar farklı olabilir. Yatırım tavsiyesi değildir.

Ortam değişkenleri: TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID
Dosyalar: hl_traders.json (ayarlar), hl_state.json (bot tarafından tutulur), hl_rotation.py (kurallar)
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
PATCH_PATH = HERE / "hl_patch.json"      # tek seferlik elle düzeltmeler (her biri kimliğiyle yalnızca bir kez uygulanır)
DB_PATH = HERE / "hl_db.json"          # aday veritabanı (GitHub Actions önbelleğinde tutulur)
API = "https://api.hyperliquid.xyz/info"
IST = dt.timezone(dt.timedelta(hours=3))
SIZE_TOL = 0.001          # %0,1'den küçük boyut değişimlerini yok say
DISCLAIMER = "<i>Simülasyondur, yatırım tavsiyesi değildir.</i>"
BENCH_NDX = "xyz:XYZ100"   # Nasdaq-100'ü izleyen Hyperliquid kontratı (karşılaştırma için)
BENCH_GOLD = "xyz:GOLD"    # altın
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


def qty(x: float) -> str:
    a = abs(x)
    return f"{a:,.0f}" if a >= 1000 else f"{a:,.2f}" if a >= 1 else f"{a:.4g}"


def side(s: float) -> str:
    return "LONG" if s > 0 else "SHORT"


def now_ist() -> dt.datetime:
    return dt.datetime.now(IST)


def iso(t: dt.datetime | None = None) -> str:
    return (t or now_ist()).isoformat(timespec="minutes")


def days_since(s: str | None) -> float:
    if not s:
        return 0.0
    return (now_ist() - dt.datetime.fromisoformat(s)).total_seconds() / 86400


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


def fetch_funding(dexes: list[str]) -> dict[str, float]:
    """Her varlığın anlık saatlik fonlama oranı (long pozisyon pozitif oranda öder)."""
    out = {}
    for dex in dexes:
        meta, ctxs = post({"type": "metaAndAssetCtxs", "dex": dex})
        for u, c in zip(meta.get("universe", []), ctxs):
            try:
                out[u["name"]] = float(c.get("funding") or 0)
            except (TypeError, ValueError, KeyError):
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


EV_TEXT = {"OPEN": "yeni pozisyon açtı", "CLOSE": "pozisyonu kapattı", "FLIP": "yön değiştirdi",
           "INCREASE": "pozisyonu büyüttü", "DECREASE": "pozisyonu küçülttü"}
EV_ICON = {"OPEN": "🆕", "CLOSE": "✅", "FLIP": "🔄", "INCREASE": "➕", "DECREASE": "➖"}


# --------------------------------------------------------------------------- #
# Sanal alt portföy
# --------------------------------------------------------------------------- #

def new_sub(capital: float) -> dict:
    return {"capital": capital, "realized": 0.0, "fees": 0.0, "trades": 0,
            "skipped": 0, "positions": {}, "followed": []}


def sub_equity(sub: dict, mids: dict) -> float:
    upnl = sum(p["sz"] * (mids.get(c, p["entry"]) - p["entry"]) for c, p in sub["positions"].items())
    return sub["capital"] + sub["realized"] - sub["fees"] - sub.get("funding", 0.0) + upnl


def accrue_funding(sub: dict, rates: dict, mids: dict, hours: float) -> float:
    """Açık sanal pozisyonlara geçen süre boyunca fonlama işler; ödenen tutarı döndürür (alınan negatif)."""
    paid = 0.0
    for c, p in sub["positions"].items():
        r = rates.get(c)
        if r:
            paid += p["sz"] * (mids.get(c) or p["entry"]) * r * hours
    sub["funding"] = sub.get("funding", 0.0) + paid
    return paid


def sub_return(sub: dict, mids: dict) -> float:
    return sub_equity(sub, mids) / sub["capital"] - 1 if sub["capital"] else 0.0


def sub_gross(sub: dict, mids: dict, exclude: str | None = None) -> float:
    return sum(abs(p["sz"]) * mids.get(c, p["entry"]) for c, p in sub["positions"].items() if c != exclude)


def paper_trade(sub: dict, coin: str, target_sz: float, mid: float, cfg: dict) -> tuple[str, dict]:
    """Alt portföyde coin pozisyonunu target_sz'ye getirir. ('ok'|'skip', bilgi) döndürür."""
    pos = sub["positions"].get(coin)
    cur = pos["sz"] if pos else 0.0
    delta = target_sz - cur
    if abs(delta) * mid < 1e-9:
        return "noop", {"reason": "pozisyon zaten hedefte"}
    if target_sz != 0 and abs(delta) * mid < cfg["min_order_usd"]:
        return "skip", {"reason": f"emir {usd(abs(delta) * mid)}; Hyperliquid asgarisi {cfg['min_order_usd']:g}$"}

    slip = cfg["slippage_pct"] / 100
    price = mid * (1 + slip) if delta > 0 else mid * (1 - slip)
    fee = abs(delta) * price * cfg["fee_pct"] / 100
    realized = 0.0

    if cur == 0:
        sub["positions"][coin] = {"sz": target_sz, "entry": price}
    elif target_sz == 0:
        realized = (price - pos["entry"]) * cur
        del sub["positions"][coin]
    elif (cur > 0) != (target_sz > 0):                      # yön değiştirme
        realized = (price - pos["entry"]) * cur
        sub["positions"][coin] = {"sz": target_sz, "entry": price}
    elif abs(target_sz) > abs(cur):                          # büyütme
        pos["entry"] = (cur * pos["entry"] + delta * price) / target_sz
        pos["sz"] = target_sz
    else:                                                    # küçültme
        realized = (price - pos["entry"]) * (cur - target_sz)
        pos["sz"] = target_sz

    sub["realized"] += realized
    sub["fees"] += fee
    sub["trades"] += 1
    return "ok", {"price": price, "fee": fee, "realized": realized, "delta": delta}


def trader_vwap(fills: list | None, coin: str, buy: bool) -> float | None:
    """Trader'ın bu varlıktaki gerçek işlemlerinin (aynı yönde) ortalama fiyatı."""
    num = den = 0.0
    for f in fills or []:
        if f.get("coin") != coin or (f.get("side") == "B") != buy:
            continue
        try:
            sz = float(f["sz"])
            num += float(f["px"]) * sz
            den += sz
        except (KeyError, TypeError, ValueError):
            continue
    return num / den if den > 0 else None


def record_delay(sub: dict, delta: float, mid: float, vwap: float) -> float:
    """Gecikme maliyeti: kopyanın girdiği fiyat (kayma hariç) ile trader'ın gerçek fiyatı arasındaki fark.
    Artı değer kopyanın daha kötü fiyattan işlem yaptığı anlamına gelir."""
    cost = (mid - vwap) * delta
    d = sub.setdefault("delay", {"cost": 0.0, "ntl": 0.0, "n": 0})
    d["cost"] += cost
    d["ntl"] += abs(delta) * vwap
    d["n"] += 1
    return cost


def close_all(sub: dict, mids: dict, cfg: dict) -> None:
    for coin, p in list(sub["positions"].items()):
        paper_trade(sub, coin, 0.0, mids.get(coin) or p["entry"], cfg)


def size_mult(m: dict | None, trader_snap: dict, cfg: dict) -> float:
    """Kopya büyüklüğü çarpanı. Sakin (düşük oynaklıklı) trader'ların kopyası büyütülür ki portföy yerinde
    saymasın: çarpan = hedef oynaklık / trader'ın 12 aylık oynaklığı, 1 ile size_max_mult arasında.
    Hiçbir zaman küçültülmez. Ayrıca büyütme, trader'ın kaldıracını size_lev_cap'in üstüne taşıyamaz.
    Geçmiş veri testi (7 dönem): hedef %40, en fazla 3x → 6 ay ortalama +%28,9 (1x: +%18,9), ortalama düşüş
    %6,5 (1x: %5,6), batan kopya yok."""
    tv = cfg.get("size_target_vol")
    vol = (m or {}).get("vol_12m")
    if not tv or not vol or vol <= 0:
        return 1.0
    k = min(max(tv / vol, 1.0), float(cfg.get("size_max_mult", 3.0)))
    eq = trader_snap.get("equity") or 0
    lev = sum(p["value"] for p in trader_snap.get("positions", {}).values()) / eq if eq > 0 else 0
    if lev > 0:
        k = min(k, max(1.0, float(cfg.get("size_lev_cap", 5.0)) / lev))
    return k


def equity_floor(state: dict, a: str, cfg: dict) -> float:
    """Pozisyon büyüklüğünde kullanılacak en düşük trader hesap değeri: listeye girdiği andaki değerin bir oranı.
    Trader hesabını geçici olarak boşaltınca (para çekme/aktarma) kopyanın orantısız büyümesini önler."""
    eq0 = (state["roles"].get(a) or {}).get("eq0") or 0.0
    return float(cfg.get("size_equity_floor", 0.5)) * eq0


def plan_target(sub: dict, coin: str, trader_snap: dict, mid: float, cfg: dict, mids: dict,
                mult: float = 1.0, eq_floor: float = 0.0) -> tuple[float, str | None]:
    """Trader'ın pozisyon/hesap oranını (büyüklük çarpanıyla) alt portföye uygular, kaldıraç sınırını uygular.
    Trader'ın hesap değeri eq_floor'un altındaysa oran eq_floor'a göre hesaplanır (kopya küçük kalır)."""
    eq_sub = sub_equity(sub, mids)
    p = trader_snap["positions"].get(coin)
    teq = max(trader_snap.get("equity") or 0.0, eq_floor or 0.0)
    if not p or teq <= 0 or eq_sub <= 0:
        return 0.0, None
    target_usd = (p["szi"] * mid / teq) * eq_sub * mult
    note = None
    room = max(0.0, cfg["max_leverage"] * eq_sub - sub_gross(sub, mids, exclude=coin))
    if abs(target_usd) > room:
        note = f"{cfg['max_leverage']:g}x toplam kaldıraç sınırı: {usd(abs(target_usd))} → {usd(room)}"
        target_usd = room if target_usd > 0 else -room
    if abs(target_usd) < float(cfg.get("dust_usd", 1.0)):
        return 0.0, note                  # kuruşluk pozisyon açılmaz; varsa tamamen kapatılır
    return target_usd / mid, note


def sweep_dust(state: dict, cfg: dict, mids: dict) -> int:
    """Değeri dust_usd'nin (varsayılan 1 $) altına düşmüş kopya pozisyonlarını sessizce kapatır (ana ve gölge)."""
    lim, n = float(cfg.get("dust_usd", 1.0)), 0
    for sub in list(state["subs"].values()) + list(state["shadow"].values()):
        for coin, p in list(sub["positions"].items()):
            mid = mids.get(coin)
            if mid and abs(p["sz"]) * mid < lim:
                if paper_trade(sub, coin, 0.0, mid, cfg)[0] == "ok":
                    n += 1
    return n


# --------------------------------------------------------------------------- #
# Durum
# --------------------------------------------------------------------------- #

def load_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def init_state(cfg: dict) -> dict:
    return {
        "version": 2,
        "started": iso(),
        "snapshots": {},
        "subs": {},          # ana kopya alt portföyleri
        "shadow": {},        # gözlem listesinin gölge portföyleri (toplama katılmaz)
        "roles": {},
        "closed_pnl": 0.0,   # ana listeden çıkarılanların kesinleşmiş kâr/zararı
        "closed": [],
        "metrics": {},
        "rotation": {"slots": None, "last_daily": None, "last_monthly": None, "changes": [],
                     "dropped": {}, "discovery": None, "last_discovery": None, "cap_sig": None},
        "watch_events": {},
        "history": [],
        "last_report": {"week": None, "equity": cfg["paper_capital_usd"]},
        "tg_offset": 0,
        "fail_count": 0,
    }


def migrate(state: dict, cfg: dict) -> None:
    """Eski sürümün durum dosyasını yeni yapıya taşır (mevcut sanal pozisyonlar korunur)."""
    old_version = state.get("version", 1)
    fresh = init_state(cfg)
    for k, v in fresh.items():
        if k != "version":
            state.setdefault(k, v)
    for k, v in fresh["rotation"].items():
        state["rotation"].setdefault(k, v)
    if old_version >= 2:
        return
    state["version"] = 2
    for t in cfg["traders"]:
        a = t["address"].lower()
        copy = t.get("copy", True)
        state["roles"][a] = {"role": "active" if copy else "bench", "label": t.get("label") or a[:8],
                             "source": "config", "since": state["started"], "pin": bool(t.get("pin")),
                             "cfg_copy": copy, "eq0": (state["snapshots"].get(a) or {}).get("equity")}
    for a in list(state["subs"]):
        if state["roles"].get(a, {}).get("role") != "active":
            del state["subs"][a]


def n_slots(cfg: dict, state: dict) -> int:
    return int(cfg["_rot"].get("slots") or state["rotation"]["slots"] or 1)


def per_slot(cfg: dict, state: dict) -> float:
    return cfg["paper_capital_usd"] / n_slots(cfg, state)


def actives(state: dict) -> list[str]:
    return [a for a, r in state["roles"].items() if r["role"] == "active"]


def benches(state: dict) -> list[str]:
    return [a for a, r in state["roles"].items() if r["role"] == "bench"]


def free_slots(cfg: dict, state: dict) -> int:
    return max(0, n_slots(cfg, state) - len(state["subs"]))


def total_capital(state: dict, cfg: dict) -> float:
    return sum(s["capital"] for s in state["subs"].values()) + free_slots(cfg, state) * per_slot(cfg, state)


def total_equity(state: dict, mids: dict, cfg: dict) -> float:
    """Ana portföy = ana kopya alt portföyleri + çıkarılanların sonucu + boş yerlerdeki nakit."""
    return (sum(sub_equity(s, mids) for s in state["subs"].values()) + state.get("closed_pnl", 0.0)
            + free_slots(cfg, state) * per_slot(cfg, state))


def max_drawdown(history: list, current: float) -> float:
    peak, mdd = 0.0, 0.0
    for v in [h[1] for h in history] + [current]:
        peak = max(peak, v)
        if peak > 0:
            mdd = max(mdd, 1 - v / peak)
    return mdd


ALERT_DEFAULTS = {"enabled": True, "dd_levels": [0.05, 0.10, 0.15], "day_loss": 0.03, "coin_share": 0.10}


def coin_exposure(state: dict, mids: dict) -> dict[str, float]:
    """Ana kopyadaki bütün alt portföylerin varlık bazında net pozisyonu ($, long artı)."""
    out: dict[str, float] = {}
    for sub in state["subs"].values():
        for c, p in sub["positions"].items():
            out[c] = out.get(c, 0.0) + p["sz"] * (mids.get(c) or p["entry"])
    return out


def portfolio_alerts(state: dict, cfg: dict, mids: dict, eq: float, now_ms: int) -> list[str]:
    """Portföy geneli uyarılar: zirveden düşüş, 24 saatlik kayıp, tek varlıkta yoğunlaşma.
    Yalnızca haber verir; hiçbir pozisyonu kapatmaz. Getiri, sermaye değişimlerinden arındırılmış
    zincirleme endeksle ölçülür (trader eklenip çıkarılması kazanç/kayıp sayılmaz)."""
    al = {**ALERT_DEFAULTS, **(cfg.get("alerts") or {})}
    if not al["enabled"]:
        return []
    cap = total_capital(state, cfg)
    st = state.setdefault("alerts", {})
    msgs = []
    if not st.get("prev_eq"):
        st.update({"idx": 1.0, "peak": 1.0, "prev_eq": eq, "prev_cap": cap, "dd_sent": 0.0, "hist": [[now_ms, 1.0]],
                   "day_sent_ms": 0, "conc": []})
        return []
    base = st["prev_eq"]
    if base > 0:
        st["idx"] *= (eq - (cap - st["prev_cap"])) / base
    st["prev_eq"], st["prev_cap"] = eq, cap
    idx = st["idx"]
    # 1) zirveden düşüş seviyeleri
    if idx >= st["peak"]:
        st["peak"], st["dd_sent"] = idx, 0.0
    dd = 1 - idx / st["peak"]
    hit = [lv for lv in al["dd_levels"] if dd >= lv and lv > st["dd_sent"]]
    if hit:
        st["dd_sent"] = max(hit)
        worst = sorted(state["subs"].items(), key=lambda kv: sub_return(kv[1], mids))[:3]
        msgs.append(f"🚨 <b>Portföy uyarısı:</b> zirveden {pct(-dd)} düşüş (eşik {pct(-max(hit))}).\n"
                    f"Portföy {usd(eq)}. En zayıf alt portföyler: "
                    + ", ".join(f"{e(label_of(state, a))} {pct(sub_return(sb, mids))}" for a, sb in worst)
                    + "\n<i>Bot pozisyon kapatmaz; yalnızca haber verir.</i>")
    # 2) son 24 saatteki kayıp
    st["hist"] = [h for h in st.get("hist", []) if h[0] >= now_ms - 26 * 3_600_000] + [[now_ms, idx]]
    old = [h for h in st["hist"] if h[0] <= now_ms - 23 * 3_600_000]
    if old:
        chg = idx / old[-1][1] - 1
        if chg <= -al["day_loss"] and now_ms - st.get("day_sent_ms", 0) > 12 * 3_600_000:
            st["day_sent_ms"] = now_ms
            msgs.append(f"⚠️ <b>Portföy son 24 saatte {pct(chg)}</b> (eşik {pct(-al['day_loss'])}). Portföy {usd(eq)}.")
    # 3) tek varlıkta yoğunlaşma (eşiği aşınca bir kez; eşiğin %80'inin altına inince sıfırlanır)
    exp = coin_exposure(state, mids)
    conc = set(st.get("conc", []))
    for c, v in exp.items():
        share = abs(v) / eq if eq > 0 else 0
        if share > al["coin_share"] and c not in conc:
            conc.add(c)
            n = sum(1 for sb in state["subs"].values() if c in sb["positions"])
            msgs.append(f"⚠️ <b>Yoğunlaşma:</b> {e(c)} net {side(v)} {usd(abs(v))}, portföyün {pct(share).lstrip('+')} "
                        f"(eşik {pct(al['coin_share']).lstrip('+')}, {n} trader).")
    st["conc"] = sorted(c for c in conc if abs(exp.get(c, 0.0)) / eq > al["coin_share"] * 0.8) if eq > 0 else []
    return msgs


CONSENSUS_DEFAULTS = {"enabled": True, "min_traders": 3, "cut_steps": [0.25, 0.50, 0.75], "single_dexes": ["xyz"], "min_usd": 100, "dust_usd": 10,
                      "grow_step": 0.50, "strong_ratio": 2, "strong_share": 0.05, "high_lev": 10,
                      "size_balance": 10000, "size_cap": 0.15, "size_lev": 3, "size_min": 0.02, "size_big": 0.10, "card_cost": 0.0029, "card_keep": 500}


def ago_text(ms: float | None, now_ms: int) -> str:
    if not ms:
        return "daha önce açmıştı"
    m = max(0, now_ms - ms) / 60_000
    if m < 10:
        return "şimdi açtı"
    return f"{m:.0f} dk önce açtı" if m < 90 else f"{m / 60:.0f} sa önce açtı" if m < 2880 else f"{m / 1440:.0f} gün önce açtı"


# --- Sinyal karnesi: her ortak yön sinyaline sanal olarak girilir, o yönde min_traders'tan az kişi kalınca çıkılır.
#     Güçlü ve zayıf sinyaller ayrı tutulur; aynı varlık ve yönde her türden aynı anda tek kayıt açık olur.
#     Kayıt: k varlık|yön, g 1 güçlü / 0 zayıf, t giriş ms, p giriş fiyatı, h o andaki trader'lar, m en kötü an,
#     l son getiri, d 1 günlük getiri, r sonuç, e çıkış ms. Getiriler brüt; masraf raporda düşülür (fonlama hariç).

def money(x: float, sign: bool = False) -> str:
    """Boyut hesabı için kuruşsuz tutar: 10.000 $"""
    return ("+" if sign and x > 0 else "−" if x < 0 else "") + f"{abs(x):,.0f}".replace(",", ".") + " $"


def card_open(st: dict, gk: str, strong: bool, mid: float | None, holders: list, now_ms: int, size: tuple | None = None) -> None:
    book = st.setdefault("card", {"open": [], "hist": [], "week": None})
    if mid and not any(x["k"] == gk and x["g"] == int(strong) for x in book["open"]):
        book["open"].append({"k": gk, "g": int(strong), "t": now_ms, "p": mid, "h": [a[:8] for a in holders], "m": 0.0, "l": 0.0,
                             **({"z": round(size[0], 4), "v": size[1]} if size else {})})   # z: pozisyon / bakiye, v: kaldıraç


def card_cash(x: dict, ret: float, al: dict) -> float | None:
    """Botun boyut hesabıyla girilseydi size_balance dolarlık bakiyedeki sonuç. Yolda silindiyse teminatın tamamı kayıp."""
    if not x.get("z"):
        return None
    if x["v"] > 1 and min(x["m"], ret) <= -(1 / x["v"] - 0.02):
        return -al["size_balance"] * x["z"] / x["v"]
    return al["size_balance"] * x["z"] * (ret - al["card_cost"])


def card_ret(x: dict, mid: float) -> float:
    return (mid / x["p"] - 1) * (1 if x["k"].endswith("|L") else -1)


def card_result(st: dict, gk: str, mid: float | None, al: dict) -> str:
    xs = [x for x in (st.get("card") or {}).get("open", []) if x["k"] == gk]
    if not xs or not mid:
        return ""
    return ", ".join(f"{'güçlü' if x['g'] else 'zayıf'} sinyalde {pct(card_ret(x, mid) - al['card_cost'])}" for x in sorted(xs, key=lambda x: -x["g"])) \
        + " (masraf dahil, kaldıraçsız)" + "".join(f"\n{money(al['size_balance'])} bakiyede boyut hesabıyla: {money(c, True)}"
                                                   for c in [card_cash(x, card_ret(x, mid), al) for x in sorted(xs, key=lambda x: -x["g"])][:1] if c is not None)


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
        if len(groups.get((coin, sd), [])) < al["min_traders"]:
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


def card_text(state: dict, cfg: dict, now_ms: int) -> str | None:
    """Pazartesi raporu: güçlü ve zayıf sinyallerin sanal sonucu ve trader'ların katkısı."""
    al = {**CONSENSUS_DEFAULTS, **(cfg.get("consensus") or {})}
    book = (state.get("signals") or {}).get("card")
    if not book or not (book["open"] or book["hist"]):
        return None
    cost = al["card_cost"]
    avg = lambda v: sum(v) / len(v)
    lines = ["📒 <b>Sinyal karnesi</b>", "Her sinyale kaldıraçsız girilip sinyal bitince çıkılsaydı (masraf dahil, fonlama hariç):"]
    for g, ad in ((1, "⭐ Güçlü"), (0, "🎯 Zayıf")):
        h = [x for x in book["hist"] if x["g"] == g]
        o = [x for x in book["open"] if x["g"] == g]
        lines.append(f"\n<b>{ad}</b>: {len(h)} biten, {len(o)} süren sinyal")
        if h:
            r = [x["r"] - cost for x in h]
            wk = [x["r"] - cost for x in h if x["e"] >= now_ms - 7 * 86_400_000]
            lines.append(f"• Kazandıran %{100 * sum(v > 0 for v in r) / len(r):.0f} · ortalama {pct(avg(r))} · "
                         f"her birine 100$ ile girilse {usd(100 * sum(r), True)}")
            if wk and len(wk) < len(r):
                lines.append(f"• Son 7 gün: {len(wk)} sinyal, ortalama {pct(avg(wk))}")
            lines.append(f"• En iyi {pct(max(r))} · en kötü {pct(min(r))} · bitmeden %10'dan fazla terse giden: "
                         f"{sum(x['m'] <= -0.10 for x in h)}")
        d = [x["d"] - cost for x in h + o if x.get("d") is not None]
        if d:
            lines.append(f"• 1 gün tutulsaydı: {len(d)} sinyal, ortalama {pct(avg(d))}")
        z = [c for c in (card_cash(x, x["r"], al) for x in h) if c is not None]
        if z:
            lines.append(f"• Boyut hesabıyla girilseydi ({money(al['size_balance'])} bakiye): {len(z)} sinyal, toplam {money(sum(z), True)}, "
                         f"en kötüsü {money(min(z), True)}")
        if o:
            lines.append(f"• Sürenler şu an ortalama {pct(avg([x['l'] - cost for x in o]))}")
    by = {}
    for x in book["hist"]:
        for a in x["h"]:
            by.setdefault(a, []).append(x["r"] - cost)
    rank = sorted(((avg(v), len(v), a) for a, v in by.items() if len(v) >= 5), reverse=True)
    if len(rank) >= 6:
        f = lambda z: ", ".join(f"{e(a[:6])} {pct(m)} ({n})" for m, n, a in z)
        lines.append(f"\n<b>Trader'lar</b> (içinde oldukları sinyallerin ortalaması, sayısı)\n• En iyi: {f(rank[:4])}\n• En zayıf: {f(rank[::-1][:4])}")
    n = sum(x["g"] for x in book["hist"])
    if n < 50:
        lines.append(f"\nGüvenilir bir karar için en az 50 biten güçlü sinyal gerekir; şu an {n}.")
    return "\n".join(lines)


def signal_alerts(state: dict, cfg: dict, mids: dict, opened: set, now_ms: int) -> list[str]:
    """Telegram'a giden işlem bildirimleri. Yalnızca aktif listedekilerin kendi hesaplarındaki pozisyonlara bakılır.
    1) Her açılış: bir trader pozisyon açtığında (ya da yön değiştirdiğinde) kaç kişi olduğuna bakılmadan bildirim gider.
    2) Yüksek ihtimalli poz: açılış anında aynı varlıkta aynı yönde en az min_traders kişi varsa bildirim bu başlıkla gider;
       4., 5. ... kişi açtıkça yinelenir. Açılışların aynı anda olması gerekmez. Aynı açılış için ayrıca tekil bildirim gitmez.
    3) Takip: yalnızca bildirimi gitmiş YENİ pozisyonlar (told) büyütülür, küçültülür ya da kapatılırsa bildirim gider. Bu kural
       başlamadan (since) önce açılmış pozisyonlar ve listeye sonradan eklenen trader'ların o anki pozisyonları "eski"dir:
       ortak yön sayımına girerler ama kendi hareketleri bildirilmez. Küçültme en büyük boyuta göre cut_steps basamaklarında
       (%25, %50, %75), büyütme son bildirilen boyuta göre her grow_step (%50) artışta bir kez yazılır.
    4) Güçlü sinyal (⭐): o yöndekiler ters yöndekilerin en az strong_ratio katı VE yeni açanın pozisyonu hesap değerinin en az
       strong_share'i. Bölünmüş durumlar uyarı, high_lev ve üstü kaldıraçlar not olarak yazılır.
       Boyut hesabı (size_of): yalnızca yüksek ihtimalli ve bölünmemiş durumlarda, o yöndeki trader'ların "pozisyon / hesap değeri"
       ortancasından (en çok size_cap), size_balance dolarlık bakiye için. Ortanca size_min'in altındaysa rakam verilmez.
    5) Bildirimi gitmiş bir sinyalde o yönde min_traders'tan az kişi kalınca "sinyal bitti" bildirimi gider. Sinyal karnesi: card_* fonksiyonları.
    Kırıntılar sayılmaz: yeni pozisyon min_usd'ye ulaşınca "açıldı", dust_usd'nin altına inince "kapandı" sayılır.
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

    cur, pos, groups, drops, small = {}, {}, {}, {}, set()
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
    # kapanan, yön değiştiren ve küçülenler
    for k, (sd, t, peak, entry, step, size) in st["pos"].items():
        a, coin = k.split("|", 1)
        if a not in roster:
            continue
        c = cur.get(k)
        if c is None or c[0] != sd:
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
        groups.setdefault((coin, sd), []).append((a, p, pos[k][1]))
    st["pos"] = pos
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

    def row(a, p, t, new):
        return f"{'🆕' if new else '•'} {link(a, label_of(state, a))} · {ago_text(t, now_ms)}\n   {terms(a, p)}"

    mid_of = lambda v: (sorted(v)[(len(v) - 1) // 2] + sorted(v)[len(v) // 2]) / 2

    def shares(g):
        """[(pozisyon / hesap değeri, adres)] büyükten küçüğe"""
        eq = lambda a: (state["snapshots"].get(a) or {}).get("equity") or 0
        return sorted(((p["value"] / eq(a), a) for a, p, _ in g if eq(a) > 0), reverse=True)

    def size_of(g):
        """(pozisyon / bakiye, kaldıraç) ya da trader'lar çok küçük girmişse None"""
        ex = [x for x, _ in shares(g)]
        if not ex or mid_of(ex) < al["size_min"]:
            return None
        return min(mid_of(ex), al["size_cap"]), max(1, min(al["size_lev"], int(mid_of([p.get("lev") or 1 for _, p, _ in g]))))

    def size_text(g, size):
        bal, ex = al["size_balance"], shares(g)
        if size:
            z, lev = size
            out = [f"📐 <b>{money(bal)} bakiye için hesap</b>",
                   f"   Teminat <b>{money(bal * z / lev)}</b> · kaldıraç <b>en fazla {lev}x</b> · pozisyon {money(bal * z)}",
                   f"   %10 terse giderse kayıp: <b>{money(bal * z * 0.10)}</b>"]
        else:
            out = [f"📐 <b>Boyut hesabı yok:</b> trader'ların çoğu bakiyesinin %{al['size_min'] * 100:g}'sinden azıyla girmiş."]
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
        t = (f"Hayır, fiyat yeni açanın girişine yakın" if abs(x) < 1 else f"Hayır, fiyat yeni açanın girişinden %{-x:.1f} daha iyi" if x < 0
             else f"{'Biraz' if x < 3 else 'Evet'}, fiyat yeni açanın girişinden %{x:.1f} ilerlemiş")
        if o:
            y = mid_of(o)
            t += ". Önceden açanlar " + ("girişlerine yakın" if abs(y) < 1 else f"yaklaşık %{abs(y):.1f} {'kârda' if y > 0 else 'zararda'}")
        return f"⏱ <b>Geç mi kaldın?</b> {t}."

    msgs = []
    live = st.setdefault("live", {k: 1 for k in st["groups"] if len(groups.get(tuple(k.rsplit("|", 1)), [])) >= al["min_traders"]})
    ended = {k for k in live if len(groups.get(tuple(k.rsplit("|", 1)), [])) < al["min_traders"]}
    for k in ended:
        del live[k]

    def end_text(gk):
        coin, sd = gk.rsplit("|", 1)
        n = len(groups.get((coin, sd), []))
        res = card_result(st, gk, mids.get(coin), al)
        return (f"🏁 <b>Sinyal bitti: {name(coin)} {yon(sd)}</b> · bu yönde {n} trader kaldı"
                + (f"\nSinyal fiyatından bu yana: {res}" if res else ""))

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
        msgs.append("\n".join(lines))
    msgs += [end_text(gk) for gk in sorted(ended)]      # ör. listeden trader çıkarılınca
    # grup üyeliği: pozisyonu kalmayanlar düşer
    for gk in list(st["groups"]):
        coin, sd = gk.rsplit("|", 1)
        hold = {a for a, _, _ in groups.get((coin, sd), [])}
        st["groups"][gk] = [a for a in st["groups"][gk] if a in hold]
        if not st["groups"][gk]:
            del st["groups"][gk]
    # B) açılışlar
    for (coin, sd), g in sorted(groups.items(), key=lambda x: (len(x[1]) < al["min_traders"], x[0])):   # önce yüksek ihtimalliler
        new = [a for a, _, _ in g if (a, coin) in opened]
        n = len(g)
        if not new:
            continue
        joint = n >= al["min_traders"]
        other = len(groups.get((coin, "S" if sd == "L" else "L"), []))
        share = max(p["value"] / max((state["snapshots"].get(a) or {}).get("equity") or 0, 1e-9) for a, p, _ in g if a in new)
        split = joint and n < al["strong_ratio"] * other
        strong = joint and not split and share >= al["strong_share"]
        if joint:
            gk = f"{coin}|{sd}"
            st["groups"][gk] = [a for a, _, _ in g]
            live[gk] = 1
            size = None if split else size_of(g)
            card_open(st, gk, strong, mids.get(coin), [a for a, _, _ in g], now_ms, size)
            lines = [f"⭐ <b>YÜKSEK İHTİMALLİ POZ (güçlü sinyal): {n} trader {name(coin)} {yon(sd)}</b>" if strong else
                     f"🎯 <b>YÜKSEK İHTİMALLİ POZ: {n} trader {name(coin)} {yon(sd)}</b>"]
        else:
            lines = [f"🏛 <b>Kripto dışı: {name(coin)} {yon(sd)}</b>" if single(coin) else f"🆕 <b>Yeni pozisyon: {name(coin)} {yon(sd)}</b>"]
        for a, _, _ in g:
            if joint or a in new:
                follow(a, coin)
        rows = [row(a, p, t, a in new) for a, p, t in sorted(g, key=lambda x: (x[0] not in new, -(x[2] or 0)))]
        if not joint:
            lines += rows
        lines.append((f"Şu anki fiyat {px(mids.get(coin))} · " if mids.get(coin) else "")
                     + (f"ters yönde {other} trader var" if other else "ters yönde kimse yok"))
        if split:
            lines.append(f"🚧 <b>UYARI: trader'lar bölünmüş</b> ({n} {yon(sd)}, {other} {yon('S' if sd == 'L' else 'L')}). "
                         "Geçmiş testte bu tür sinyaller kazandırmadı.")
        elif joint and not strong:
            lines.append(f"Zayıf sinyal: yeni açanın pozisyonu bakiyesine göre küçük (%{share * 100:.1f}).")
        if joint:
            lines.append("📐 <b>Boyut hesabı yok:</b> trader'lar bölünmüş." if split else size_text(g, size))
            lines += [x for x in (late_text(coin, sd, g, new),) if x] + ["", "<b>Trader'lar</b>"] + rows
        high = sorted(((p.get("lev") or 1, a) for a, p, _ in g if (p.get("lev") or 1) >= al["high_lev"]), reverse=True)
        if high:
            lines.append("📌 Not: yüksek kaldıraç: " + ", ".join(f"{e(a[:6])} {lv:g}x" for lv, a in high)
                         + f". {high[0][0]:g}x ile girersen fiyatın yaklaşık %{100 / high[0][0]:.0f} terse gitmesi pozisyonunu siler.")
        msgs.append("\n".join(lines))
    # C) ilk çalışma: zaten en az min_traders kişinin olduğu durumlar takibe alınır ve ayrıntılı özet gönderilir
    if first or overview:
        have = sorted(((len(g), coin, sd, g) for (coin, sd), g in groups.items() if len(g) >= al["min_traders"]),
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


def label_of(state: dict, a: str) -> str:
    return (state["roles"].get(a) or {}).get("label") or a[:8]


# --------------------------------------------------------------------------- #
# Kadro değişiklikleri
# --------------------------------------------------------------------------- #

def demote(state: dict, a: str, reason: str, kind: str, mids: dict, cfg: dict, snaps: dict) -> str:
    """Ana kopyadan gözleme: sanal pozisyonlar kapatılır, sonuç portföyde kalır."""
    r = state["roles"][a]
    sub = state["subs"].pop(a)
    close_all(sub, mids, cfg)
    final = sub_equity(sub, mids)
    pnl = final - sub["capital"]
    state["closed_pnl"] = round(state.get("closed_pnl", 0.0) + pnl, 6)
    state["closed"] = (state["closed"] + [{"a": a, "label": r["label"], "pnl": round(pnl, 2),
                                           "ret": round(final / sub["capital"] - 1, 4), "from": r["since"],
                                           "to": iso(), "why": reason}])[-50:]
    r.update(role="bench", since=iso(), eq0=(snaps.get(a) or {}).get("equity"))
    state["shadow"][a] = new_sub(per_slot(cfg, state))
    state["rotation"]["changes"].append([iso(), kind, a, r["label"]])
    state["rotation"]["changes"] = state["rotation"]["changes"][-200:]
    return (f"⬇️ {link(a, r['label'])} ana kopyadan <b>gözleme</b> alındı\n"
            f"   Neden: {e(reason)}\n"
            f"   Kopya sonucu: {usd(sub['capital'])} → {usd(final)} ({pct(final / sub['capital'] - 1)}); "
            f"pozisyonlar kapatıldı, sonuç portföyde kaldı")


def promote(state: dict, a: str, reason: str, kind: str, cfg: dict, snaps: dict) -> str:
    r = state["roles"][a]
    state["shadow"].pop(a, None)
    state["subs"][a] = new_sub(per_slot(cfg, state))
    r.update(role="active", since=iso(), eq0=(snaps.get(a) or {}).get("equity") or r.get("eq0"))
    state["rotation"]["changes"].append([iso(), kind, a, r["label"]])
    return (f"⬆️ {link(a, r['label'])} <b>ana kopyaya</b> alındı ({usd(per_slot(cfg, state))})\n"
            f"   Neden: {e(reason)}\n   Mevcut pozisyonları kopyalanmaz; yeni hareketleri kopyalanır")


def remove_trader(state: dict, a: str, reason: str, mids: dict, cfg: dict, snaps: dict) -> str:
    r = state["roles"].get(a) or {}
    line = ""
    if a in state["subs"]:
        line = demote(state, a, reason, "remove", mids, cfg, snaps) + "\n"
    state["roles"].pop(a, None)
    state["shadow"].pop(a, None)
    state["snapshots"].pop(a, None)
    state["metrics"].pop(a, None)
    state["rotation"]["dropped"][a] = iso()
    return line + f"🗑 {e(r.get('label', a[:8]))} listeden tamamen çıkarıldı ({e(reason)})"


def changes_this_month(state: dict, kinds: set) -> int:
    m = now_ist().strftime("%Y-%m")
    return sum(1 for c in state["rotation"]["changes"] if c[0][:7] == m and c[1] in kinds)


def add_role(state: dict, a: str, label: str, role: str, source: str, cfg: dict, snaps: dict,
             pin: bool = False, cfg_copy: bool = True) -> None:
    state["roles"][a] = {"role": role, "label": label, "source": source, "since": iso(), "pin": pin,
                         "cfg_copy": cfg_copy, "eq0": (snaps.get(a) or {}).get("equity")}
    if role == "active":
        state["subs"].setdefault(a, new_sub(per_slot(cfg, state)))
    else:
        state["shadow"].setdefault(a, new_sub(per_slot(cfg, state)))
    state["rotation"]["dropped"].pop(a, None)


def _apply_simple_patch(state: dict, cfg: dict, p: dict) -> str | None:
    """activate: gözlemdeki trader'ı sıfırdan ana kopyaya alır (boş yer ve ayarda copy: true gerekir).
    reset_shadow: gölge kopyayı sıfırlar (hatalı büyüklükle açılmış pozisyonlar silinir; sonuç hiçbir yere yazılmaz).
    Koşul sağlanmazsa None döner (bekler)."""
    a = str(p.get("address", "")).lower()
    r = state["roles"].get(a)
    t = next((x for x in cfg["traders"] if x["address"].lower() == a), None)
    if r is None:
        return ""
    if p["type"] == "activate":
        if r["role"] == "active":
            return ""
        if t is None or not t.get("copy", True) or free_slots(cfg, state) <= 0:
            print(f"[bilgi] düzeltme {p['id']} bekliyor: boş yer yok ya da ayarda copy: false", file=sys.stderr)
            return None
        return promote(state, a, p.get("reason") or "elle ana kopyaya alındı", "manual_up", cfg, state["snapshots"])
    if r["role"] == "bench" and a in state["shadow"]:
        state["shadow"][a] = new_sub(state["shadow"][a].get("capital") or per_slot(cfg, state))
        r["since"] = iso()
        r["eq0"] = (state["snapshots"].get(a) or {}).get("equity") or r.get("eq0")
        return (f"🔄 {link(a, r['label'])} gölge kopyası sıfırlandı"
                + (f" ({e(p['reason'])})" if p.get("reason") else ""))
    return ""


def _keep_only(state: dict, cfg: dict, mids: dict, p: dict) -> str | None:
    """keep_only: kadroyu yalnızca verilen adreslere indirir (otomatik bulunanlar ve gözlem listesi dahil gerisi silinir).
    Kalanların süren kopyalarına dokunulmaz; gözlemde olanlar ana kopyaya alınır, listede olmayanları hemen ardından
    sync_config ekler. Ayar dosyasındaki trader listesi aynı adreslerden oluşmadıkça bekler (None döner)."""
    keep = {str(a).lower() for a in p.get("addresses") or []}
    if not keep or {t["address"].lower() for t in cfg["traders"]} != keep:
        print(f"[bilgi] düzeltme {p['id']} bekliyor: ayar dosyasındaki liste farklı", file=sys.stderr)
        return None
    reason, before = p.get("reason") or "kadro yenilendi", state.get("closed_pnl", 0.0)
    gone, n_act = [a for a in state["roles"] if a not in keep], 0
    for a in gone:
        n_act += state["roles"][a]["role"] == "active"
        remove_trader(state, a, reason, mids, cfg, state["snapshots"])
    n_up = 0
    for a in keep:
        r = state["roles"].get(a)
        if r and r["role"] == "bench" and free_slots(cfg, state) > 0:
            promote(state, a, reason, "manual_up", cfg, state["snapshots"])
            r["cfg_copy"] = True
            n_up += 1
    state["rotation"]["discovery"] = None          # yarım kalmış aday araması varsa iptal
    return (f"🔁 <b>Kadro yenilendi</b>: {len(keep)} trader kaldı/eklendi, {n_act} aktif ve {len(gone) - n_act} gözlem "
            f"hesabı çıkarıldı\n   {n_up} trader gözlemden ana kopyaya alındı. Çıkarılan aktif kopyaların kapanış sonucu "
            f"{usd(state.get('closed_pnl', 0.0) - before, True)}; portföyde kaldı")


def apply_patches(state: dict, cfg: dict, mids: dict, patches: list | None = None) -> list[str]:
    """hl_patch.json'daki tek seferlik düzeltmeleri uygular (uygulananların kimliği state["patches"] içinde tutulur).

    undo_demote: bir trader'ın ana kopyadan çıkarılmasını geri alır; kopya, hiç çıkarılmamış gibi devam eder.
      - "carry": çıkarıldığı anda açık olan pozisyonların, kapatılmasaydı üreteceği sonuç (botun kendi kayıtları ve
        işlem kodlarıyla yeniden hesaplanmış kâr/zarar, komisyon, fonlama, işlem sayısı).
      - Çıkarıldıktan sonra açılan pozisyonlar gözlem listesindeki gölge kopyadan alınır; "scale", o sırada ana
        kopyanın özkaynağının gölge kopyaya oranıdır (pozisyon büyüklüğü özkaynakla orantılı).
      - Çıkarma kaydı ("closed") ve portföye yazılan sonucu geri alınır.
    Ayar dosyasında trader "copy": true olmadıkça uygulanmaz (yoksa bir sonraki adımda yeniden çıkarılırdı)."""
    if patches is None:
        patches = (load_json(PATCH_PATH, {}) or {}).get("patches") or []
    done = state.setdefault("patches", [])
    notes = []
    for p in patches:
        pid = p.get("id")
        if not pid or pid in done:
            continue
        if p.get("type") == "keep_only":
            n = _keep_only(state, cfg, mids, p)
            if n is None:
                continue
            done.append(pid)
            notes.append(n)
            continue
        if p.get("type") in ("activate", "reset_shadow"):
            n = _apply_simple_patch(state, cfg, p)
            if n is None:
                continue                      # koşul henüz sağlanmadı, sonraki çalışmada yeniden denenir
            done.append(pid)
            notes += [n] if n else []
            continue
        if p.get("type") != "undo_demote":
            continue
        a = str(p.get("address", "")).lower()
        r = state["roles"].get(a)
        t = next((x for x in cfg["traders"] if x["address"].lower() == a), None)
        if r is None or t is None or not t.get("copy", True):
            print(f"[bilgi] düzeltme {pid} bekliyor: ayar dosyasında trader yok ya da copy: false", file=sys.stderr)
            continue
        carry = p.get("carry") or {}
        scale = float(p.get("scale") or 1.0)
        if r["role"] == "bench" and a in state["shadow"]:
            sh = state["shadow"].pop(a)
        elif r["role"] == "active" and not state["subs"].get(a, {}).get("trades") and not state["subs"].get(a, {}).get("positions"):
            sh = p.get("shadow_fallback") or new_sub(0.0)      # ayar dosyası önce yüklendiyse: boş açılmış kopyanın yerine
        else:
            done.append(pid)
            notes.append(f"ℹ️ Düzeltme uygulanmadı ({e(pid)}): {link(a, r['label'])} beklenen durumda değil")
            continue
        sub = {
            "capital": float(p.get("capital") or sh.get("capital") or per_slot(cfg, state)),
            "realized": sh.get("realized", 0.0) * scale + float(carry.get("realized") or 0.0),
            "fees": sh.get("fees", 0.0) * scale + float(carry.get("fees") or 0.0),
            "trades": int(sh.get("trades", 0)) + int(carry.get("trades") or 0),
            "skipped": int(sh.get("skipped", 0)) + int(carry.get("skipped") or 0),
            "positions": {c: {"sz": x["sz"] * scale, "entry": x["entry"]} for c, x in (sh.get("positions") or {}).items()},
            "followed": list(sh.get("followed") or []),
            "funding": sh.get("funding", 0.0) * scale + float(carry.get("funding") or 0.0),
        }
        if carry.get("delay"):
            sub["delay"] = dict(carry["delay"])
        state["subs"][a] = sub
        r.update(role="active", since=p.get("since") or r["since"], eq0=p.get("eq0") or r.get("eq0"), cfg_copy=True)
        # çıkarma kaydını ve portföye yazılan sonucunu geri al
        undone = 0.0
        for c in list(state.get("closed") or []):
            if c.get("a") == a and c.get("to") == p.get("demoted_at"):
                undone += c.get("pnl", 0.0)
                state["closed"].remove(c)
        state["closed_pnl"] = round(state.get("closed_pnl", 0.0) - undone, 6)
        rs = state["rotation"]
        rs["changes"] = [c for c in rs["changes"] if not (c[0] == p.get("demoted_at") and c[2] == a)]
        state["watch_events"].pop(a, None)
        done.append(pid)
        se = sub_equity(sub, mids)
        notes.append(f"↩️ {link(a, r['label'])} <b>ana kopyaya geri alındı</b>; {e((p.get('demoted_at') or '')[:10])} tarihli çıkarma "
                     f"geri alındı, kopya hiç çıkarılmamış gibi devam ediyor\n"
                     f"   Kopya: {usd(sub['capital'])} → {usd(se)} ({pct(se / sub['capital'] - 1)}); "
                     f"çıkarmanın portföye yazılan sonucu ({usd(undone, True)}) silindi")
    return notes


def sync_config(state: dict, cfg: dict, mids: dict) -> list[str]:
    """Ayar dosyasındaki elle yapılan değişiklikleri kadroya uygular."""
    notes = []
    want = {t["address"].lower(): t for t in cfg["traders"]}
    for a, r in list(state["roles"].items()):
        if r["source"] == "config" and a not in want:
            notes.append(remove_trader(state, a, "ayar dosyasından silindi", mids, cfg, state["snapshots"]))
    for a, t in want.items():
        copy = t.get("copy", True)
        r = state["roles"].get(a)
        if r is None:
            role = "active" if copy and len(state["subs"]) < n_slots(cfg, state) else "bench"
            add_role(state, a, t.get("label") or a[:8], role, "config", cfg, state["snapshots"],
                     pin=bool(t.get("pin")), cfg_copy=copy)
            state["roles"][a]["watch_only"] = bool(t.get("watch"))
            continue
        r["label"] = t.get("label") or r["label"]
        r["pin"] = bool(t.get("pin"))
        r["source"] = "config"
        r["watch_only"] = bool(t.get("watch"))       # "watch": true -> yalnızca izlenir, bot kendiliğinden aktife almaz
        if r.get("cfg_copy", True) != copy:
            r["cfg_copy"] = copy
            if not copy and r["role"] == "active":
                notes.append(demote(state, a, "ayar dosyasında copy: false yapıldı", "manual", mids, cfg,
                                    state["snapshots"]))
            elif copy and r["role"] == "bench" and len(state["subs"]) < n_slots(cfg, state):
                notes.append(promote(state, a, "ayar dosyasında copy: true yapıldı", "manual", cfg,
                                     state["snapshots"]))
    # eksik alt portföyleri tamamla
    for a, r in state["roles"].items():
        if r["role"] == "active" and a not in state["subs"]:
            state["subs"][a] = new_sub(per_slot(cfg, state))
        if r["role"] == "bench" and a not in state["shadow"]:
            state["shadow"][a] = new_sub(per_slot(cfg, state))
    for a in list(state["subs"]):
        if state["roles"].get(a, {}).get("role") != "active":
            del state["subs"][a]
    for a in list(state["shadow"]):
        if state["roles"].get(a, {}).get("role") != "bench":
            del state["shadow"][a]
    return notes


# --------------------------------------------------------------------------- #
# Ölçümler, günlük/aylık kararlar, aday tarama
# --------------------------------------------------------------------------- #

def budget_left(rot: dict) -> int:
    return rot["weight_budget"] - WEIGHT["used"]


def refresh_metrics(state: dict, rot: dict, now_ms: int) -> None:
    """Her çalışmada, API sınırına takılmadan, ölçümü en eski olan birkaç trader'ı günceller."""
    order = sorted(state["roles"], key=lambda a: (state["metrics"].get(a) or {}).get("t", 0))
    for a in order:
        if now_ms - (state["metrics"].get(a) or {}).get("t", 0) < 20 * rot_mod.HOUR_MS:
            break
        if budget_left(rot) < 160:
            break
        try:
            since = (state["roles"].get(a) or {}).get("since")
            since_ms = int(dt.datetime.fromisoformat(since).timestamp() * 1000) if since else None
            state["metrics"][a] = rot_mod.analyze(fetch_portfolio(a), fetch_fills(a), now_ms, since_ms)
            state["metrics"][a]["since"] = since
        except Exception as ex:
            print(f"[uyarı] {a[:8]} ölçümü alınamadı: {ex}", file=sys.stderr)
            break


def fresh_metrics(state: dict, a: str, now_ms: int, max_h: float = 48):
    m = state["metrics"].get(a)
    return m if m and now_ms - m.get("t", 0) < max_h * rot_mod.HOUR_MS else None


def bench_status(state: dict, a: str, mids: dict, snaps: dict, now_ms: int, rot: dict) -> tuple[bool, str]:
    m = fresh_metrics(state, a, now_ms)
    r = state["roles"][a]
    if r.get("watch_only"):
        return False, "yalnızca izleme (ayar dosyasında watch: true)"
    snap = snaps.get(a) or {"equity": 0, "positions": {}}
    risk = rot_mod.risk_reasons(m, snap, r.get("eq0"), now_ms, rot) + rot_mod.position_risks(snap, rot["discovery"])
    sh = state["shadow"].get(a)
    return rot_mod.promotion_check(m, sub_return(sh, mids) if sh else None, days_since(r["since"]), risk, rot)


def withdrawal_check(state: dict, rot: dict, snaps: dict, now_ms: int) -> list[str]:
    """Hesap değeri listeye girdiği andakinin risk_withdraw oranının altına inen trader'larda, trader'ın girişten bu
    yana kendi kâr/zararına bakar. Büyük zarar yoksa (risk_withdraw_loss üstü) bu para çekmedir: trader çıkarılmaz,
    başlangıç değeri (eq0) güncel hesap değerine çekilir. Ölçüm yoksa ya da eskiyse hiçbir şey yapılmaz."""
    notes = []
    for a, r in state["roles"].items():
        eq0, eq = r.get("eq0"), (snaps.get(a) or {}).get("equity")
        if not eq0 or eq is None or eq >= rot["risk_withdraw"] * eq0:
            continue
        m = fresh_metrics(state, a, now_ms)
        ts = m.get("trader_ret_since") if m and m.get("since") == r.get("since") else None
        if ts is None or ts <= rot["risk_withdraw_loss"]:
            continue
        r["eq0"] = eq
        if r["role"] == "active":
            notes.append(f"ℹ️ {link(a, r['label'])} hesabından para çekti: hesap değeri girişteki {usd(eq0)} → {usd(eq)}; "
                         f"kendi kâr/zararı girişten bu yana {pct(ts)}. Zarar değil, kopya devam ediyor "
                         f"(başlangıç değeri güncellendi)")
    return notes


def daily_review(state: dict, cfg: dict, rot: dict, snaps: dict, mids: dict, now_ms: int) -> list[str]:
    n = now_ist()
    today = n.date().isoformat()
    rs = state["rotation"]
    if rs["last_daily"] == today or n.hour < 9:
        return []
    # Ölçümler henüz güncellenmediyse biraz bekle (en geç 21:00'e kadar)
    stale = [a for a in actives(state) if not fresh_metrics(state, a, now_ms, 30)]
    if stale and n.hour < 21:
        return []
    rs["last_daily"] = today
    notes = []

    # 0) Para çekme: hesap değeri yarıya indi ama trader'ın kendi kâr/zararı büyük kayıp göstermiyor → çıkarma,
    #    başlangıç değerini güncelle (aksi halde aşağıdaki risk kuralı trader'ı yanlışlıkla çıkarır)
    notes += withdrawal_check(state, rot, snaps, now_ms)

    # 1) Risk kontrolü: anında gözleme
    for a in actives(state):
        r = state["roles"][a]
        if r.get("pin"):
            continue
        reasons = rot_mod.risk_reasons(fresh_metrics(state, a, now_ms), snaps.get(a) or {"equity": 0, "positions": {}},
                                       r.get("eq0"), now_ms, rot)
        if reasons:
            notes.append(demote(state, a, "risk: " + "; ".join(reasons), "risk", mids, cfg, snaps))

    # 2) Aylık performans kontrolü (ayın ilk günlük kontrolünde)
    month = n.strftime("%Y-%m")
    if rs["last_monthly"] != month:
        rs["last_monthly"] = month
        left = rot["max_changes_per_month"] - changes_this_month(state, {"perf", "swap", "quality"})
        cands = []
        for a in actives(state):
            r = state["roles"][a]
            if r.get("pin") or days_since(r["since"]) < rot["min_active_days"]:
                continue
            m = fresh_metrics(state, a, now_ms)
            reasons = rot_mod.performance_reasons(m, sub_return(state["subs"][a], mids), rot)
            if reasons:
                cands.append(((m or {}).get("ret_window") or 0, a, reasons))
        for _, a, reasons in sorted(cands):
            if left <= 0:
                notes.append(f"ℹ️ {e(label_of(state, a))} da çıkarma kuralına takıldı ama bu ayki "
                             f"değişiklik sınırı ({rot['max_changes_per_month']}) doldu; ana listede kalıyor")
                continue
            notes.append(demote(state, a, "performans: " + "; ".join(reasons), "perf", mids, cfg, snaps))
            left -= 1
        # Kalite yenilemesi: Sharpe'ı düşen trader, aday listesinde eşiği geçen daha iyi biri varsa gözleme alınır
        disc = rot["discovery"]
        better = [x for x in ((state.get("candidates") or {}).get("top") or [])
                  if x.get("a") not in state["roles"] and (x.get("score") or -99) >= disc["min_sharpe"]]
        low = []
        for a in actives(state):
            r = state["roles"][a]
            m = fresh_metrics(state, a, now_ms)
            if r.get("pin") or days_since(r["since"]) < rot["min_active_days"] or not m:
                continue
            sh = m.get("sharpe")
            if sh is None or sh < disc["keep_sharpe"]:
                low.append((-99 if sh is None else sh, a))
        for sh, a in sorted(low)[: min(left, len(better))]:
            notes.append(demote(state, a, f"kalite: Sharpe {'ölçülemedi' if sh == -99 else f'{sh:.2f}'} (en az "
                                f"{disc['keep_sharpe']:g}); aday listesinde Sharpe ≥ {disc['min_sharpe']:g} olan "
                                f"daha iyi trader'lar var", "quality", mids, cfg, snaps))
            left -= 1
        # Yer değiştirme: dolu listede, gözlemde çok daha iyi biri varsa
        if left > 0 and free_slots(cfg, state) == 0:
            weak = []
            for a in actives(state):
                r = state["roles"][a]
                m = fresh_metrics(state, a, now_ms)
                if (r.get("pin") or days_since(r["since"]) < rot["min_active_days"] or not m
                        or m.get("ret_window") is None or m["ret_window"] >= 0):
                    continue
                weak.append((m["ret_window"], a))
            ready = []
            for b in benches(state):
                ok, why = bench_status(state, b, mids, snaps, now_ms, rot)
                if ok:
                    ready.append((state["metrics"][b]["ret_window"], b, why))
            if weak and ready:
                wr, wa = min(weak)
                br, ba, why = max(ready)
                if br > wr + rot["swap_margin"]:
                    notes.append(demote(state, wa, f"gözlemdeki {label_of(state, ba)} çok daha iyi durumda "
                                        f"(son dönem {pct(wr)} / {pct(br)})", "swap", mids, cfg, snaps))
                    notes.append(promote(state, ba, why, "swap-in", cfg, snaps))

    # 3) Gözlem listesinin bakımı (yalnızca otomatik bulunanlar silinir)
    for b in benches(state):
        r = state["roles"][b]
        if r["source"] == "auto" and days_since(r["since"]) > rot["bench_drop_days"]:
            notes.append(remove_trader(state, b, f"{rot['bench_drop_days']} gündür gözlemde, düzelmedi",
                                       mids, cfg, snaps))
    auto_b = sorted((sub_return(state["shadow"][b], mids), b) for b in benches(state)
                    if state["roles"][b]["source"] == "auto")
    while len(benches(state)) > rot["bench_max"] and auto_b:
        _, b = auto_b.pop(0)
        notes.append(remove_trader(state, b, "gözlem listesi dolu; gölge portföyü en zayıf olan", mids, cfg, snaps))

    # 4) Boş yerleri gözlemdeki hazır trader'larla doldur
    if free_slots(cfg, state) > 0:
        ready = []
        for b in benches(state):
            ok, why = bench_status(state, b, mids, snaps, now_ms, rot)
            if ok:
                ready.append((sub_return(state["shadow"][b], mids), b, why))
        for _, b, why in sorted(ready, reverse=True)[: free_slots(cfg, state)]:
            notes.append(promote(state, b, why, "promote", cfg, snaps))

    # 5) Hâlâ boş yer varsa yeni aday aramayı başlat
    disc = rot["discovery"]
    if (free_slots(cfg, state) > 0 and disc["enabled"] and not rs["discovery"]
            and days_since(rs["last_discovery"]) >= (0 if not rs["last_discovery"]
                                                     # önceki arama yerleri dolduramadıysa ertesi gün yeniden ara
                                                     else 0.9 if rs.get("discovery_left_empty", True) else disc["retry_days"])):
        rs["discovery"] = {"started": iso(), "queue": None, "found": [], "checked": 0}
        notes.append(f"🔎 {free_slots(cfg, state)} boş yer için Hyperliquid'de yeni aday aranıyor "
                     f"(birkaç çalışma sürebilir)")
    return notes


def discovery_step(state: dict, cfg: dict, rot: dict, mids: dict, now_ms: int, db: dict | None = None) -> list[str]:
    rs = state["rotation"]
    d = rs.get("discovery")
    if not d:
        return []
    disc = rot["discovery"]
    dexes = cfg.get("dexes", [""])
    if d["queue"] is None:
        recent_drop = {a for a, t in rs["dropped"].items() if days_since(t) < 180}
        exclude = set(state["roles"]) | recent_drop
        ranked = []
        if db and db.get("last_finished_ms") and now_ms - db["last_finished_ms"] < 14 * rot_mod.DAY_MS:
            ranked = [a for a in db.get("ranking", []) if a not in exclude]
        if ranked:                       # aday veritabanındaki hazır sıralama (güncel verilerle yeniden kontrol edilir)
            d["queue"], d["source"] = ranked[: disc["candidates"]], "db"
        else:
            try:
                rows = fetch_leaderboard()
            except Exception as ex:
                print(f"[uyarı] sıralama listesi alınamadı: {ex}", file=sys.stderr)
                return []
            d["queue"], d["source"] = rot_mod.prefilter_leaderboard(rows, exclude, disc), "leaderboard"
    need = free_slots(cfg, state) + disc["extra_to_bench"]

    def n_risky():      # ana kopyada çekirdek grubu dışında kalan trader sayısı
        return sum(1 for x in actives(state)
                   if rot_mod.risk_group(state["metrics"].get(x) or {}, disc) != "çekirdek")

    def enough():
        if len(d["found"]) < need:
            return False
        if n_risky() < disc["max_wide"]:
            return True
        # Geniş grup dolu: boş yerler için yeterince çekirdek aday bulunana kadar aramaya devam (en fazla 3 kat)
        core = sum(1 for f in d["found"] if f.get("g") == "çekirdek")
        return core >= free_slots(cfg, state) or len(d["found"]) >= 3 * need

    while d["queue"] and budget_left(rot) >= 180 and not enough():
        a = d["queue"].pop(0)
        try:
            snap = fetch_account(a, dexes)
            m = rot_mod.analyze(fetch_portfolio(a), fetch_fills(a), now_ms)
        except Exception as ex:
            print(f"[uyarı] aday {a[:8]} incelenemedi: {ex}", file=sys.stderr)
            # Bağlantı hatası adayı kaybettirmesin: en fazla 2 kez sıranın sonuna ekle
            tries = d.setdefault("retries", {})
            tries[a] = tries.get(a, 0) + 1
            if tries[a] <= 2:
                d["queue"].append(a)
            else:
                d.setdefault("rejected", []).append([a, "veri alınamadı"])
            continue
        d["checked"] += 1
        ok, score, desc = rot_mod.candidate_check(m, snap, disc)
        if ok:
            d["found"].append({"a": a, "score": round(score, 4), "desc": desc, "g": rot_mod.risk_group(m, disc)})
            state["metrics"][a] = m
        else:
            d.setdefault("rejected", []).append([a, desc[:160]])
    if d["queue"] and not enough():
        return []            # sonraki çalışmada devam

    # Sonuç
    notes = []
    found = sorted(d["found"], key=lambda x: -x["score"])
    bench_left = max(disc["extra_to_bench"], 4)     # gözleme en fazla bu kadar yeni aday
    blocked = []                                     # çekirdek dışı sınırı yüzünden ana kopyaya giremeyenler
    for f in found:
        a = f["a"]
        if a in state["roles"]:
            continue
        wide = rot_mod.risk_group(state["metrics"].get(a) or {}, disc) != "çekirdek"
        if free_slots(cfg, state) > 0 and wide and n_risky() >= disc["max_wide"]:
            blocked.append(a)
        if free_slots(cfg, state) > 0 and not (wide and n_risky() >= disc["max_wide"]):
            add_role(state, a, f"{a[:6]} (oto)", "active", "auto", cfg, {})
            state["rotation"]["changes"].append([iso(), "new", a, f"{a[:6]} (oto)"])
            notes.append(f"⬆️ Yeni trader {link(a, a[:6] + ' (oto)')} <b>ana kopyaya</b> alındı "
                         f"({usd(per_slot(cfg, state))})\n   {e(f['desc'])}\n"
                         f"   Mevcut pozisyonları kopyalanmaz; yeni hareketleri kopyalanır")
        elif len(benches(state)) < rot["bench_max"] and bench_left > 0:
            bench_left -= 1
            add_role(state, a, f"{a[:6]} (oto)", "bench", "auto", cfg, {})
            notes.append(f"👁 Yeni aday {link(a, a[:6] + ' (oto)')} <b>gözleme</b> alındı\n   {e(f['desc'])}")
    left = free_slots(cfg, state)
    rej = d.get("rejected") or []
    # Teşhis için son aramanın özeti durum dosyasında saklanır (panel/inceleme için)
    rs["last_discovery_report"] = {"t": iso(), "source": d.get("source"), "checked": d["checked"],
                                   "found": [[f["a"], f.get("g"), f["score"]] for f in found],
                                   "rejected": rej[-30:], "blocked_wide": blocked, "left_empty": left}
    rs["discovery_left_empty"] = left > 0
    if left > 0:
        why = []
        if blocked:
            why.append(f"{len(blocked)} uygun aday geniş (yüksek risk) grupta; çekirdek dışı sınırı "
                       f"({disc['max_wide']}) dolu olduğu için ana kopyaya alınmadı")
        if rej:
            why.append(f"{len(rej)} aday güncel verilerle kurallardan geçemedi: "
                       + "; ".join(f"{x[0][:6]} ({x[1][:60]})" for x in rej[:5]))
        notes.append(f"🔎 Aday araması bitti: {d['checked']} hesap incelendi, <b>{left} yer boş kaldı</b> (nakitte bekliyor).\n"
                     + ("\n".join("   • " + e(w_) for w_ in why) if why else "   • Uygun aday çıkmadı.")
                     + "\n   Yarın tekrar aranacak.")
    rs["discovery"] = None
    rs["last_discovery"] = iso()
    return notes


def change_message(notes: list[str]) -> str:
    text = "🔁 <b>Kadro değişikliği</b>\n\n" + "\n\n".join(notes)
    if any(n.startswith(("⬇️", "⬆️")) for n in notes):
        text += ("\n\n👉 Hyperdash'te gerçekten kopyalıyorsan aynı değişikliği orada da yap "
                 "(bot oradaki ayarlarını değiştiremez).")
    return text


# --------------------------------------------------------------------------- #
# Mesajlar
# --------------------------------------------------------------------------- #

def trader_line(label: str, ev: str, prev: dict | None, now: dict | None, equity: float, coin: str) -> str:
    head = f"{EV_ICON[ev]} <b>{e(label)}</b> {EV_TEXT[ev]}: <b>{e(coin)}</b>"
    if ev == "CLOSE":
        return f"{head} {side(prev['szi'])} (giriş {px(prev['entry'])})"
    ratio = now["value"] / equity if equity > 0 else 0
    extra = f" · önce {qty(prev['szi'])}" if prev and ev in {"INCREASE", "DECREASE"} else ""
    r = f"{ratio:.2f}" if ratio >= 0.1 else f"{ratio:.3f}"
    return (f"{head} {side(now['szi'])}\n"
            f"   {qty(now['szi'])} ({usd(now['value'])}, hesabının {r} katı){extra}\n"
            f"   giriş {px(now['entry'])} · {now['lev']:g}x · likidasyon {px(now['liq'])}")


def summary_text(state: dict, cfg: dict, mids: dict, title: str) -> str:
    eq = total_equity(state, mids, cfg)
    cap = total_capital(state, cfg)
    realized = sum(s["realized"] for s in state["subs"].values())
    fees = sum(s["fees"] for s in state["subs"].values())
    funding = sum(s.get("funding", 0.0) for s in state["subs"].values())
    upnl = sum(sub_equity(s, mids) - s["capital"] - s["realized"] + s["fees"] + s.get("funding", 0.0)
               for s in state["subs"].values())
    mdd = max_drawdown(state["history"], eq)
    lines = [f"📊 <b>{title}</b>",
             f"Başlangıç {e(state['started'][:10])} · sermaye {usd(cap)}",
             f"<b>Sanal portföy: {usd(eq)} ({pct(eq / cap - 1)})</b>",
             f"Gerçekleşen {usd(realized, True)} · açık {usd(upnl, True)} · ücret {usd(-fees)} · fonlama {usd(-funding, True)}"]
    if state.get("closed_pnl"):
        lines.append(f"Listeden çıkarılanların sonucu: {usd(state['closed_pnl'], True)}")
    if free_slots(cfg, state):
        lines.append(f"Boş yer: {free_slots(cfg, state)} (nakit bekliyor)")
    lines += [f"En büyük düşüş: {pct(-mdd)}", "", f"<b>Ana kopya ({len(state['subs'])})</b>"]
    rows = []
    for addr, s in state["subs"].items():
        se = sub_equity(s, mids)
        poss = ", ".join(f"{c} {side(p['sz'])}" for c, p in s["positions"].items()) or "pozisyon yok"
        rows.append((se / s["capital"] - 1,
                     f"• {e(label_of(state, addr))}: {usd(se)} ({pct(se / s['capital'] - 1)}) · "
                     f"{s['trades']} işlem, {s['skipped']} atlanan · {e(poss)}"))
    lines += [r for _, r in sorted(rows, reverse=True)]
    if state["shadow"]:
        lines.append(f"\nGözlemde {len(state['shadow'])} trader (ayrıntı: /gozlem)")
    return "\n".join(lines)


def bench_text(state: dict, cfg: dict, rot: dict, mids: dict, now_ms: int) -> str:
    if not state["shadow"]:
        return "👁 Gözlem listesi boş."
    rows = []
    for a, sh in state["shadow"].items():
        ok, why = bench_status(state, a, mids, state["snapshots"], now_ms, rot)
        r = state["roles"][a]
        moves = state.get("watch_events", {}).get(a, 0)
        rows.append((sub_return(sh, mids),
                     f"• {e(r['label'])}: gölge {pct(sub_return(sh, mids))} · {days_since(r['since']):.0f} gün · "
                     f"bu hafta {moves} hareket · {'✅ geri dönmeye hazır' if ok else e(why)}"))
    return ("👁 <b>Gözlem listesi</b> (gölge portföy: kopyalansaydı ne olurdu; ana portföye katılmaz)\n"
            + "\n".join(r for _, r in sorted(rows, reverse=True)))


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
        tag = " · <b>ana kopyada</b>" if role == "active" else " · gözlemde" if role == "bench" else ""
        lines.append(f"{i}. {link(x['a'], x['a'][:6])}{tag}\n   {e(x.get('desc') or '')}")
    lines.append("\n<i>Kadroda yer açıldığında bot önce bu listeye bakar; seçmeden önce güncel veriyle yeniden kontrol eder.</i>")
    return "\n".join(lines)


def copy_gap(state: dict, mids: dict) -> dict | None:
    """Ana listedeki trader'ların kendi getirisi ile kopya alt portföylerinin getirisi (eşit ağırlık)."""
    pairs = []
    for a, s in state["subs"].items():
        m = state["metrics"].get(a) or {}
        if m.get("trader_ret_since") is not None and m.get("since") == (state["roles"].get(a) or {}).get("since"):
            pairs.append((m["trader_ret_since"], sub_return(s, mids)))
    if not pairs:
        return None
    return {"n": len(pairs), "trader": sum(p[0] for p in pairs) / len(pairs), "copy": sum(p[1] for p in pairs) / len(pairs)}


def delay_summary(state: dict) -> dict | None:
    """Ana kopyadaki gecikme maliyetinin toplamı ve en çok etkilenen trader'lar (en az 3 ölçüm)."""
    rows = [(a, s["delay"]) for a, s in state["subs"].items() if (s.get("delay") or {}).get("n")]
    if not rows:
        return None
    cost = sum(d["cost"] for _, d in rows)
    ntl = sum(d["ntl"] for _, d in rows)
    per = sorted(((a, -d["cost"] / d["ntl"] * 1e4) for a, d in rows if d["n"] >= 3 and d["ntl"] > 0), key=lambda x: x[1])
    return {"n": sum(d["n"] for _, d in rows), "cost": cost, "bps": cost / ntl * 1e4 if ntl else 0.0, "worst": per[:3]}


def adjust_week_base(state: dict, cfg: dict, mids: dict, first_run: bool = False) -> None:
    """Sermaye eklendi ya da çıkarıldıysa (yer sayısı / sanal sermaye değişti) haftalık karşılaştırma tabanını yalnızca
    o fark kadar kaydırır: eklenen sermaye kazanç sayılmaz, haftanın o ana kadarki kazancı da silinmez."""
    rs = state["rotation"]
    sig = [cfg["paper_capital_usd"], n_slots(cfg, state)]
    cap_now = round(total_capital(state, cfg), 2)
    cap_prev = rs.get("cap_total")
    if not first_run:
        if cap_prev is None:
            if rs["cap_sig"] != sig:        # eski durum dosyası: önceki sermaye bilinmiyor, tabanı yenile
                state["last_report"]["equity"] = round(total_equity(state, mids, cfg), 2)
        elif abs(cap_now - cap_prev) > 0.005 and state["last_report"].get("equity") is not None:
            state["last_report"]["equity"] = round(state["last_report"]["equity"] + cap_now - cap_prev, 2)
    rs["cap_sig"] = sig
    rs["cap_total"] = cap_now


def weekly_report(state: dict, cfg: dict, rot: dict, mids: dict, now_ms: int) -> str:
    eq = total_equity(state, mids, cfg)
    last = state["last_report"].get("equity") or total_capital(state, cfg)
    text = summary_text(state, cfg, mids, "Haftalık rapor")
    btc_now, btc_last = mids.get("BTC"), state["last_report"].get("btc")
    bench = f" · BTC {pct(btc_now / btc_last - 1)}" if btc_now and btc_last else ""
    text = text.replace("\n", f"\nBu hafta: {pct(eq / last - 1)}{bench}\n", 1) if last else text
    cl = copy_gap(state, mids)
    if cl:
        text += (f"\n\n<b>Kopyalama farkı</b> ({cl['n']} trader, listeye girdiklerinden beri)\n"
                 f"Trader'ların kendi getirisi ort. {pct(cl['trader'])} · kopyaların ort. {pct(cl['copy'])} · "
                 f"fark {pct(cl['copy'] - cl['trader'])}\n<i>Fark; gecikme, ücret, kayma, fonlama ve kaldıraç sınırının toplam etkisidir.</i>")
    dl = delay_summary(state)
    if dl:
        worst = ", ".join(f"{e(label_of(state, a))} {b:+.0f}" for a, b in dl["worst"])
        text += (f"\n\n<b>Gecikme maliyeti</b> (trader'ların gerçek işlem fiyatlarına göre, {dl['n']} işlem)\n"
                 f"Toplam {usd(-dl['cost'], True)} · ortalama {-dl['bps']:+.0f} bps"
                 + (f"\nEn çok etkilenen (bps): {worst}" if worst else ""))
    week_ago = now_ist() - dt.timedelta(days=7)
    ch = [c for c in state["rotation"]["changes"] if dt.datetime.fromisoformat(c[0]) >= week_ago]
    if ch:
        kinds = {"risk": "risk", "perf": "performans", "quality": "kalite (Sharpe)", "swap": "yer değiştirme", "swap-in": "yer değiştirme",
                 "promote": "geri döndü", "new": "yeni aday", "manual": "elle", "remove": "silindi"}
        text += "\n\n<b>Bu haftaki kadro değişiklikleri</b>\n" + "\n".join(
            f"• {c[0][5:10]} {e(c[3] if len(c) > 3 else label_of(state, c[2]))}: {kinds.get(c[1], c[1])}" for c in ch)
    if state["shadow"]:
        text += "\n\n" + bench_text(state, cfg, rot, mids, now_ms)
    c = state.get("candidates") or {}
    if c.get("last_finished_ms") or c.get("total"):
        best = ", ".join(x["a"][:6] for x in (c.get("top") or [])
                         if (state["roles"].get(x["a"]) or {}).get("role") is None)[:60]
        text += (f"\n\n📚 Aday veritabanı: {c.get('n_ranked', 0)} uygun aday"
                 + (f" (en iyileri: {best})" if best else "") + " · ayrıntı: /adaylar")
    return text + "\n\n" + DISCLAIMER


# --------------------------------------------------------------------------- #
# Ana akış
# --------------------------------------------------------------------------- #

def process_events(state: dict, cfg: dict, a: str, old: dict, new: dict, mids: dict, tg: Telegram,
                   since_ms: int | None = None) -> None:
    r = state["roles"][a]
    active = r["role"] == "active"
    sub = state["subs"][a] if active else state["shadow"][a]
    cfg_t = next((t for t in cfg["traders"] if t["address"].lower() == a), {})
    fills = None      # trader'ın son çalışmadan bu yana gerçek işlemleri (gerekirse bir kez alınır)
    for coin in sorted(set(old["positions"]) | set(new["positions"])):
        prev, now = old["positions"].get(coin), new["positions"].get(coin)
        ev = classify(prev["szi"] if prev else 0.0, now["szi"] if now else 0.0)
        if not ev:
            continue
        lines = [trader_line(r["label"], ev, prev, now, new["equity"], coin)]
        if ev in {"OPEN", "FLIP"} and coin not in sub["followed"]:
            sub["followed"].append(coin)
        mid = mids.get(coin)
        if coin not in sub["followed"] and now and cfg.get("copy_existing"):
            sub["followed"].append(coin)        # takipten önce açılmış pozisyona da katıl
        if coin not in sub["followed"]:
            lines.append("   📒 Sanal: bu pozisyon takip başlamadan önce açılmıştı; kopyalanmıyor")
        elif not mid:
            lines.append("   📒 Sanal: fiyat alınamadı, atlandı")
        else:
            target, note = plan_target(sub, coin, new, mid, cfg, mids, size_mult((state.get("metrics") or {}).get(a), new, cfg),
                                       equity_floor(state, a, cfg))
            status, info = paper_trade(sub, coin, target, mid, cfg)
            if note:
                lines.append(f"   ⚠ {e(note)}")
            if status == "noop":
                lines.append("   📒 Sanal: değişiklik yok" + (" (toplam kaldıraç sınırı dolu)" if note else ""))
            elif status == "skip":
                sub["skipped"] += 1
                lines.append(f"   📒 Sanal: atlandı ({e(info['reason'])})")
            else:
                act = (f"kapatıldı @ {px(info['price'])}" if target == 0 else
                       f"{side(target)} {qty(target)} {e(coin)} (~{usd(abs(target) * mid)}) @ {px(info['price'])}")
                rr = f" · gerçekleşen {usd(info['realized'], True)}" if info["realized"] else ""
                se = sub_equity(sub, mids)
                lines.append(f"   📒 Sanal: {act}{rr}\n   alt portföy {usd(se)} ({pct(se / sub['capital'] - 1)})")
                # Gecikme ölçümü: trader'ın gerçek işlem fiyatıyla karşılaştır (yalnızca ana kopya)
                if active and since_ms and cfg.get("measure_delay", True):
                    if fills is None:
                        try:
                            fills = fetch_fills_since(a, since_ms) or []
                        except Exception as ex:
                            print(f"[uyarı] {a[:8]} işlem kaydı alınamadı: {ex}", file=sys.stderr)
                            fills = []
                    vwap = trader_vwap(fills, coin, info["delta"] > 0)
                    if vwap:
                        cost = record_delay(sub, info["delta"], mid, vwap)
                        bps = cost / (abs(info["delta"]) * vwap) * 1e4
                        lines.append(f"   ⏱ Trader'ın fiyatı {px(vwap)} · gecikme etkisi {usd(-cost, True)} ({-bps:+.0f} bps)")
        if ev == "CLOSE" and coin in sub["followed"]:
            sub["followed"].remove(coin)
        if active:
            if cfg.get("trade_messages", False):      # her tekil işlem için mesaj (kapalı; yerine signal_alerts)
                tg.send("\n".join(lines))
        else:
            state["watch_events"][a] = state["watch_events"].get(a, 0) + 1
            if cfg_t.get("instant"):
                tg.send("\n".join(lines) + "\n   👁 gözlem listesi (gölge portföy)")


def join_existing(state: dict, cfg: dict, a: str, snap: dict, mids: dict) -> list[str]:
    """copy_existing açıksa: trader'ın kopyada henüz olmayan açık pozisyonlarına o anki fiyattan katılır
    (yeni eklenen trader'lar ve uzun süre pozisyon tutan, nadiren yeni işlem açan trader'lar için)."""
    if not cfg.get("copy_existing"):
        return []
    r = state["roles"].get(a) or {}
    sub = state["subs"].get(a) if r.get("role") == "active" else state["shadow"].get(a)
    if sub is None or not snap.get("positions") or (snap.get("equity") or 0) <= 0:
        return []
    out = []
    k = size_mult((state.get("metrics") or {}).get(a), snap, cfg)
    for coin in sorted(snap["positions"]):
        if coin in sub["followed"] or coin in sub["positions"]:
            continue
        mid = mids.get(coin)
        if not mid:
            continue
        target, _ = plan_target(sub, coin, snap, mid, cfg, mids, k, equity_floor(state, a, cfg))
        # çok küçük pozisyonlara (alt portföyün %1'inden az) katılma; trader büyütürse olay olarak kopyalanır
        if abs(target) * mid < max(cfg.get("min_order_usd") or 0, 0.01 * sub_equity(sub, mids)):
            continue
        sub["followed"].append(coin)
        status, info = paper_trade(sub, coin, target, mid, cfg)
        if status == "ok":
            out.append(f"{e(coin.replace('xyz:', ''))} {side(target)} {usd(abs(target) * mid)}")
    return out


def run(cfg: dict, state: dict, tg: Telegram, db: dict | None = None, deadline: float | None = None) -> None:
    rot = cfg["_rot"]
    dexes = cfg.get("dexes", [""])
    now_ms = int(time.time() * 1000)
    rs = state["rotation"]
    if not rs["slots"]:
        rs["slots"] = rot.get("slots") or max(1, sum(1 for t in cfg["traders"] if t.get("copy", True)))
    first_run = not state["snapshots"]

    mids = fetch_mids(dexes)
    if state["last_report"].get("btc") is None and mids.get("BTC"):
        state["last_report"]["btc"] = mids["BTC"]           # BTC karşılaştırmasının başlangıcı
    notes = apply_patches(state, cfg, mids)      # tek seferlik elle düzeltmeler, ayar eşitlemesinden önce
    notes += sync_config(state, cfg, mids)

    # Fonlama: son çalışmadan bu yana açık kalan sanal pozisyonlara işle (en fazla 24 saat)
    if state.get("last_run") and cfg.get("simulate_funding", True):
        hours = min(24.0, max(0.0, (now_ist() - dt.datetime.fromisoformat(state["last_run"])).total_seconds() / 3600))
        if hours > 0 and any(s["positions"] for s in list(state["subs"].values()) + list(state["shadow"].values())):
            try:
                rates = fetch_funding(dexes)
                for s in list(state["subs"].values()) + list(state["shadow"].values()):
                    accrue_funding(s, rates, mids, hours)
            except Exception as ex:
                print(f"[uyarı] fonlama oranları alınamadı: {ex}", file=sys.stderr)

    adjust_week_base(state, cfg, mids, first_run)

    addrs = list(state["roles"])
    snaps = fetch_accounts(addrs, dexes)
    for a, r in state["roles"].items():
        if r.get("eq0") is None:
            r["eq0"] = snaps[a]["equity"]

    if first_run:
        lines = ["🤖 <b>Hyperliquid takip botu başladı</b>",
                 f"Sanal sermaye {usd(cfg['paper_capital_usd'])} · {n_slots(cfg, state)} ana kopya yeri "
                 f"(her birine {usd(per_slot(cfg, state))}) · kaldıraç sınırı {cfg['max_leverage']:g}x",
                 "Mevcut pozisyonlar kopyalanmaz; yalnızca bundan sonraki hareketler izlenir.", ""]
        for a in addrs:
            s = snaps[a]
            poss = ", ".join(f"{c} {side(p['szi'])} {usd(p['value'])}" for c, p in s["positions"].items()) or "pozisyon yok"
            tag = "ana kopya" if state["roles"][a]["role"] == "active" else "gözlem"
            lines.append(f"<b>{e(label_of(state, a))}</b> ({tag}) · {usd(s['equity'])}\n   {e(poss)}")
        lines.append("\nKomutlar: /durum · /rapor · /gozlem · /adaylar")
        tg.send("\n".join(lines))
        state["snapshots"] = snaps
        state["history"].append([iso(), round(total_equity(state, mids, cfg), 2), round(total_capital(state, cfg), 2),
                                 mids.get("BTC"), mids.get(BENCH_NDX), mids.get(BENCH_GOLD)])
        state["last_report"]["btc"] = mids.get("BTC")
        return

    # Gerçek işlemleri aramak için aralık: son çalışmadan 2 dk önce (en fazla 6 saat geriye)
    # (önceki anlık görüntünün alındığı an; eski kayıtlarda son çalışma zamanı)
    since_ms = None
    if state.get("snap_ms"):
        since_ms = max(state["snap_ms"] - 60_000, now_ms - 6 * 3_600_000)
    elif state.get("last_run"):
        lr = int(dt.datetime.fromisoformat(state["last_run"]).timestamp() * 1000)
        since_ms = max(lr - 15 * 60_000, now_ms - 6 * 3_600_000)
    join_lines = []
    opened = set()                          # bu çalışmada yeni açılan / yön değiştiren pozisyonlar (ortak yön bildirimi)
    for a in addrs:
        old, new = state["snapshots"].get(a), snaps[a]
        if old is not None:                 # sonradan eklenen trader'ın ilk kaydı: sadece başlangıç
            opened |= {(a, c) for c, p in new["positions"].items()
                       if classify((old["positions"].get(c) or {}).get("szi") or 0.0, p["szi"]) in {"OPEN", "FLIP"}}
            process_events(state, cfg, a, old, new, mids, tg, since_ms)
            joined = join_existing(state, cfg, a, new, mids)
            if joined and state["roles"][a]["role"] == "active":
                join_lines.append(f"• {e(label_of(state, a))}: " + ", ".join(joined))
        state["snapshots"][a] = new
    state["snap_ms"] = now_ms
    try:
        for m in signal_alerts(state, cfg, mids, opened, now_ms):
            tg.send(m + "\n\n" + DISCLAIMER)
    except Exception as ex:                   # bildirim hatası kopyalamayı durdurmasın
        print(f"[uyarı] işlem bildirimleri hesaplanamadı: {ex}", file=sys.stderr)
    try:                                      # sinyal karnesi: pazartesi 09:00'dan sonra bir kez
        day = now_ist()
        book = (state.get("signals") or {}).get("card")
        if book and day.weekday() == 0 and day.hour >= 9 and book.get("week") != day.date().isoformat():
            txt = card_text(state, cfg, now_ms)
            book["week"] = day.date().isoformat()
            if txt:
                tg.send(txt + "\n\n" + DISCLAIMER)
    except Exception as ex:
        print(f"[uyarı] sinyal karnesi: {ex}", file=sys.stderr)
    sweep_dust(state, cfg, mids)              # 1 $ altına düşmüş kalıntı pozisyonları kapat
    if join_lines:
        tg.send("🔗 <b>Açık pozisyonlara katılım</b> (takipten önce açılmış pozisyonlar, o anki fiyattan)\n"
                + "\n".join(join_lines[:30]) + ("\n…" if len(join_lines) > 30 else ""))

    # Kadro yönetimi
    if rot["enabled"]:
        refresh_metrics(state, rot, now_ms)
        notes += daily_review(state, cfg, rot, snaps, mids, now_ms)
        notes += discovery_step(state, cfg, rot, mids, now_ms, db)
    if notes:
        tg.send(change_message(notes))

    # Aday veritabanı: kalan sürede taramaya devam et
    if rot["enabled"] and db is not None and scan_mod.merged(rot)["enabled"]:
        api = type("Api", (), {})()
        api.leaderboard = lambda: fetch_leaderboard()
        api.portfolio = lambda a: fetch_portfolio(a)
        api.fills = lambda a: fetch_fills(a)
        api.account = lambda a: fetch_account(a, dexes)
        sc = scan_mod.merged(rot)
        scan_notes = scan_mod.step(db, rot, api, now_ms, deadline or (time.time() + sc["run_seconds"]))
        state["candidates"] = scan_mod.summary(db, state["roles"], sc)
        for n in scan_notes:
            tg.send(n)

    # Haftalık yeni trader taraması: yalnızca pazartesi listesi gönderir, kadroya ekleme yapmaz
    if db is not None:
        def paged(a, t):
            _throttle(80)                     # dolu sayfa yaklaşık 120 ağırlık; post() bunun 40'ını sayıyor
            return fetch_fills_since(a, t)
        wapi = type("Api", (), {})()
        wapi.leaderboard, wapi.portfolio, wapi.fills, wapi.fills_since = fetch_leaderboard, fetch_portfolio, fetch_fills, paged
        wapi.account, wapi.mids = (lambda a: fetch_account(a, dexes)), (lambda: mids)
        try:
            for m in weekly_mod.step(state, db, cfg, wapi, now_ms, now_ist(), deadline or (time.time() + 170), (e, link, usd, pct)):
                tg.send(m)
        except Exception as ex:               # tarama hatası takibi durdurmasın
            print(f"[uyarı] haftalık tarama: {ex}", file=sys.stderr)

    # Saatlik değer kaydı
    eq = total_equity(state, mids, cfg)
    for m in portfolio_alerts(state, cfg, mids, eq, now_ms):
        tg.send(m + "\n\n" + DISCLAIMER)
    last_t = dt.datetime.fromisoformat(state["history"][-1][0]) if state["history"] else None
    if not last_t or (now_ist() - last_t) >= dt.timedelta(minutes=55):
        state["history"].append([iso(), round(eq, 2), round(total_capital(state, cfg), 2), mids.get("BTC"),
                                 mids.get(BENCH_NDX), mids.get(BENCH_GOLD)])
        state["history"] = state["history"][-3000:]

    # Komutlar (Cloudflare Worker kuruluysa komutlara o cevap verir)
    cmds, state["tg_offset"] = tg.commands(state["tg_offset"])
    for c in cmds:
        if c == "/durum":
            tg.send(summary_text(state, cfg, mids, "Anlık durum") + "\n\n" + DISCLAIMER)
        elif c == "/rapor":
            tg.send(weekly_report(state, cfg, rot, mids, now_ms))
        elif c in {"/gozlem", "/gözlem"}:
            tg.send(bench_text(state, cfg, rot, mids, now_ms))
        elif c == "/adaylar":
            tg.send(candidates_text(state))
        elif c in {"/start", "/yardim", "/help"}:
            tg.send("Komutlar: /durum · /rapor · /gozlem · /adaylar")

    state["last_run"] = iso()           # panel "son güncelleme" için

    # Haftalık rapor: pazartesi 09:00 İstanbul sonrası ilk çalışma
    n = now_ist()
    week = f"{n.isocalendar()[0]}-W{n.isocalendar()[1]:02d}"
    if n.weekday() == 0 and n.hour >= 9 and state["last_report"]["week"] != week:
        tg.send(weekly_report(state, cfg, rot, mids, now_ms))
        state["last_report"] = {"week": week, "equity": round(eq, 2), "btc": mids.get("BTC")}
        state["watch_events"] = {}


def main() -> int:
    cfg = load_json(CONFIG_PATH, None)
    if not cfg:
        print("hl_traders.json bulunamadı veya bozuk.", file=sys.stderr)
        return 1
    cfg.setdefault("paper_capital_usd", 2100)
    cfg.setdefault("max_leverage", 5)
    cfg.setdefault("fee_pct", 0.095)
    cfg.setdefault("slippage_pct", 0.05)
    cfg.setdefault("min_order_usd", 0)
    cfg["_rot"] = rot_mod.merged_config(cfg)
    token, chat = os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat:
        print("TELEGRAM_BOT_TOKEN ve TELEGRAM_CHAT_ID gerekli.", file=sys.stderr)
        return 1

    started = time.time()
    tg = Telegram(token, chat)
    state = load_json(STATE_PATH, None) or init_state(cfg)
    migrate(state, cfg)
    db = scan_mod.load(DB_PATH) if scan_mod.merged(cfg["_rot"])["enabled"] or weekly_mod.merged(cfg)["enabled"] else None
    before = json.dumps(state, sort_keys=True)
    try:
        run(cfg, state, tg, db, started + scan_mod.merged(cfg["_rot"])["run_seconds"])
        if state["fail_count"] >= 4:
            tg.send("✅ Hyperliquid bağlantısı yeniden kuruldu, takip sürüyor.")
        state["fail_count"] = 0
    except Exception as ex:
        state["fail_count"] = state.get("fail_count", 0) + 1
        print(f"[hata] {ex}", file=sys.stderr)
        if state["fail_count"] == 4:
            tg.send(f"⚠️ Son 4 çalışma başarısız oldu: {e(str(ex)[:200])}\nBot denemeye devam ediyor.")
    finally:
        if db is not None:
            try:
                scan_mod.save(DB_PATH, db)
            except Exception as ex:
                print(f"[uyarı] aday veritabanı kaydedilemedi: {ex}", file=sys.stderr)
        after = json.dumps(state, sort_keys=True)
        if after != before:
            STATE_PATH.write_text(json.dumps(state, indent=1, ensure_ascii=False), encoding="utf-8")
    errors = getattr(tg, "errors", [])
    print(f"Telegram: {getattr(tg, 'sent', 0)} mesaj gönderildi, {len(errors)} hata. API ağırlığı: {WEIGHT['used']}")
    if errors:
        print("Telegram mesajları gönderilemedi. TELEGRAM_BOT_TOKEN ve TELEGRAM_CHAT_ID secret'larını kontrol et "
              "(token yenilendiyse GitHub'daki secret'ı da güncellemek gerekir).", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
