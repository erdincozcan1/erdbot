"""
Telegram'da /incele <adres> yazınca çalışır: bir trader'ı haftalık taramanın ölçüleriyle inceler ve raporu Telegram'a gönderir.
Ölçümler hl_weekly.py'dan gelir; böylece pazartesi listesiyle aynı sonucu verir. Botun durumuna ve listeye dokunmaz.

Sonuç: ✅ hiçbir uyarısı yok · 🟡 sınırda · ❌ kriterlere uymuyor.
Kullanım: ADRES=0x...,0x... python hl_inspect.py
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
from pathlib import Path

import hl_rotation as R
import hl_watcher as w
import hl_weekly as W

OUT = Path("inceleme")
MAX = 3


def make_api(dexes: list[str]):
    api = type("Api", (), {})()

    def paged(a, t):
        w._throttle(80)
        return w.fetch_fills_since(a, t)

    def candles(coin, t0, t1):
        w._throttle(36)
        return [(int(k["t"]), float(k["h"]), float(k["l"]), float(k["c"])) for k in
                w.post({"type": "candleSnapshot", "req": {"coin": coin, "interval": "1h", "startTime": int(t0), "endTime": int(t1)}})]

    api.portfolio, api.fills_since, api.candles = w.fetch_portfolio, paged, candles
    api.account, api.mids = (lambda a: w.fetch_account(a, dexes)), (lambda: w.fetch_mids(dexes))
    api.role = lambda a: (w.post({"type": "userRole", "user": a}) or {}).get("role")
    return api


def measure(api, a: str, c: dict, now_ms: int) -> dict:
    """Bütün ölçümler; biri uymasa da gerisi ölçülür. "no": ❌ nedenleri, "warn": 🟡 nedenleri."""
    pc = lambda v: f"%{abs(v) * 100:.0f}"
    no, warn = [], []
    snap, pf = api.account(a), api.portfolio(a)
    eq = snap.get("equity") or 0
    try:
        if api.role(a) == "vault":
            warn.append("bu bir kasa (vault), kişisel hesap değil")
    except Exception as ex:
        print("rol okunamadı:", ex)
    d = {"a": a, "eq": eq, "snap": snap, "no": no, "warn": warn, "p": None, "st": None, "u": None, "copy": None, "open": w.open_loss(snap) if eq > 0 else 0.0}
    if eq < c["min_equity"]:
        no.append(f"hesabı boş sayılır ({w.usd(eq)})")
    if d["open"] <= c["open_loss"]:
        no.append(f"şu an açık zararı bakiyesinin {pc(d['open'])} kadarı")
    p = d["p"] = W.profile(pf, now_ms)
    if p is None:
        no.append("kâr geçmişi yok")
    else:
        for bad, t in ((p["hist"] < c["min_history_days"], f"geçmişi çok kısa ({p['hist']} gün)"),
                       (p["r90"] < c["min_ret_90"], f"son 3 ay getirisi düşük ({w.pct(p['r90'])})"),
                       (p["r30"] < c["min_ret_30"], f"son 1 ayda zararda ({w.pct(p['r30'])})"),
                       (not p["weeks"][1] or p["weeks"][0] / p["weeks"][1] < c["min_weeks"], f"kârı istikrarlı değil, haftaların yarısından azı kârlı ({p['weeks'][0]}/{p['weeks'][1]})"),
                       (p["dd90"] > c["max_dd90"], f"son 3 ayda tepeden {pc(p['dd90'])} düşmüş"),
                       (p["wm"] < c["worst_month"], f"bir ayda −{pc(p['wm'])} düşmüş")):
            if bad:
                no.append(t)
    start = now_ms - 90 * W.DAY
    fills = W.read_fills(api, a, start, now_ms, c)
    if fills is None:
        no.append(f"çok sık açıp kapatıyor (ayda {c['max_opens_month']}'tan fazla ya da çok küçük parçalarla), kopyalanamaz")
        return d
    eqf = W.equity_at(pf)
    if not fills or not eqf:
        no.append("son 3 ayda hiç işlem yapmamış")
        return d
    st = d["st"] = W.style(fills, eqf, start, now_ms)
    quick = st["hold"] is not None and st["hold"] < c["min_hold_h"] and st["opens"] > c["rare_opens_month"]
    for bad, t in ((st["last"] > c["max_inactive_days"], "son 3 ayda yeni pozisyon açmamış" if st["last"] > 900 else f"{st['last']:.0f} gündür yeni pozisyon açmamış"),
                   (st["opens"] > c["max_opens_month"], f"çok sık açıp kapatıyor (ayda {st['opens']:.0f})"),
                   (quick, "pozisyonları çok kısa tutuyor (yarısı 1 saatten az)"),
                   (st["n"] < c["min_closed"], f"çok az işlem kapatmış ({st['n']})"),
                   (st["n"] >= c["min_closed"] and st["w"] / st["n"] < c["min_win"], f"kazanma oranı düşük ({st['w']}/{st['n']})"),
                   (st["n"] and st["net"] <= 0, f"kapattığı işlemler toplamda zararda ({w.usd(st['net'], True)})")):
        if bad:
            no.append(t)
    gap = W.missing_share(fills)
    if gap <= c["max_missing"]:
        d["copy"] = W.copy_test(fills, pf, start, now_ms, api.mids(), c["cost"])[0]
        if d["copy"] <= 0:
            no.append(f"kopyalasaydık kazandırmazdı ({w.pct(d['copy'])})")
    u = d["u"] = W.upnl_track(fills, snap, eqf, api.candles, start, now_ms, c) if eq >= c["min_equity"] else None
    if u is None:
        warn.append("UPNL geçmişi ölçülemedi")
    else:
        for bad, t in ((u["pos"] < c["min_upnl_share"], f"UPNL'si çoğunlukla ekside (artıda yalnızca {pc(u['pos'])})"),
                       (u["min"] < c["worst_upnl"], f"UPNL'si bir ara −{pc(u['min'])} olmuş"),
                       (u["deep"] >= c["max_deep_hours"], f"{u['deep'] / 24:.0f} gün aralıksız %10'dan derin zararda beklemiş")):
            if bad:
                no.append(t)
    if p and not no:                                     # ❌ ise ince uyarılara gerek yok
        cross, iso, _ = R.liquidation_risk(snap, 0.10)
        m = {"u": u or {"pos": 1, "min": 0, "deep": 0, "c": None, "s": None}, "open": d["open"], "w": st["w"], "n": st["n"], "opens": st["opens"],
             "r90": p["r90"], "copy": d["copy"], "best": st["best"], "wm": p["wm"], "hist": p["hist"], "peak": st["peak"],
             "npos": sum(q["value"] >= 100 for q in snap["positions"].values()), "lev": R.account_leverage(snap), "near": bool(cross) or iso > 0.10}
        warn += W.warnings(m, c)
    return d


def report(d: dict, state: dict) -> str:
    a, p, st, u, snap = d["a"], d["p"], d["st"], d["u"], d["snap"]
    sign = lambda v: w.pct(v) if abs(v) >= 0.0005 else "%0"
    on = (state.get("roles") or {}).get(a, {}).get("role") == "active"
    out = [f"🔎 <b>Trader incelemesi: {w.link(a, a[:6])}</b>" + (" · listende" if on else ""),
           "❌ <b>Uygun değil</b>" if d["no"] else "🟡 <b>Sınırda</b>" if d["warn"] else "✅ <b>Uygun</b>, uyarısı yok"]
    out += [f"• {w.e(t[0].upper() + t[1:])}" for t in d["no"] + d["warn"]]
    pos = sorted(((k, q) for k, q in snap["positions"].items() if q["value"] >= 10), key=lambda x: -x[1]["value"])
    out += ["", "<b>Son 3 ay</b>"]
    if p:
        out.append(f"Getiri: {sign(p['r90'])} (son 1 ay {sign(p['r30'])})")
        out.append(f"Kârlı hafta: {p['weeks'][0]}/{p['weeks'][1]} · en kötü ayı {sign(min(0, p['wm']))} · geçmişi {p['hist'] / 30.4:.0f} ay")
    if st and st["n"]:
        out.append(f"Kazanma: {st['w']}/{st['n']} (%{st['w'] / st['n'] * 100:.0f}) · net {w.usd(st['net'], True)}")
    if st:
        out.append(f"Ayda yaklaşık {max(1, round(st['opens']))} poz açıyor" + (f", yarısını {st['hold']:.0f} saatten uzun tutuyor" if st["hold"] and st["hold"] >= 1 else "")
                   + (f" · son açılış {'bugün' if st['last'] < 1 else format(st['last'], '.0f') + ' gün önce'}" if st["last"] < 900 else ""))
    if u:
        out.append(f"UPNL: sürenin %{u['pos'] * 100:.0f} kadarında artıda, en kötü {sign(u['min'])}")
    if d["copy"] is not None:
        out.append(f"Kopyalasaydık: {sign(d['copy'])} (masraf dahil)")
    out += ["", f"<b>Şu an</b>\nBakiye {w.usd(d['eq'])} · kaldıraç {R.account_leverage(snap):.1f}x · açık kâr/zarar {sign(d['open'])} · {len(pos)} pozisyon"]
    for k, q in pos[:6]:
        mark = q["value"] / abs(q["szi"])
        ret = f" · girişine göre {sign((mark / q['entry'] - 1) * (1 if q['szi'] > 0 else -1))}" if q.get("entry") else ""
        out.append(f"• {w.e(k.split(':')[-1])} {w.side(q['szi'])} {w.usd(q['value'])} · giriş {w.px(q['entry'])} · {q['lev']:g}x{ret}")
    if len(pos) > 6:
        out.append(f"… ve {len(pos) - 6} pozisyon daha")
    return "\n".join(out + ["", w.DISCLAIMER])


def main() -> int:
    addrs = list(dict.fromkeys(a.lower() for a in re.findall(r"0x[0-9a-fA-F]{40}(?![0-9a-fA-F])", os.environ.get("ADRES", "") + " " + " ".join(sys.argv[1:]))))[:MAX]
    if not addrs:
        print("ADRES verilmedi")
        return 1
    cfg = w.load_json(w.CONFIG_PATH, None) or {}
    state = w.load_json(w.STATE_PATH, {}) or {}
    token, chat = os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    tg = w.Telegram(token, chat) if token and chat else None
    api, c = make_api(cfg.get("dexes") or [""]), W.merged(cfg)
    OUT.mkdir(exist_ok=True)
    for a in addrs:
        try:
            d = measure(api, a, c, int(time.time() * 1000))
            text = report(d, state)
        except Exception as ex:
            d, text = {"a": a, "error": str(ex)}, f"⚠️ {a[:6]} incelenemedi: {w.e(str(ex)[:200])}\nBirkaç dakika sonra yeniden dene."
        plain = re.sub(r"<[^>]+>", "", text)
        print(plain + "\n")
        (OUT / f"{a}.txt").write_text(plain, encoding="utf-8")
        (OUT / f"{a}.json").write_text(json.dumps(d, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
        if tg:
            tg.send(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
