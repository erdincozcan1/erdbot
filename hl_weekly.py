"""
Haftalık yeni trader taraması. Kadroya hiçbir şey EKLEMEZ; yalnızca pazartesi sabahı Telegram'a liste gönderir.

Pazar 10:00'dan (İstanbul) sonra Hyperliquid sıralamasındaki uygun hesapları botun 5 dakikalık çalışmalarına bölerek
tarar (yarım gün kadar sürebilir), pazartesi 09:00'dan sonra bulduklarını listeler. Yöntem 31 Aralık'ta elle yapılan taramalarla
aynıdır: ön eleme (sıralama listesi) → kâr eğrisi (para giriş çıkışı ayıklanmış, istikrarlı artıyor mu) → işlemler (sıklık,
kazanma oranı, son 2 haftada pozisyon açmış mı, "kopyalasaydık") → UPNL (son 90 gün saat saat: ne kadar süre artıda, en kötüsü).
Sonuç: ✅ hiçbir uyarısı olmayanlar, 🟡 sınırda olanlar.

Ara kayıtlar hl_db.json içinde (db["weekly"]), küçük özet hl_state.json içinde (state["weekly"]) tutulur.
Kurallar hl_traders.json → "weekly_scan" ile değiştirilebilir.
"""

from __future__ import annotations

import bisect
import datetime as dt
import sys
import time

import hl_rotation as R

DAY = 86_400_000
BUCKET = 300_000                # bot 5 dakikada bir çalıştığı için işlemler 5 dakikalık dilimlerde birleştirilir

DEFAULTS = {
    "enabled": True,
    "min_equity": 1_000, "max_equity": 1e12,        # bakiye önemsiz; 1.000 $ altı boş hesap sayılır
    "max_accounts": 12_000,
    "max_month_turnover": 100, "max_volume_ratio": 3000,
    # kâr eğrisi: bunları sağlamayan elenir
    "min_history_days": 60, "min_ret_90": 0.10, "min_ret_30": -0.03,
    "min_weeks": 0.50,              # son 13 haftanın en az yarısı kârda
    "max_dd90": 0.40, "worst_month": -0.50,
    # işlemler
    "max_inactive_days": 14,        # son 2 haftada yeni pozisyon açmamış olan elenir (kapatması yetmez)
    "max_opens_month": 60, "min_hold_h": 1,
    "rare_opens_month": 10,         # bu kadar seyrek açanda tutma süresine bakılmaz
    "min_closed": 4, "min_win": 0.50,
    # UPNL (hesabın tamamı, bakiyeye oranla)
    "min_upnl_share": 0.50, "worst_upnl": -0.40, "max_deep_hours": 168, "open_loss": -0.20, "upnl_coins": 20,
    "deep": -0.10,
    # ✅ için: bunlardan biri bile tutmazsa 🟡
    "ok": {"win": 0.60, "closed": 10, "upnl_share": 0.70, "worst_upnl": -0.20, "deep_hours": 24, "open_loss": -0.10, "ret_90": 0.20,
           "copy": 0.05, "history": 170, "opens_month": 45, "positions": 20, "best_share": 0.60, "lev": 5, "peak": 10, "month": -0.30},
    "seen_days": 90,                # listelenen trader bu süre boyunca yeniden listelenmez
    "list_max": 15,
    "max_missing": 0.05,            # işlem listesinin bundan büyük kısmı eksikse kopya sonucu yazılmaz
    "skip_missing": 0.15,           # bundan büyükse ölçüm güvenilmez, elenir
    "cost": 0.00145,                # komisyon + fiyat kayması (işlem hacmine oran)
}

# 26-27 Aralık'ta elle listelenmiş ve seçilmemiş hesaplar: "yeni" diye yeniden gösterilmez
SHOWN = ("0xac142fee46f8dacbfef23e1e41d79f1f7233487e", "0x52f2540578e878e39b37f1915056bc13ecb7923f",
         "0x3690b9ad799f9ee1c7fcf3f9725ccfa68e86c363", "0x2e42c9e6c4e4725bcc568d4b4f716c34fd354f02",
         "0x63088e34cc6440e93c9c2bba1f369ae953941a85", "0xf97ad6704baec104d00b88e0c157e2b7b3a1ddd1",
         "0xc7d3f8b3ea83e808b0d91a554c130870e1302d7c", "0x65aee08c9235025355ac6c5ad020fb167ecef4fe",
         "0x14ecb3f4932522b8d508fa6e237e2746a4999feb", "0x9d1792626cc8bfb29acc7e5e7a2f706bb6ada290")


