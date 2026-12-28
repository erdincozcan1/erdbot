"""
Haftalık yeni trader taraması. Kadroya hiçbir şey EKLEMEZ; yalnızca pazartesi sabahı Telegram'a liste gönderir.

Pazar 10:00'dan (İstanbul) sonra Hyperliquid sıralamasındaki uygun hesapları botun 5 dakikalık çalışmalarına bölerek
tarar (birkaç saat sürer), pazartesi 09:00'dan sonra bulduklarını listeler. Sıra: ön eleme (sıralama listesi) →
kâr geçmişi → işlem tarzı ve pozisyonlar → "son 90 günde kopyalasaydık" denemesi.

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
    "min_equity": 20_000, "max_equity": 20_000_000,
    "min_history_days": 170,
    "min_ret_90": 0.30,             # son 3 ayda en az %30
    "min_sharpe": 1.3,
    "worst_month": -0.50,
    "min_profitable_share": 0.50,
    "max_dd30": 0.25,
    "min_hold_h": 2, "max_fills_per_hour": 20, "max_fills_per_hour_unknown_hold": 6,
    "max_inactive_days": 30,
    "min_opens_90d": 3,             # son 90 günde en az bu kadar yeni pozisyon açmış olmalı
    "max_month_turnover": 60, "max_volume_ratio": 1500,
    "seen_days": 90,                # listelenen trader bu süre boyunca yeniden listelenmez
    "list_max": 15,
    # "zararını bekletiyor" uyarısı (kasaya oranla): bir ara hold_max kadar zarar, ya da hold_loss zararda en az hold_hours saat,
    # ya da şu an hold_loss kadar açık zarar
    "hold_max": 0.20, "hold_loss": 0.10, "hold_hours": 24, "hold_coins": 12,
    "max_missing": 0.05,            # işlem listesinin bundan büyük kısmı eksikse kopya sonucu yazılmaz
    "cost": 0.00145,                # komisyon + fiyat kayması (işlem hacmine oran)
}

# 26-27 Aralık'ta elle listelenmiş ve seçilmemiş hesaplar: "yeni" diye yeniden gösterilmez
SHOWN = ("0xac142fee46f8dacbfef23e1e41d79f1f7233487e", "0x52f2540578e878e39b37f1915056bc13ecb7923f",
         "0x3690b9ad799f9ee1c7fcf3f9725ccfa68e86c363", "0x2e42c9e6c4e4725bcc568d4b4f716c34fd354f02",
         "0x63088e34cc6440e93c9c2bba1f369ae953941a85", "0xf97ad6704baec104d00b88e0c157e2b7b3a1ddd1",
         "0xc7d3f8b3ea83e808b0d91a554c130870e1302d7c", "0x65aee08c9235025355ac6c5ad020fb167ecef4fe",
         "0x14ecb3f4932522b8d508fa6e237e2746a4999feb", "0x9d1792626cc8bfb29acc7e5e7a2f706bb6ada290")


def merged(cfg: dict) -> dict:
    return {**DEFAULTS, **(cfg.get("weekly_scan") or {})}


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
                or pnl < (5_000 if eq < 50_000 else 20_000) or pnl / eq <= 0.2 or mvlm <= 0 or mroi <= -0.10
                or vlm / eq > c["max_volume_ratio"] or mvlm / eq > c["max_month_turnover"]):
            continue
        out.append([mroi, a, round(eq)])
    out.sort(reverse=True)
    return list({a: [a, eq] for _, a, eq in out}.values())


def history_ok(m: dict, c: dict) -> bool:
    g = lambda k, d: d if m.get(k) is None else m[k]
    return (g("history_days", 0) >= c["min_history_days"] and g("ret_90", -9) >= c["min_ret_90"]
            and g("sharpe", -9) >= c["min_sharpe"] and g("worst_month", -9) >= c["worst_month"]
            and g("profitable_share", 0) >= c["min_profitable_share"] and g("dd_30", 0) <= c["max_dd30"])


def style_ok(hs: dict, snap: dict, now_ms: int, c: dict) -> bool:
    if (snap.get("equity") or 0) < c["min_equity"]:
        return False
    mh, fph, lf = hs.get("median_hold_h"), hs.get("fills_per_hour") or 0, hs.get("last_fill_ms")
    if fph > c["max_fills_per_hour"] or (mh is None and fph > c["max_fills_per_hour_unknown_hold"]):
        return False
    if mh is not None and mh < c["min_hold_h"]:
        return False
    return bool(snap.get("positions")) or (lf is not None and lf >= now_ms - c["max_inactive_days"] * DAY)


def equity_at(portfolio):
    """Hesap değerini zamana göre veren fonksiyon (kayıtlar arasında doğrusal); kayıt yoksa None."""
    pts = {}
    for k in ("allTime", "month"):
        for t, v in R._period(portfolio, k).get("accountValueHistory") or []:
            pts[int(t)] = float(v)
    T = sorted(pts)
    if not T:
        return None

    def eq(t):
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


def hold_loss(fills: list, portfolio, candles, start: int, end: int, c: dict) -> dict | None:
    """Son 90 günde açılan pozisyonlarda, kapatılmadan taşınan en büyük geçici zarar (kasaya oranla) ve hold_loss'tan derin
    zararda geçen süre. candles(coin, start, end) -> [(açılış_ms, en yüksek, en düşük, kapanış)], 4 saatlik. Kapanmış sonuçta
    görünmeyen "zararı bekletme" alışkanlığını yakalar. Döner: {"m": en kötü oran, "h": saat, "c": varlık, "s": yön} ya da None."""
    eq = equity_at(portfolio)
    if eq is None:
        return None
    ev = {}
    for x in sorted(fills, key=lambda x: x["time"]):
        coin = str(x.get("coin") or "")
        if not coin or coin.startswith("@") or "/" in coin or x["time"] < start:
            continue
        sz, sp, p = float(x["sz"]) * (1 if x["side"] == "B" else -1), float(x["startPosition"]), float(x["px"])
        q = ev.setdefault(coin, {}).setdefault(x["time"] // BUCKET, [sp, 0.0, 0.0, 0.0, 0.0, 0.0])
        q[1] = sp + sz
        i = 2 if sz > 0 else 4
        q[i] += abs(sz) * p
        q[i + 1] += abs(sz)
    # pozisyon dönemleri: [(an, pozisyon, ortalama giriş)], yalnızca başlangıcı görülenler
    eps = []
    for coin, bs in ev.items():
        cur = None
        for b in sorted(bs):
            prev, now, bn, bq, sn, sq = bs[b]
            tol = 1e-9 * max(1.0, abs(prev), abs(now))
            z0, z1, t = abs(prev) <= tol, abs(now) <= tol, (b + 1) * BUCKET
            if cur and (z1 or (now > 0) != cur["long"]):
                cur["end"], cur = t, None
            if z1:
                continue
            px = (bn / bq if bq else sn / sq) if now > 0 else (sn / sq if sq else bn / bq)
            if cur is None:
                if z0 or (prev > 0) != (now > 0):
                    cur = {"coin": coin, "long": now > 0, "path": [(t, now, px)], "end": end, "peak": abs(now) * px / max(1.0, eq(t))}
                    eps.append(cur)
                continue
            _, old, avg = cur["path"][-1]
            if abs(now) > abs(old):
                avg = (abs(old) * avg + (abs(now) - abs(old)) * px) / abs(now)
            cur["path"].append((t, now, avg))
            cur["peak"] = max(cur["peak"], abs(now) * px / max(1.0, eq(t)))
    # kasanın %20'sinden küçük pozisyon, hold_loss kadar zarara ancak %50'den büyük ters hareketle ulaşır: bakılmaz
    big = {}
    for x in eps:
        if x["peak"] >= 0.2:
            big[x["coin"]] = max(big.get(x["coin"], 0), x["peak"])
    use = set(sorted(big, key=big.get, reverse=True)[: c["hold_coins"]])
    worst = {"m": 0.0, "h": 0, "c": None, "s": None}
    step_ms = 4 * 3_600_000
    for coin in use:
        cd = candles(coin, start, end)
        for x in eps:
            if x["coin"] != coin or x["peak"] < 0.2:
                continue
            t0, low, hours = x["path"][0][0], 0.0, 0
            base0, sg = eq(t0), 1 if x["long"] else -1
            for ot, hi, lo, cl in cd:
                ct = min(ot + step_ms, end)
                if ct <= t0:
                    continue
                if ct > x["end"]:
                    break
                _, pos, avg = [q for q in x["path"] if q[0] <= ct][-1]
                still = not any(ot < q[0] <= ct for q in x["path"])     # mum içinde işlem yoksa mumun uç fiyatı da sayılır
                e = max(eq(ct), base0, 1.0)
                at_close = (cl - avg) * pos / e
                low = min(low, at_close, ((lo if sg > 0 else hi) - avg) * pos / e if still else 0.0)
                hours += 4 * (at_close <= -c["hold_loss"])
            if (hours >= c["hold_hours"], -low) > (worst["h"] >= c["hold_hours"], -worst["m"]):
                worst = {"m": round(low, 4), "h": hours, "c": coin, "s": "L" if x["long"] else "S"}
    return worst


def hold_text(m: dict, c: dict) -> str:
    """Zararını bekletme uyarısı; sorun yoksa boş metin."""
    h, op, out = m.get("hold"), m.get("open") or 0, []
    if h and (h["m"] <= -c["hold_max"] or h["h"] >= c["hold_hours"]):
        out.append(f"{h['c'].split(':')[-1]} {"long'da" if h['s'] == 'L' else "short'ta"} bir ara kasasının %{-h['m'] * 100:.0f} kadarı zararda"
                   + (f", %{c['hold_loss'] * 100:.0f}'dan derin zararda {h['h']} saat" if h["h"] >= c["hold_hours"] else ""))
    if op <= -c["hold_loss"]:
        out.append(f"şu an açık zararı kasasının %{-op * 100:.0f} kadarı")
    held = (h and h["h"] >= c["hold_hours"]) or op <= -c["hold_loss"]
    return ("zararını bekletiyor (" if held else "büyük zarara girmiş (") + "; ".join(out) + ")" if out else ""


def warnings(m: dict, c: dict) -> str:
    out = [hold_text(m, c)] if hold_text(m, c) else []
    if "hold" in m and m["hold"] is None:
        out.append("zararını bekletip bekletmediği ölçülemedi")
    if m["lev"] > 10:
        out.append(f"kaldıraç çok yüksek ({m['lev']:.0f}x)")
    elif m["lev"] > 5:
        out.append(f"kaldıraç yüksek ({m['lev']:.1f}x)")
    if m["mx"] > 3:
        out.append(f"tek pozisyonu hesabının {m['mx']:.1f} katı")
    if m["copy"] is not None and m["copy"] < 0:
        out.append("kopyası zararda")
    if m["hist"] < 365:
        out.append(f"yalnızca {m['hist'] / 30.4:.0f} aylık geçmiş")
    if m["near"]:
        out.append("likidasyona yakın pozisyonu var")
    return ", ".join(out)


def step(state: dict, db: dict, cfg: dict, api, now_ms: int, now: dt.datetime, deadline: float, fmt, clock=None) -> list[str]:
    """Bir çalışmalık iş. api: leaderboard(), portfolio(a), fills(a), account(a), fills_since(a, ms), mids(), candles(coin, ms, ms).
    fmt: (e, link, usd, pct) biçimleyicileri. Gönderilecek mesajları döndürür; kadroya dokunmaz."""
    clock = clock or time.time
    c = merged(cfg)
    if not c["enabled"]:
        return []
    ws = state.setdefault("weekly", {"seen": {}, "sent": None})
    cyc = db.get("weekly")
    tgt = target_monday(now)
    if tgt and ws.get("sent") != tgt.isoformat() and (not cyc or cyc["for"] != tgt.isoformat()):
        cut = now_ms - c["seen_days"] * DAY
        ws["seen"] = {a: t for a, t in ws["seen"].items() if t >= cut}
        skip = (set(state.get("roles") or {}) | set((state.get("rotation") or {}).get("dropped") or {})
                | set(ws["seen"]) | set(SHOWN))
        q = prefilter(api.leaderboard(), skip, c)
        if not q:
            print("[uyarı] haftalık tarama: sıralama listesi boş geldi, sonraki çalışmada yeniden denenecek", file=sys.stderr)
            return []
        cyc = db["weekly"] = {"for": tgt.isoformat(), "phase": "scan", "queue": q, "total": len(q), "deep": [], "found": [],
                              "errors": 0, "r90": 0, "started_ms": now_ms}
    if not cyc or ws.get("sent") == cyc["for"]:
        return []

    old = [x for x in cyc["found"] if "gap" not in x]        # önceki sürümün bulduklarını yeniden dene
    if old and cyc["phase"] in ("deep", "done"):
        cyc["found"] = [x for x in cyc["found"] if "gap" in x]
        cyc["deep"] += [[x["a"], {"history_days": x["hist"], "ret_90": x["r90"], "sharpe": x["s"], "worst_month": x["wm"]}] for x in old]
        cyc["phase"], cyc["deep_total"] = "deep", cyc.get("deep_total", 0) + len(old)

    def retry(name):                    # geçici hata: hesap bir kez kuyruğun sonuna konur
        x = cyc[name][0]
        if len(x) == 2:
            cyc[name].append([*x, 1])

    cache = {}

    def candles(coin, t0, t1):
        if coin not in cache:
            cache[coin] = api.candles(coin, t0, t1)
        return cache[coin]

    fails = 0
    while cyc["phase"] == "scan" and clock() < deadline:
        if not cyc["queue"]:
            cyc["phase"], cyc["deep_total"] = "deep", len(cyc["deep"])
            break
        a, eq = cyc["queue"][0][:2]
        keep = R.MIN_BASE
        try:
            R.MIN_BASE = 10_000.0 if eq < 50_000 else keep       # küçük hesaplar ölçülebilsin
            m = R.analyze(api.portfolio(a), [], now_ms)
            fails = 0
            cyc["r90"] += (m.get("ret_90") or -9) >= c["min_ret_90"]
            if history_ok(m, c):
                cyc["deep"].append([a, {k: m.get(k) for k in ("history_days", "ret_90", "sharpe", "worst_month")}])
        except Exception as ex:
            cyc["errors"] += 1
            fails += 1
            retry("queue")
            if fails >= 3:
                cyc[cyc["phase"] if cyc["phase"] == "deep" else "queue"].pop(0)
                print(f"[uyarı] haftalık tarama durdu (art arda hata): {ex}", file=sys.stderr)
                return []
        finally:
            R.MIN_BASE = keep
        cyc["queue"].pop(0)
    while cyc["phase"] == "deep" and clock() < deadline:
        if not cyc["deep"]:
            cyc["phase"] = "done"
            cyc["finished_ms"] = now_ms
            break
        a, m = cyc["deep"][0][:2]
        try:
            snap = api.account(a)
            if style_ok(R.hold_stats(api.fills(a), now_ms), snap, now_ms, c):
                start = now_ms - 90 * DAY
                fills, t = [], start
                for _ in range(12):
                    page = api.fills_since(a, t) or []
                    fills += page
                    if len(page) < 2000:
                        break
                    t = max(x["time"] for x in page) + 1
                pf = api.portfolio(a)
                ret, opens = copy_test(fills, pf, start, now_ms, api.mids(), c["cost"])
                gap = missing_share(fills)
                if opens >= c["min_opens_90d"] or gap > c["max_missing"]:
                    hold = None
                    if gap <= c["max_missing"]:              # eksik işlem listesiyle ortalama giriş hesaplanamaz
                        try:
                            hold = hold_loss(fills, pf, candles, start, now_ms, c)
                        except Exception as ex:              # fiyat gelmezse aday yine listelenir, uyarı "ölçülemedi" olur
                            print(f"[uyarı] haftalık tarama, zarar bekletme: {ex}", file=sys.stderr)
                    upnl = sum((p["value"] - abs(p["szi"]) * p["entry"]) * (1 if p["szi"] > 0 else -1)
                               for p in snap["positions"].values() if p.get("entry"))
                    cross, iso, _ = R.liquidation_risk(snap, 0.10)
                    cyc["found"].append({"a": a, "eq": round(snap["equity"]), "r90": m["ret_90"], "s": m["sharpe"],
                                         "wm": m["worst_month"], "hist": m["history_days"], "copy": round(ret, 4) if gap <= c["max_missing"] else None, "gap": round(gap, 3), "opens": opens,
                                         "lev": round(R.account_leverage(snap), 2), "mx": round(R.max_position_ratio(snap), 2),
                                         "hold": hold, "open": round(upnl / snap["equity"], 4),
                                         "near": bool(cross) or iso > 0.10})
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
    top = sorted(cyc["found"], key=lambda x: ((x["copy"] or 0) <= 0, -x["s"]))
    e, link, usd, pct = fmt
    copied = lambda x: ("kopya sonucu ölçülemedi (kademeli emir kullanıyor)" if x["copy"] is None else f"kopyalasaydık {pct(x['copy'])}")
    desc = lambda x: (f"Hesap {usd(x['eq'])} · 3 ay {pct(x['r90'])} · {copied(x)} · Sharpe {x['s']:.2f} · "
                      f"en kötü ay {pct(x['wm'])} · kaldıraç {x['lev']:.1f}x")
    # site ve /adaylar komutu bu özeti okur
    state["candidates"] = {"phase": cyc["phase"], "scanned": cyc["total"] - len(cyc["queue"]), "total": cyc["total"],
                           "deep_done": cyc.get("deep_total", 0) - len(cyc["deep"]) if cyc["phase"] != "scan" else 0,
                           "deep_total": cyc.get("deep_total", 0), "started_ms": cyc["started_ms"],
                           "finished_ms": cyc.get("finished_ms"), "last_finished_ms": cyc.get("finished_ms"),
                           "n_ranked": len(top), "top": [{"a": x["a"], "score": round(x["s"], 2), "desc": desc(x) + (f" · ⚠️ {hold_text(x, c)}" if hold_text(x, c) else ""), "role": None}
                                                         for x in top[:30]]}
    if cyc["phase"] != "done" or (now.date().isoformat(), now.hour) < (cyc["for"], 9):
        return []
    ws["sent"] = cyc["for"]
    d = dt.date.fromisoformat(cyc["for"])
    lines = [f"🔎 <b>Haftalık yeni trader listesi · {d:%d.%m.%Y}</b>",
             f"{cyc['total']:,} hesap tarandı, {cyc['r90']} tanesi son 3 ayda en az {pct(c['min_ret_90']).lstrip('+')} kazanmış."]
    if not top:
        lines.append("Bu hafta kriterlerine uyan yeni trader çıkmadı.")
    else:
        lines.append(f"Listende olmayan <b>{len(top)} yeni aday</b>" + (f" (ilk {c['list_max']}):" if len(top) > c["list_max"] else ":"))
        for i, x in enumerate(top[: c["list_max"]], 1):
            ws["seen"][x["a"]] = now_ms
            w = warnings(x, c)
            lines.append(f"\n{i}. <b>{link(x['a'], x['a'][:6])}</b>\n{e(desc(x))}" + (f"\n⚠️ {e(w)}" if w else ""))
        lines.append("\nHiçbiri listene eklenmedi. Eklemek istediklerini seç; bot kendiliğinden ekleme yapmaz.")
    # Telegram sınırı (4096 karakter) için bölerek gönder
    out, buf = [], ""
    for ln in lines:
        if len(buf) + len(ln) > 3500:
            out.append(buf)
            buf = ""
        buf += ("\n" if buf else "") + ln
    return out + [buf]