def merged(cfg: dict) -> dict:
    w = cfg.get("weekly_scan") or {}
    return {**DEFAULTS, **w, "ok": {**DEFAULTS["ok"], **(w.get("ok") or {})}}


def target_monday(now: dt.datetime) -> dt.date | None:
    """Bu anda hangi pazartesinin listesi hazırlanıyor? Pazar 10:00 öncesinde yeni tarama başlamaz (None)."""
    if now.weekday() == 6 and now.hour >= 10:
        return (now + dt.timedelta(days=1)).date()
    if now.weekday() == 0:
        return now.date()
    return None


def prefilter(rows: list, skip: set, c: dict) -> list:
    out = []
    for r in rows or []:
        try:
            a = str(r.get("ethAddress", "")).lower()
            eq = float(r.get("accountValue") or 0)
            wp = {k: v for k, v in r.get("windowPerformances") or []}
            al, mo = wp.get("allTime") or {}, wp.get("month") or {}
            pnl, vlm = float(al.get("pnl") or 0), float(al.get("vlm") or 0)
            mroi, mvlm = float(mo.get("roi") or 0), float(mo.get("vlm") or 0)
        except (TypeError, ValueError):
            continue
        if (not a or a in skip or not c["min_equity"] <= eq <= c["max_equity"]
                or pnl < max(1_000, 0.1 * eq) or mvlm <= 0 or mroi <= -0.10
                or vlm / eq > c["max_volume_ratio"] or mvlm / eq > c["max_month_turnover"]):
            continue
        out.append([mroi, a, round(eq)])
    out.sort(reverse=True)
    return list({a: [a, eq] for _, a, eq in out}.values())[: c["max_accounts"]]


def profile(portfolio, now_ms: int) -> dict | None:
    """Kâr eğrisi ölçüleri. Para yatırma ve çekme ayıklanır: her adımın getirisi = kâr değişimi / (önceki bakiye ile
    para girişi eklenmiş bakiyenin büyüğü). Döner: hist, r90, r30, dd90, weeks (kârlı, toplam), wm (son 9 ayın en kötüsü)."""
    def curve(key):
        d = R._period(portfolio, key)
        av = [(int(t), float(v)) for t, v in d.get("accountValueHistory") or []]
        pn = [float(v) for _, v in d.get("pnlHistory") or []]
        out, c = [], 1.0
        for i in range(min(len(av), len(pn))):
            if i:
                dp = pn[i] - pn[i - 1]
                c *= max(0.02, 1 + dp / max(av[i - 1][1], av[i][1] - dp, 1.0))
            out.append((av[i][0], c, av[i][1]))
        return out

    al, mo = curve("allTime"), curve("month")
    if len(al) < 3:
        return None
    T = [x[0] for x in al]
    at = lambda t: al[max(0, bisect.bisect_right(T, t) - 1)][1]
    back = lambda i, d: at(now_ms - i * d * DAY) / at(now_ms - (i + 1) * d * DAY) - 1
    hist = (now_ms - next((x[0] for x in al if x[2] > 100), T[0])) / DAY
    weeks = [back(i, 7) for i in range(13) if (i + 1) * 7 <= hist]
    months = [back(i, 30) for i in range(9) if (i + 1) * 30 <= hist + 5]
    top = dd = 0.0
    for t, v, _ in al:
        if t >= now_ms - 90 * DAY:
            top = max(top, v)
            dd = max(dd, 1 - v / top)
    return {"hist": round(hist), "r90": round(al[-1][1] / at(now_ms - 90 * DAY) - 1, 4),
            "r30": round(mo[-1][1] / mo[0][1] - 1, 4) if mo else 0.0, "dd90": round(dd, 4),
            "weeks": [sum(x > 0 for x in weeks), len(weeks)], "wm": round(min(months), 4) if months else 0.0}


def profile_ok(p: dict | None, c: dict) -> bool:
    return bool(p) and (p["hist"] >= c["min_history_days"] and p["r90"] >= c["min_ret_90"] and p["r30"] >= c["min_ret_30"]
                        and p["weeks"][1] > 0 and p["weeks"][0] / p["weeks"][1] >= c["min_weeks"]
                        and p["dd90"] <= c["max_dd90"] and p["wm"] >= c["worst_month"])


def is_perp(coin: str) -> bool:
    return bool(coin) and coin[0] not in "@#" and "/" not in coin


def trades(fills: list) -> tuple[list, list]:
    """(kapanan, açık) pozisyonlar: {"c", "t0" (dönemden önce açıldıysa None), "t1", "p" net kâr, "mx" en büyük tutar}."""
    live, done = {}, []
    for x in sorted(fills, key=lambda x: x["time"]):
        c = str(x.get("coin") or "")
        if not is_perp(c):
            continue
        prev, sz, px = float(x["startPosition"]), float(x["sz"]) * (1 if x["side"] == "B" else -1), float(x["px"])
        now = prev + sz
        z0, z1 = abs(prev) * px < 1, abs(now) * px < 1
        q = live.get(c)
        if q is None:
            q = live[c] = {"c": c, "t0": x["time"] if z0 else None, "t1": None, "p": 0.0, "mx": abs(prev) * px}
        q["p"] += float(x.get("closedPnl") or 0) - float(x.get("fee") or 0)
        flip = not z0 and not z1 and (prev > 0) != (now > 0)
        if not flip:
            q["mx"] = max(q["mx"], abs(now) * px)
        if z1 or flip:
            q["t1"] = x["time"]
            done.append(live.pop(c))
        if flip:
            live[c] = {"c": c, "t0": x["time"], "t1": None, "p": 0.0, "mx": abs(now) * px}
    return [q for q in done if q["mx"] >= 100], [q for q in live.values() if q["mx"] >= 100]


def read_fills(api, a: str, start: int, now_ms: int, c: dict) -> list | None:
    """Son 90 günün işlemleri. Çok sık işlem yaptığı daha okurken belli olursa None."""
    out, seen, t = [], set(), start
    for _ in range(14):
        page = api.fills_since(a, t) or []
        fresh = []
        for x in page:
            k = (x["time"], x.get("tid"), x.get("oid"), x.get("coin"), x.get("startPosition"))
            if k not in seen:
                seen.add(k)
                fresh.append(x)
        if not fresh:                                    # aynı andan yeniden okunan son sayfa: bitti
            return out
        out += fresh
        done, live = trades(out)
        if sum(q["t0"] is not None for q in done + live) > c["max_opens_month"] * 3:
            return None
        ts = [x["time"] for x in page]
        if len(page) >= 1900 and max(ts) - min(ts) < 3 * DAY:
            return None
        t = max(ts)
    return out


def style(fills: list, eq, start: int, now_ms: int) -> dict:
    """İşlem alışkanlığı: aylık açılış, son açılış, isabet, tutma süresi, tek işlemin payı, bakiyeye göre en büyük pozisyon."""
    done, live = trades(fills)
    opened = [q for q in done + live if q["t0"] is not None]
    # Hyperliquid yalnızca son 10.000 kaydı verir: dönem gerçekte daha kısa olabilir
    days = max(1.0, (now_ms - min((x["time"] for x in fills), default=start)) / DAY) if len(fills) >= 9000 else (now_ms - start) / DAY
    hold = sorted((q["t1"] - q["t0"]) / 3_600_000 for q in done if q["t0"] is not None)
    win, net = [q["p"] for q in done if q["p"] > 0], sum(q["p"] for q in done)
    return {"n": len(done), "w": len(win), "opens": round(len(opened) * 30 / days, 1), "days": round(days),
            "last": (now_ms - max(q["t0"] for q in opened)) / DAY if opened else 999.0,
            "hold": hold[len(hold) // 2] if hold else None, "net": net, "best": max(win, default=0) / net if net > 0 else 9.0,
            "peak": max((q["mx"] / max(eq(q["t0"]), 1.0) for q in opened), default=0.0)}


def style_ok(s: dict, c: dict) -> bool:
    quick = s["hold"] is not None and s["hold"] < c["min_hold_h"] and s["opens"] > c["rare_opens_month"]
    return (s["days"] >= 30 and s["last"] <= c["max_inactive_days"] and s["opens"] <= c["max_opens_month"] and not quick
            and s["n"] >= c["min_closed"] and s["w"] / s["n"] >= c["min_win"] and s["net"] > 0)


def equity_at(portfolio):
    """Hesap değerini zamana göre veren fonksiyon (kayıtlar arasında doğrusal); kayıt yoksa None."""
    pts = {}
    for k in ("allTime", "month"):
        for t, v in R._period(portfolio, k).get("accountValueHistory") or []:
            pts[int(t)] = float(v)
    T = sorted(pts)
    if not T:
        return None

    floor = max(1.0, 0.05 * pts[T[-1]])                 # para çekilip sıfıra yaklaşan bakiye oranları şişirmesin

    def eq(t):
        return max(floor, raw(t))

    def raw(t):
        if t <= T[0]:
            return pts[T[0]]
        if t >= T[-1]:
            return pts[T[-1]]
        i = bisect.bisect_right(T, t)
        a, b = T[i - 1], T[i]
        return pts[a] + (pts[b] - pts[a]) * (t - a) / (b - a)

    return eq


def copy_test(fills: list, portfolio, start: int, end: int, marks: dict, cost: float) -> tuple[float, int]:
    """start'tan sonra açılan pozisyonlar hesap değerine oranlı kopyalansaydı: (getiri, açılış sayısı)."""
    eq = equity_at(portfolio)
    if eq is None:
        return 0.0, 0
    ev = {}
    for x in sorted(fills, key=lambda x: x["time"]):
        c = str(x.get("coin") or "")
        if not c or c.startswith("@") or "/" in c or (":" in c and not c.startswith("xyz:")):
            continue
        sz, sp, p = float(x["sz"]) * (1 if x["side"] == "B" else -1), float(x["startPosition"]), float(x["px"])
        q = ev.setdefault((x["time"] // BUCKET, c), [sp, 0.0, 0.0, 0.0, 0.0, 0.0])
        q[1] = sp + sz
        i = 2 if sz > 0 else 4
        q[i] += abs(sz) * p
        q[i + 1] += abs(sz)
    base = eq(start)
    pos, last, follow = {}, {}, set()
    cash = turn = 0.0
    opens = 0
    for (b, c), (prev, now, bn, bs, sn, ss) in sorted(ev.items(), key=lambda kv: kv[0][0]):
        t = (b + 1) * BUCKET
        if t - BUCKET < start or t > end + BUCKET:
            continue
        tol = 1e-9 * max(1.0, abs(prev))
        z0, z1 = abs(prev) <= tol, abs(now) <= tol
        if not z1 and (z0 or (prev > 0) != (now > 0)):
            follow.add(c)
            opens += 1
        if c in follow:
            e, cur = max(eq(t), base / 2), pos.get(c, 0.0)
            tgt = 0.0 if z1 else now / e if e > 0 else cur
            d = tgt - cur
            px = (bn / bs if bs else 0) if d > 0 else (sn / ss if ss else 0)
            px = px or (bn / bs if bs else 0) or (sn / ss if ss else 0)
            if px and abs(d) * px > 1e-12:
                cash -= d * px
                turn += abs(d) * px
                pos[c] = tgt
                last[c] = px
        if z1:
            follow.discard(c)
            pos.pop(c, None)
    return cash + sum(q * (marks.get(c) or last[c]) for c, q in pos.items()) - turn * cost, opens


def missing_share(fills: list) -> float:
    """İşlem listesindeki kopukluk (hacme oran). Kademeli (TWAP) emirler Hyperliquid'de ayrı tutulur ve bu listede yoktur;
    kopukluk büyükse kopya denemesi güvenilir değildir."""
    last, gap, tot = {}, 0.0, 0.0
    for x in sorted(fills, key=lambda x: x["time"]):
        c = str(x.get("coin") or "")
        if not c or c.startswith("@") or "/" in c:
            continue
        sp, sz, p = float(x["startPosition"]), float(x["sz"]) * (1 if x["side"] == "B" else -1), float(x["px"])
        if c in last and abs(sp - last[c]) > 1e-6 * max(1.0, abs(sp), abs(last[c])):
            gap += abs(sp - last[c]) * p
        tot += abs(sz) * p
        last[c] = sp + sz
    return gap / tot if tot else 0.0


def upnl_track(fills: list, snap: dict, eq, candles, start: int, end: int, c: dict) -> dict | None:
    """Hesabın toplam açık kâr/zararı (UPNL) bakiyeye oranla, saat saat. candles(coin, start, end) -> [(açılış_ms, en yüksek,
    en düşük, kapanış)]. Son 90 günde hiç işlem görmeyen eski pozisyonlar da katılır (zararı bekletenler böyle saklanır).
    Döner: {"pos": artıda geçen süre oranı, "min": en kötü, "deep": deep'ten derin en uzun aralıksız süre (saat),
    "c","s": en çok zarar eden pozisyon} ya da ölçülemezse None."""
    H = 3_600_000
    by, vol = {}, {}
    for x in sorted(fills, key=lambda x: x["time"]):
        coin = str(x.get("coin") or "")
        if is_perp(coin):
            by.setdefault(coin, []).append(x)
            vol[coin] = vol.get(coin, 0) + float(x["px"]) * float(x["sz"])
    held = {k: p for k, p in (snap.get("positions") or {}).items() if p.get("szi") and p.get("entry")}
    old = sorted((k for k, p in held.items() if k not in by and p["value"] >= 0.02 * snap["equity"]), key=lambda k: -held[k]["value"])[:6]
    use = sorted(vol, key=vol.get, reverse=True)[: c["upnl_coins"]]
    n0, n1 = start // H + 1, end // H
    U, worst, got, fail = {}, (0.0, None, None), 0.0, None
    for coin in use + old:
        try:
            cd = candles(coin, start, end)
        except Exception as ex:                          # bir varlığın fiyatı gelmezse diğerleriyle sürer
            fail, cd = ex, None
        if not cd:
            continue
        got += vol.get(coin, 0)
        step_ms = min((b[0] - a[0] for a, b in zip(cd, cd[1:])), default=H)
        fs, i, k, px = by.get(coin, []), 0, 0, None
        if fs:
            pos, ent = float(fs[0]["startPosition"]), None
            if pos:                                      # girişi görülmeyen eski pozisyon: ilk kapatmadaki kârdan hesaplanır
                z = next((x for x in fs if float(x.get("closedPnl") or 0) and (x["side"] == "B") != (pos > 0)), None)
                ent = (float(z["px"]) - (1 if pos > 0 else -1) * float(z["closedPnl"]) / float(z["sz"]) if z
                       else (held.get(coin) or {}).get("entry"))
        else:
            pos, ent = held[coin]["szi"], held[coin]["entry"]
        for h in range(n0, n1 + 1):
            t = h * H
            while i < len(fs) and fs[i]["time"] <= t:
                x = fs[i]
                i += 1
                prev, sz, p = float(x["startPosition"]), float(x["sz"]) * (1 if x["side"] == "B" else -1), float(x["px"])
                now = prev + sz
                if abs(prev) * p < 1 or (abs(now) * p >= 1 and (prev > 0) != (now > 0)):
                    ent = p
                elif (sz > 0) == (prev > 0):
                    ent = None if ent is None else (ent * abs(prev) + p * abs(sz)) / abs(now)
                pos = 0.0 if abs(now) * p < 1 else now
            while k < len(cd) and cd[k][0] + step_ms <= t:
                px = cd[k][3]
                k += 1
            if pos and ent and px:
                u = pos * (px - ent) / eq(t)
                U[h] = U.get(h, 0.0) + u
                if u < worst[0]:
                    worst = (u, coin, "L" if pos > 0 else "S")
    if not U or got < 0.6 * sum(vol[k] for k in use):
        if fail:
            raise fail                                   # geçici hata olabilir: hesap sonra bir kez daha denenir
        return None
    deep = run = 0
    for h in range(n0, n1 + 1):
        run = run + 1 if U.get(h, 0.0) < c["deep"] else 0
        deep = max(deep, run)
    return {"pos": round(sum(v >= 0 for v in U.values()) / len(U), 3), "min": round(min(0.0, min(U.values())), 4), "deep": deep,
            "c": worst[1], "s": worst[2]}


def warnings(m: dict, c: dict) -> list[str]:
    """✅ almasını engelleyen her şey; boşsa ✅."""
    k, u, out = c["ok"], m["u"], []
    pc = lambda v: f"%{abs(v) * 100:.0f}"
    if u["pos"] < k["upnl_share"]:
        out.append(f"UPNL'si sürenin yalnızca {pc(u['pos'])} kadarında artıda")
    if u["min"] < k["worst_upnl"] or u["deep"] >= k["deep_hours"]:
        side = f" (en çok {u['c'].split(':')[-1]} {'long' if u['s'] == 'L' else 'short'})" if u["c"] else ""
        out.append(f"UPNL'si bir ara −{pc(u['min'])} oldu{side}" + (f", {u['deep']} saat aralıksız %10'dan derin zararda kaldı" if u["deep"] >= k["deep_hours"] else ""))
    if m["open"] <= k["open_loss"]:
        out.append(f"şu an açık zararı bakiyesinin {pc(m['open'])} kadarı")
    if m["w"] / m["n"] < k["win"]:
        out.append(f"kazanma oranı düşük ({pc(m['w'] / m['n'])})")
    if m["n"] < k["closed"]:
        out.append(f"az işlem kapatmış ({m['n']})")
    if m["opens"] > k["opens_month"]:
        out.append(f"sık pozisyon açıyor (ayda {m['opens']:.0f})")
    if m["r90"] < k["ret_90"]:
        out.append("son 3 ay getirisi düşük")
    if m["copy"] is None:
        out.append("bazı işlemleri görünmüyor, kopya sonucu ölçülemedi")
    elif m["copy"] < k["copy"]:
        out.append("kopyası çok az kazandırıyor")
    if m["best"] > k["best_share"]:
        out.append("kârının çoğu tek işlemden")
    if m["wm"] < k["month"]:
        out.append(f"bir ayda −{pc(m['wm'])} düşmüş")
    if m["hist"] < k["history"]:
        out.append(f"yalnızca {m['hist'] / 30.4:.0f} aylık geçmiş")
    if m["npos"] >= k["positions"]:
        out.append(f"{m['npos']} açık pozisyonu var, 3 kişilik sayımı şişirir")
    if m["lev"] > k["lev"]:
        out.append(f"şu an kaldıracı yüksek ({m['lev']:.1f}x)")
    if m["peak"] > k["peak"]:
        out.append(f"bir ara bakiyesinin {m['peak']:.0f} katı pozisyon açmış")
    if m["near"]:
        out.append("likidasyona yakın pozisyonu var")
    return out


def score(m: dict) -> float:
    """Sıralama puanı: UPNL'nin artıda olduğu süre, isabet, kârlı hafta oranı, kopya getirisi."""
    return round(35 * m["u"]["pos"] + 25 * m["w"] / m["n"] + 20 * m["weeks"][0] / m["weeks"][1] + 20 * min(1.0, max(0.0, (m["copy"] or 0) / 0.5)), 1)


def inspect(api, a: str, p: dict, candles, now_ms: int, c: dict) -> dict | None:
    """Kâr eğrisi uygun olan bir hesabın işlemleri ve UPNL'si. Uygun değilse None. Ucuz ölçümler önce yapılır."""
    snap = api.account(a)
    if (snap.get("equity") or 0) < c["min_equity"]:
        return None
    upnl = sum((q["value"] - abs(q["szi"]) * q["entry"]) * (1 if q["szi"] > 0 else -1) for q in snap["positions"].values() if q.get("entry") and q.get("szi"))
    if upnl / snap["equity"] <= c["open_loss"]:
        return None
    start = now_ms - 90 * DAY
    fills = read_fills(api, a, start, now_ms, c)
    if not fills:
        return None
    pf = api.portfolio(a)
    eq = equity_at(pf)
    st = style(fills, eq, start, now_ms) if eq else None
    if not st or not style_ok(st, c):
        return None
    gap = missing_share(fills)
    if gap > c["skip_missing"]:
        return None
    ret, _ = copy_test(fills, pf, start, now_ms, api.mids(), c["cost"])
    if gap <= c["max_missing"] and ret <= 0:
        return None
    u = upnl_track(fills, snap, eq, candles, start, now_ms, c)
    if not u or u["pos"] < c["min_upnl_share"] or u["min"] < c["worst_upnl"] or u["deep"] >= c["max_deep_hours"]:
        return None
    cross, iso, _ = R.liquidation_risk(snap, 0.10)
    m = {"a": a, "eq": round(snap["equity"]), **{k: p[k] for k in ("r90", "r30", "hist", "weeks", "wm")},
         "n": st["n"], "w": st["w"], "opens": st["opens"], "best": round(st["best"], 2), "peak": round(st["peak"], 1),
         "copy": round(ret, 4) if gap <= c["max_missing"] else None, "u": u, "open": round(upnl / snap["equity"], 4),
         "npos": sum(q["value"] >= 100 for q in snap["positions"].values()), "lev": round(R.account_leverage(snap), 2),
         "near": bool(cross) or iso > 0.10}
    return {**m, "warn": warnings(m, c), "score": score(m)}


def step(state: dict, db: dict, cfg: dict, api, now_ms: int, now: dt.datetime, deadline: float, fmt, clock=None) -> list[str]:
    """Bir çalışmalık iş. api: leaderboard(), portfolio(a), account(a), fills_since(a, ms), mids(), candles(coin, ms, ms).
    fmt: (e, link, usd, pct) biçimleyicileri. Gönderilecek mesajları döndürür; kadroya dokunmaz."""
    clock = clock or time.time
    c = merged(cfg)
    if not c["enabled"]:
        return []
    ws = state.setdefault("weekly", {"seen": {}, "sent": None})
    cyc = db.get("weekly")
    tgt = target_monday(now)
    if tgt and ws.get("sent") != tgt.isoformat() and (not cyc or cyc["for"] != tgt.isoformat() or cyc.get("v") != 2):
        cut = now_ms - c["seen_days"] * DAY
        ws["seen"] = {a: t for a, t in ws["seen"].items() if t >= cut}
        skip = (set(state.get("roles") or {}) | set((state.get("rotation") or {}).get("dropped") or {})
                | set(ws["seen"]) | set(SHOWN))
        q = prefilter(api.leaderboard(), skip, c)
        if not q:
            print("[uyarı] haftalık tarama: sıralama listesi boş geldi, sonraki çalışmada yeniden denenecek", file=sys.stderr)
            return []
        cyc = db["weekly"] = {"v": 2, "for": tgt.isoformat(), "phase": "scan", "queue": q, "total": len(q), "deep": [], "found": [],
                              "errors": 0, "r90": 0, "started_ms": now_ms}
    if not cyc or cyc.get("v") != 2 or ws.get("sent") == cyc["for"]:
        return []

    def retry(name):                    # geçici hata: hesap bir kez kuyruğun sonuna konur
        x = cyc[name][0]
        if len(x) == 2:
            cyc[name].append([*x, 1])

    cache = {}

    def candles(coin, t0, t1):
        if coin not in cache:
            try:
                cache[coin] = api.candles(coin, t0, t1)
            except Exception as ex:
                cache[coin] = ex
        if isinstance(cache[coin], Exception):
            raise cache[coin]
        return cache[coin]

    fails = 0
    while cyc["phase"] == "scan" and clock() < deadline:
        if not cyc["queue"]:
            cyc["phase"], cyc["deep_total"] = "deep", len(cyc["deep"])
            break
        a = cyc["queue"][0][0]
        try:
            p = profile(api.portfolio(a), now_ms)
            fails = 0
            cyc["r90"] += bool(p) and p["r90"] >= c["min_ret_90"]
            if profile_ok(p, c):
                cyc["deep"].append([a, p])
        except Exception as ex:
            cyc["errors"] += 1
            fails += 1
            retry("queue")
            if fails >= 3:
                cyc[cyc["phase"] if cyc["phase"] == "deep" else "queue"].pop(0)
                print(f"[uyarı] haftalık tarama durdu (art arda hata): {ex}", file=sys.stderr)
                return []
        cyc["queue"].pop(0)
    while cyc["phase"] == "deep" and clock() < deadline:
        if not cyc["deep"]:
            cyc["phase"] = "done"
            cyc["finished_ms"] = now_ms
            break
        a, p = cyc["deep"][0][:2]
        try:
            m = inspect(api, a, p, candles, now_ms, c)
            if m:
                cyc["found"].append(m)
            fails = 0
        except Exception as ex:
            cyc["errors"] += 1
            fails += 1
            retry("deep")
            if fails >= 3:
                cyc[cyc["phase"] if cyc["phase"] == "deep" else "queue"].pop(0)
                print(f"[uyarı] haftalık tarama durdu (art arda hata): {ex}", file=sys.stderr)
                return []
        cyc["deep"].pop(0)
    top = sorted(cyc["found"], key=lambda x: (bool(x["warn"]), -x["score"]))
    e, link, usd, pct = fmt
    mark = lambda x: "🟡 Sınırda" if x["warn"] else "✅ Uygun"
    desc = lambda x: (f"Hesap {usd(x['eq'])} · 1 ay {pct(x['r30'])} · 3 ay {pct(x['r90'])}"
                      + (f" · kopyalasaydık {pct(x['copy'])}" if x["copy"] is not None else "")
                      + f" · kazanan {x['w']}/{x['n']} (%{x['w'] / x['n'] * 100:.0f}) · UPNL artıda %{x['u']['pos'] * 100:.0f}, en kötü "
                      + (pct(x["u"]["min"]) if x["u"]["min"] <= -0.005 else "%0") + f" · kârlı hafta {x['weeks'][0]}/{x['weeks'][1]} · ayda {max(1, round(x['opens']))} poz")
    # site ve /adaylar komutu bu özeti okur
    state["candidates"] = {"phase": cyc["phase"], "scanned": cyc["total"] - len(cyc["queue"]), "total": cyc["total"],
                           "deep_done": cyc.get("deep_total", 0) - len(cyc["deep"]) if cyc["phase"] != "scan" else 0,
                           "deep_total": cyc.get("deep_total", 0), "started_ms": cyc["started_ms"],
                           "finished_ms": cyc.get("finished_ms"), "last_finished_ms": cyc.get("finished_ms"),
                           "n_ranked": len(top), "top": [{"a": x["a"], "score": x["score"], "role": None,
                                                          "desc": f"{mark(x)} · {desc(x)}" + (f" · ⚠️ {'; '.join(x['warn'])}" if x["warn"] else "")}
                                                         for x in top[:30]]}
    if cyc["phase"] != "done" or (now.date().isoformat(), now.hour) < (cyc["for"], 9):
        return []
    ws["sent"] = cyc["for"]
    d = dt.date.fromisoformat(cyc["for"])
    lines = [f"🔎 <b>Haftalık yeni trader listesi · {d:%d.%m.%Y}</b>",
             f"{cyc['total']:,} hesap tarandı, {cyc['r90']} tanesi son 3 ayda en az {pct(c['min_ret_90']).lstrip('+')} kazanmış.",
             "Kıstas: kârı istikrarlı, UPNL'si çoğunlukla artıda, çok sık işlem yapmayan, son 2 haftada pozisyon açmış olanlar."]
    if not top:
        lines.append("Bu hafta kriterlerine uyan yeni trader çıkmadı.")
    else:
        good = sum(not x["warn"] for x in top)
        lines.append(f"Listende olmayan <b>{len(top)} yeni aday</b>, {good} tanesi ✅" + (f" (ilk {c['list_max']}):" if len(top) > c["list_max"] else ":"))
        for i, x in enumerate(top[: c["list_max"]], 1):
            ws["seen"][x["a"]] = now_ms
            lines.append(f"\n{i}. {mark(x)[0]} <b>{link(x['a'], x['a'][:6])}</b>\n{e(desc(x))}" + (f"\n⚠️ {e('; '.join(x['warn']))}" if x["warn"] else ""))
        lines.append("\nHiçbiri listene eklenmedi. Eklemek istediklerini seç; bot kendiliğinden ekleme yapmaz.")
    # Telegram sınırı (4096 karakter) için bölerek gönder
    out, buf = [], ""
    for ln in lines:
        if len(buf) + len(ln) > 3500:
            out.append(buf)
            buf = ""
        buf += ("\n" if buf else "") + ln
    return out + [buf]
