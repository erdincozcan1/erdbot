/**
 * Hyperliquid takip botu — anlık komut yanıtlayıcı (Cloudflare Worker)
 *
 * Telegram'da /durum veya /rapor yazınca birkaç saniye içinde cevap verir.
 * GitHub deposundaki hl_state.json ve hl_traders.json dosyalarını okur,
 * açık sanal pozisyonları Hyperliquid'in o anki fiyatlarıyla değerler.
 * Hiç işlem açmaz; sadece okur ve mesaj gönderir.
 *
 * Gerekli değişkenler (Cloudflare → Worker → Settings → Variables and Secrets):
 *   TELEGRAM_BOT_TOKEN   Telegram bot token'ı
 *   TELEGRAM_CHAT_ID     senin chat ID'n (yalnızca bu sohbete cevap verilir)
 *   GITHUB_REPO          "kullaniciadi/depoadi"
 *   GITHUB_TOKEN         depo özel (private) ise: yalnızca o depoda "Contents: Read-only" yetkili token
 *   WEBHOOK_SECRET       kendi belirlediğin uzun rastgele bir kelime (ör. 30+ harf/rakam)
 *   GITHUB_DISPATCH      "1" ise: Cron tetikleyicisi her çalıştığında GitHub botunu başlatır
 *                        (token'ın "Actions: Read and write" yetkisi de olmalı)
 *   PANEL_KEY            tarayıcı paneli için anahtar (https://<worker-adresi>/panel); boşsa panel kapalı
 *
 * Güvenilir 5 dakikalık çalışma için: Worker → Settings → Trigger events → Cron → "her 5 dakikada bir" (ifade: yıldız-bölü-5 ve dört yıldız)
 *
 * Kurulumdan sonra bir kez tarayıcıda aç:  https://<worker-adresi>/setup?key=<WEBHOOK_SECRET>
 */

const HL_API = "https://api.hyperliquid.xyz/info";
const DISCLAIMER = "<i>Simülasyondur, yatırım tavsiyesi değildir.</i>";

export default {
  // Cron tetikleyicisi: GitHub'ın kendi zamanlayıcısı güvenilir olmadığı için botu buradan başlatır
  async scheduled(event, env, ctx) {
    env = clean(env);
    if (env.GITHUB_DISPATCH !== "1") return;
    ctx.waitUntil(dispatchWorkflow(env));
  },

  async fetch(request, env) {
    env = clean(env);
    const url = new URL(request.url);

    // Teşhis sayfası: ayarların ve Telegram bağlantısının durumunu gösterir (token'ları göstermez)
    if (request.method === "GET" && url.pathname === "/check") {
      if (!env.WEBHOOK_SECRET || url.searchParams.get("key") !== env.WEBHOOK_SECRET) {
        return new Response("Yetkisiz", { status: 403 });
      }
      const out = { ayarlar: {}, beklenen_webhook: `${url.origin}/telegram` };
      for (const k of ["TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "GITHUB_REPO", "GITHUB_TOKEN", "GITHUB_DISPATCH", "WEBHOOK_SECRET", "PANEL_KEY"]) {
        out.ayarlar[k] = env[k] ? "var" : "EKSİK";
      }
      out.ayarlar.TELEGRAM_CHAT_ID_degeri = env.TELEGRAM_CHAT_ID || null;
      out.ayarlar.GITHUB_REPO_degeri = env.GITHUB_REPO || null;
      try {
        const me = await tg(env, "getMe", {});
        out.telegram_token = me.ok ? `geçerli (@${me.result.username})` : `GEÇERSİZ: ${me.description}`;
        const wh = await tg(env, "getWebhookInfo", {});
        if (wh.ok) {
          const w = wh.result;
          out.webhook = {
            adres: w.url || "(ayarlanmamış — /setup sayfasını aç)",
            dogru_adres_mi: w.url === `${url.origin}/telegram`,
            bekleyen_mesaj: w.pending_update_count,
            son_hata: w.last_error_message || "yok",
            son_hata_zamani: w.last_error_date ? new Date(w.last_error_date * 1000).toISOString() : null,
          };
        }
      } catch (e) { out.telegram_token = "Telegram'a ulaşılamadı: " + String(e); }
      try {
        await loadRepo(env);
        out.github = "dosyalar okunabiliyor";
      } catch (e) { out.github = "HATA: " + String(e); }
      // Botu başlatma yetkisini dener (başarılıysa GitHub'da bir çalışma başlar)
      out.GITHUB_DISPATCH_degeri = env.GITHUB_DISPATCH || null;
      try {
        const st = await dispatchWorkflow(env);
        out.bot_baslatma = st === 204 ? "çalışıyor: GitHub'da yeni bir çalışma başlatıldı"
          : st === 403 ? "HATA 403: GITHUB_TOKEN'da 'Actions: Read and write' yetkisi yok"
          : st === 401 ? "HATA 401: GITHUB_TOKEN hatalı veya süresi dolmuş"
          : st === 404 ? "HATA 404: depo adı yanlış ya da token'a bu depo seçilmemiş"
          : st === 422 ? "HATA 422: iş akışı dosyası (hl_watch.yml) veya 'main' dalı bulunamadı"
          : "HATA " + st;
      } catch (e) { out.bot_baslatma = "HATA: " + String(e); }
      out.not = "5 dakikalık otomatik başlatma için ayrıca Settings → Trigger events bölümünde '*/5 * * * *' Cron Trigger'ı ekli olmalı ve GITHUB_DISPATCH = 1 olmalı.";
      return new Response(JSON.stringify(out, null, 2), { headers: { "content-type": "application/json; charset=utf-8" } });
    }

    // Tek seferlik kurulum: Telegram webhook'unu bu Worker'a yönlendirir
    if (request.method === "GET" && url.pathname === "/setup") {
      if (!env.WEBHOOK_SECRET || url.searchParams.get("key") !== env.WEBHOOK_SECRET) {
        return new Response("Yetkisiz", { status: 403 });
      }
      const r = await tg(env, "setWebhook", {
        url: `${url.origin}/telegram`,
        secret_token: env.WEBHOOK_SECRET,
        allowed_updates: ["message"],
        drop_pending_updates: true,
      });
      return new Response(JSON.stringify(r, null, 2), { headers: { "content-type": "application/json" } });
    }

    // Panel: tarayıcıdan açılan arayüz ve verisi (PANEL_KEY ile korunur)
    if (request.method === "GET" && url.pathname === "/panel") {
      return new Response(PANEL_HTML, { headers: { "content-type": "text/html; charset=utf-8", "cache-control": "no-store",
        "x-robots-tag": "noindex", "referrer-policy": "no-referrer" } });
    }
    if (request.method === "GET" && url.pathname === "/panel/data") {
      if (!env.PANEL_KEY) return json({ error: "Panel kapalı: Cloudflare'de PANEL_KEY değişkenini ekle." }, 403);
      if (request.headers.get("x-panel-key") !== env.PANEL_KEY) return json({ error: "Anahtar yanlış." }, 403);
      try {
        const { cfg, state } = await loadRepo(env);
        if (!state) return json({ error: "Henüz kayıt yok. GitHub'daki bot ilk kez çalıştıktan sonra tekrar dene." }, 404);
        normalize(state, cfg);
        const mids = await fetchMids(cfg.dexes || [""]);
        const candles = await benchCandles(state.history).catch(() => ({}));
        return json(panelData(state, cfg, mids, candles));
      } catch (err) {
        return json({ error: "Veri alınamadı: " + String(err).slice(0, 200) }, 502);
      }
    }

    if (request.method === "POST" && url.pathname === "/telegram") {
      if (request.headers.get("X-Telegram-Bot-Api-Secret-Token") !== env.WEBHOOK_SECRET) {
        return new Response("Yetkisiz", { status: 403 });
      }
      let update;
      try { update = await request.json(); } catch { return new Response("ok"); }
      const msg = update.message || {};
      const chatId = String((msg.chat || {}).id || "");
      const text = String(msg.text || "").trim().split("@")[0].toLowerCase();
      if (chatId !== String(env.TELEGRAM_CHAT_ID)) {
        console.log("Başka bir sohbetten mesaj geldi, yok sayıldı. Gelen chat id:", chatId);
        return new Response("ok");
      }
      if (!text.startsWith("/")) return new Response("ok");

      try {
        if (text === "/durum" || text === "/rapor" || text === "/gozlem" || text === "/gözlem" || text === "/adaylar") {
          const { cfg, state } = await loadRepo(env);
          if (!state) {
            await send(env, "Henüz kayıt yok. GitHub'daki bot ilk kez çalıştıktan sonra tekrar dene.");
          } else {
            normalize(state, cfg);
            const mids = await fetchMids(cfg.dexes || [""]);
            if (text === "/durum") await send(env, summaryText(state, cfg, mids, "Anlık durum") + "\n\n" + DISCLAIMER);
            else if (text === "/rapor") await send(env, weeklyText(state, cfg, mids));
            else if (text === "/adaylar") await send(env, candidatesText(state));
            else await send(env, benchText(state, mids));
          }
        } else {
          await send(env, "Komutlar: /durum · /rapor · /gozlem · /adaylar\nCevaplar birkaç saniye içinde gelir. " +
                          "Trader hareketleri GitHub botu tarafından birkaç dakikada bir işlenir.");
        }
      } catch (err) {
        await send(env, "⚠️ Veri alınamadı: " + esc(String(err).slice(0, 200)));
      }
      return new Response("ok");
    }

    return new Response("Hyperliquid takip botu çalışıyor.");
  },
};

// ------------------------------------------------------------------ yardımcılar

async function dispatchWorkflow(env) {
  const r = await fetch(`https://api.github.com/repos/${env.GITHUB_REPO}/actions/workflows/hl_watch.yml/dispatches`, {
    method: "POST",
    headers: {
      "Authorization": `Bearer ${env.GITHUB_TOKEN}`,
      "Accept": "application/vnd.github+json",
      "X-GitHub-Api-Version": "2022-11-28",
      "User-Agent": "hl-watch-worker",
    },
    body: JSON.stringify({ ref: "main" }),
  });
  if (r.status !== 204) console.log("GitHub tetikleme başarısız:", r.status, await r.text());
  return r.status;
}

// Ayarlara yanlışlıkla eklenen boşluk/satır sonlarını temizler (en sık hata sebebi)
function clean(env) {
  const out = {};
  for (const [k, v] of Object.entries(env)) out[k] = typeof v === "string" ? v.trim() : v;
  return out;
}

function esc(s) { return String(s).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;"); }

function usd(x, sign = false) {
  const s = sign && x > 0 ? "+" : x < 0 ? "−" : "";
  const a = Math.abs(x);
  const f = (v, d) => v.toLocaleString("en-US", { minimumFractionDigits: d, maximumFractionDigits: d });
  if (a >= 1e6) return `${s}${f(a / 1e6, 2)}M$`;
  if (a >= 1e4) return `${s}${f(a / 1e3, 1)}K$`;
  return `${s}${f(a, 2)}$`;
}

function pct(x) { return `${x > 0 ? "+" : x < 0 ? "−" : ""}%${(Math.abs(x) * 100).toFixed(1)}`; }

function side(s) { return s > 0 ? "LONG" : "SHORT"; }

async function tg(env, method, body) {
  const r = await fetch(`https://api.telegram.org/bot${env.TELEGRAM_BOT_TOKEN}/${method}`, {
    method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify(body),
  });
  return r.json();
}

async function send(env, text) {
  for (let i = 0; i < text.length; i += 3900) {
    await tg(env, "sendMessage", {
      chat_id: env.TELEGRAM_CHAT_ID, text: text.slice(i, i + 3900),
      parse_mode: "HTML", disable_web_page_preview: true,
    });
  }
}

async function ghFile(env, path) {
  const headers = { "Accept": "application/vnd.github.raw+json", "User-Agent": "hl-watch-worker" };
  if (env.GITHUB_TOKEN) headers["Authorization"] = `Bearer ${env.GITHUB_TOKEN}`;
  const r = await fetch(`https://api.github.com/repos/${env.GITHUB_REPO}/contents/${path}`, { headers });
  if (r.status === 404) return null;
  if (!r.ok) throw new Error(`GitHub ${path}: HTTP ${r.status}`);
  return JSON.parse(await r.text());
}

async function loadRepo(env) {
  const [cfg, state] = await Promise.all([ghFile(env, "hl_traders.json"), ghFile(env, "hl_state.json")]);
  if (!cfg) throw new Error("hl_traders.json depoda bulunamadı");
  return { cfg, state };
}

// Karşılaştırma ölçütleri: Hyperliquid'deki Nasdaq-100 ve altın kontratları (bot saatlik kayda da yazar)
const BENCH = { ndx: "xyz:XYZ100", gold: "xyz:GOLD" };

// Bot bu ölçütleri kaydetmeye başlamadan önceki saatler için Hyperliquid mum verisinden doldurur
async function benchCandles(history) {
  const miss = (history || []).filter(h => h[4] == null || h[5] == null);
  if (!miss.length) return {};
  const start = Date.parse(miss[0][0]) - 2 * 3600e3, end = Date.now();
  const interval = (end - start) / 3600e3 > 4800 ? "4h" : "1h";
  const out = {};
  for (const [k, coin] of Object.entries(BENCH)) {
    try {
      const r = await fetch(HL_API, { method: "POST", headers: { "content-type": "application/json" },
        body: JSON.stringify({ type: "candleSnapshot", req: { coin, interval, startTime: start, endTime: end } }) });
      const j = await r.json();
      if (Array.isArray(j)) out[k] = j.map(c => [Number(c.T || c.t), Number(c.c)]).filter(x => isFinite(x[0]) && x[1] > 0).sort((a, b) => a[0] - b[0]);
    } catch (e) { /* mum verisi alınamazsa yalnızca botun kaydettiği saatler gösterilir */ }
  }
  return out;
}
function priceAt(series, t) {
  if (!series || !series.length || t < series[0][0] - 6 * 3600e3) return null;
  let lo = 0, hi = series.length - 1;
  while (lo < hi) { const mid = (lo + hi + 1) >> 1; if (series[mid][0] <= t) lo = mid; else hi = mid - 1; }
  return series[lo][0] <= t + 3600e3 ? series[lo][1] : null;
}

async function fetchMids(dexes) {
  const out = {};
  for (const dex of dexes) {
    const r = await fetch(HL_API, {
      method: "POST", headers: { "content-type": "application/json" },
      body: JSON.stringify({ type: "allMids", dex }),
    });
    const j = await r.json();
    for (const [k, v] of Object.entries(j || {})) { const n = Number(v); if (isFinite(n)) out[k] = n; }
  }
  return out;
}

// --------------------------------------------- sanal portföy (hl_watcher.py ile aynı)

function subEquity(sub, mids) {
  let upnl = 0;
  for (const [c, p] of Object.entries(sub.positions || {})) upnl += p.sz * ((mids[c] ?? p.entry) - p.entry);
  return sub.capital + sub.realized - sub.fees - (sub.funding || 0) + upnl;
}

// Eski (tek liste) ve yeni (ana kopya + gözlem) durum dosyalarını aynı biçime getirir
function normalize(state, cfg) {
  if ((state.version || 1) < 2) {
    const keep = new Set((cfg.traders || []).filter(t => t.copy !== false).map(t => t.address.toLowerCase()));
    state.subs = Object.fromEntries(Object.entries(state.subs || {}).filter(([a]) => keep.has(a)));
    state.roles = Object.fromEntries((cfg.traders || []).map(t => [t.address.toLowerCase(), { label: t.label, role: "active" }]));
    state.shadow = {};
    state.closed_pnl = 0;
    state._slots = Object.keys(state.subs).length || 1;
  } else {
    state._slots = ((cfg.rotation || {}).slots) || ((state.rotation || {}).slots) || Object.keys(state.subs || {}).length || 1;
  }
  state._per = (cfg.paper_capital_usd || 0) / state._slots;
  state._free = Math.max(0, state._slots - Object.keys(state.subs || {}).length);
}

function labelOf(state, a) { return ((state.roles || {})[a] || {}).label || a.slice(0, 8); }

function totalEquity(state, mids) {
  return Object.values(state.subs).reduce((s, sub) => s + subEquity(sub, mids), 0)
    + (state.closed_pnl || 0) + state._free * state._per;
}

function totalCapital(state) {
  return Object.values(state.subs).reduce((s, x) => s + x.capital, 0) + state._free * state._per;
}

// Haftalık karşılaştırmanın başlangıç değeri. Ayar dosyasında sermaye/yer sayısı değişmiş ama bot henüz
// çalışmamışsa eklenen sermaye kazanç gibi görünmesin: fark tabana eklenir; eski durum dosyasında (önceki
// sermaye kayıtlı değilse) rakam hiç gösterilmez.
function weekBase(state, cfg) {
  const last = (state.last_report || {}).equity;
  if (!last) return null;
  const rs = state.rotation || {};
  const cap = totalCapital(state);
  if (rs.cap_total != null) return last + (cap - rs.cap_total);
  const sig = rs.cap_sig;
  if (Array.isArray(sig) && (sig[0] !== (cfg.paper_capital_usd || 0) || sig[1] !== state._slots)) return null;
  return last;
}

function maxDrawdown(history, current) {
  let peak = 0, mdd = 0;
  for (const v of [...(history || []).map(h => h[1]), current]) {
    peak = Math.max(peak, v);
    if (peak > 0) mdd = Math.max(mdd, 1 - v / peak);
  }
  return mdd;
}

function daysSince(iso) { return iso ? (Date.now() - Date.parse(iso)) / 864e5 : 0; }

function summaryText(state, cfg, mids, title) {
  const subs = Object.values(state.subs);
  const cap = totalCapital(state);
  const eq = totalEquity(state, mids);
  const realized = subs.reduce((s, x) => s + x.realized, 0);
  const fees = subs.reduce((s, x) => s + x.fees, 0);
  const funding = subs.reduce((s, x) => s + (x.funding || 0), 0);
  const upnl = subs.reduce((s, x) => s + subEquity(x, mids) - x.capital - x.realized + x.fees + (x.funding || 0), 0);
  const rows = Object.entries(state.subs).map(([addr, s]) => {
    const se = subEquity(s, mids);
    const poss = Object.entries(s.positions || {}).map(([c, p]) => `${c} ${side(p.sz)}`).join(", ") || "pozisyon yok";
    return [se / s.capital - 1, `• ${esc(labelOf(state, addr))}: ${usd(se)} (${pct(se / s.capital - 1)}) · ` +
                                `${s.trades} işlem, ${s.skipped} atlanan · ${esc(poss)}`];
  }).sort((a, b) => b[0] - a[0]).map(r => r[1]);
  const lines = [
    `📊 <b>${title}</b>`,
    `Başlangıç ${esc(String(state.started).slice(0, 10))} · sermaye ${usd(cap)}`,
    `<b>Sanal portföy: ${usd(eq)} (${pct(eq / cap - 1)})</b>`,
    `Gerçekleşen ${usd(realized, true)} · açık ${usd(upnl, true)} · ücret ${usd(-fees)} · fonlama ${usd(-funding, true)}`,
  ];
  if (state.closed_pnl) lines.push(`Listeden çıkarılanların sonucu: ${usd(state.closed_pnl, true)}`);
  if (state._free) lines.push(`Boş yer: ${state._free} (nakit bekliyor)`);
  lines.push(`En büyük düşüş: ${pct(-maxDrawdown(state.history, eq))}`, "", `<b>Ana kopya (${subs.length})</b>`, ...rows);
  const nb = Object.keys(state.shadow || {}).length;
  if (nb) lines.push("", `Gözlemde ${nb} trader (ayrıntı: /gozlem)`);
  lines.push("", "<i>Fiyatlar anlık; son işlemler birkaç dakika gecikmeli işlenir.</i>");
  return lines.join("\n");
}

function benchText(state, mids) {
  const sh = Object.entries(state.shadow || {});
  if (!sh.length) return "👁 Gözlem listesi boş.";
  const rows = sh.map(([a, s]) => {
    const r = subEquity(s, mids) / s.capital - 1;
    const role = (state.roles || {})[a] || {};
    return [r, `• ${esc(labelOf(state, a))}: gölge ${pct(r)} · ${daysSince(role.since).toFixed(0)} gün gözlemde`];
  }).sort((a, b) => b[0] - a[0]).map(x => x[1]);
  return "👁 <b>Gözlem listesi</b> (gölge portföy: kopyalansaydı ne olurdu; ana portföye katılmaz)\n" + rows.join("\n") +
         "\n\n<i>Geri dönüş için: en az 42 gün gözlem, gölge portföy +%5 üstü, risk işareti yok. Kararı her sabah bot verir.</i>";
}

function candidatesText(state, limit = 15) {
  const c = state.candidates || {};
  if (!c.total && !c.last_finished_ms) return "📚 Aday veritabanı henüz oluşturuluyor. İlk tam tarama yaklaşık 1 gün sürer.";
  const lines = ["📚 <b>Aday veritabanı</b>"];
  if (c.last_finished_ms) {
    const d = new Date(c.last_finished_ms).toLocaleString("tr-TR", { timeZone: "Europe/Istanbul", day: "2-digit", month: "2-digit", hour: "2-digit", minute: "2-digit" });
    lines.push(`Son tam tarama: ${d} · ${c.n_ranked || 0} uygun aday`);
  }
  if (c.phase === "scan") lines.push(`Tarama sürüyor: ${(c.scanned || 0).toLocaleString("en-US")}/${(c.total || 0).toLocaleString("en-US")} hesap`);
  else if (c.phase === "deep") lines.push(`Ayrıntılı inceleme sürüyor: ${c.deep_done}/${c.deep_total} hesap`);
  const top = c.top || [];
  if (!top.length) lines.push("Henüz sıralama yok (ilk tarama bitince oluşur).");
  top.slice(0, limit).forEach((x, i) => {
    const role = ((state.roles || {})[x.a] || {}).role;
    const tag = role === "active" ? " · <b>ana kopyada</b>" : role === "bench" ? " · gözlemde" : "";
    lines.push(`${i + 1}. <a href="https://hyperdash.com/address/${x.a}">${x.a.slice(0, 6)}</a>${tag}\n   ${esc(x.desc || "")}`);
  });
  lines.push("\n<i>Kadroda yer açıldığında bot önce bu listeye bakar; seçmeden önce güncel veriyle yeniden kontrol eder.</i>");
  return lines.join("\n");
}

function weeklyText(state, cfg, mids) {
  const eq = totalEquity(state, mids);
  const last = weekBase(state, cfg) || eq;
  let text = summaryText(state, cfg, mids, "Rapor");
  const btcLast = (state.last_report || {}).btc, btcNow = mids.BTC;
  const bench = btcLast && btcNow ? ` · BTC ${pct(btcNow / btcLast - 1)}` : "";
  text = text.replace("\n", `\nBu hafta: ${pct(eq / last - 1)}${bench}\n`);
  const weekAgo = Date.now() - 7 * 864e5;
  const ch = (((state.rotation || {}).changes) || []).filter(c => Date.parse(c[0]) >= weekAgo);
  if (ch.length) {
    const kinds = { risk: "risk", perf: "performans", swap: "yer değiştirme", "swap-in": "yer değiştirme",
                    promote: "geri döndü", new: "yeni aday", manual: "elle", remove: "silindi" };
    text += "\n\n<b>Bu haftaki kadro değişiklikleri</b>\n" +
      ch.map(c => `• ${c[0].slice(5, 10)} ${esc(c[3] || labelOf(state, c[2]))}: ${kinds[c[1]] || c[1]}`).join("\n");
  }
  if (Object.keys(state.shadow || {}).length) text += "\n\n" + benchText(state, mids);
  return text + "\n\n" + DISCLAIMER;
}

// ------------------------------------------------------------------ panel

function json(obj, status = 200) {
  return new Response(JSON.stringify(obj), { status, headers: { "content-type": "application/json; charset=utf-8", "cache-control": "no-store" } });
}

function styleName(h) { return h == null ? null : h < 8 ? "hızlı" : h < 72 ? "swing" : "pozisyon"; }

// Risk grubu: botun aday kurallarıyla aynı eşikler (hl_rotation.py DEFAULTS.discovery)
function riskGroup(m, cfg) {
  const d = Object.assign({ worst_month: -0.40, min_profitable_share: 0.60, core_worst_month: -0.15, core_min_profitable_share: 0.70,
                            min_history_days: 365 }, ((cfg.rotation || {}).discovery) || {});
  if (m.worst_month == null || m.profitable_share == null) return null;
  if ((m.history_days || 0) < d.min_history_days) return "dışında";
  if (m.worst_month >= d.core_worst_month && m.profitable_share >= d.core_min_profitable_share) return "çekirdek";
  if (m.worst_month >= d.worst_month && m.profitable_share >= d.min_profitable_share) return "geniş";
  return "dışında";
}

// Kopya büyüklüğü çarpanı (hl_watcher.size_mult ile aynı)
function sizeMult(m, snap, cfg) {
  const tv = cfg.size_target_vol, vol = (m || {}).vol_12m;
  if (!tv || !vol || vol <= 0) return 1;
  let k = Math.min(Math.max(tv / vol, 1), cfg.size_max_mult ?? 3);
  const eq = (snap || {}).equity || 0;
  const lev = eq > 0 ? Object.values((snap || {}).positions || {}).reduce((t, p) => t + p.value, 0) / eq : 0;
  if (lev > 0) k = Math.min(k, Math.max(1, (cfg.size_lev_cap ?? 5) / lev));
  return k;
}

// Sinyal ekranı: aktif trader'ların kendi hesaplarındaki pozisyonlar (botun son okuduğu haliyle, fiyatlar anlık)
// ve sinyal karnesi. Eşikler hl_watcher.py CONSENSUS_DEFAULTS ile aynıdır; ayarda "consensus" varsa o geçerlidir.
function signalData(state, cfg, mids) {
  const al = Object.assign({ min_traders: 3, strong_ratio: 2, strong_share: 0.05, high_lev: 10, card_cost: 0.0029, min_usd: 100,
                              size_balance: 10000, size_cap: 0.15, size_lev: 3, size_min: 0.02, size_big: 0.10 }, cfg.consensus || {});
  const sg = state.signals || {}, small = new Set(sg.small || []), list = [];
  for (const [a, r] of Object.entries(state.roles || {})) {
    if (r.role !== "active") continue;
    const s = (state.snapshots || {})[a];
    if (!s) continue;
    for (const [c, p] of Object.entries(s.positions || {})) {
      const k = a + "|" + c;
      if (!p.szi || small.has(k) || (!sg.pos && p.value < al.min_usd)) continue;
      const mark = mids[c] ?? p.value / Math.abs(p.szi), value = Math.abs(p.szi) * mark, mem = (sg.pos || {})[k];
      list.push({ a, c, coin: c.split(":").pop(), xyz: c.includes(":"), side: p.szi > 0 ? "L" : "S", value, entry: p.entry, mark,
                  ret: p.entry ? (mark / p.entry - 1) * Math.sign(p.szi) : 0, pnl: p.szi * (mark - p.entry), lev: p.lev || 1,
                  mg: s.equity > 0 ? (p.margin || p.value / (p.lev || 1)) / s.equity : null, sh: s.equity > 0 ? value / s.equity : null,
                  t: mem && mem[1] ? mem[1] : null,
                  nw: !!(sg.since && mem && mem[1] >= sg.since), tr: k in (sg.told || {}) });
    }
  }
  const card = sg.card || null;
  const live = (x) => { const [c, sd] = x.k.split("|"), m = mids[c]; return m ? (m / x.p - 1) * (sd === "L" ? 1 : -1) : x.l; };
  return { list, rules: al, since: sg.since || null, card: card ? { open: card.open.map(x => ({ ...x, l: live(x) })), hist: card.hist.slice(-200) } : null,
           weekly: state.weekly ? { sent: state.weekly.sent || null } : null };
}

function panelData(state, cfg, mids, candles) {
  const pos = (s) => Object.entries(s.positions || {}).map(([c, p]) => {
    const m = mids[c] ?? p.entry;
    return { coin: c.replace("xyz:", ""), xyz: c.startsWith("xyz:"), side: p.sz > 0 ? "LONG" : "SHORT", sz: Math.abs(p.sz), entry: p.entry, mark: m,
             value: Math.abs(p.sz) * m, pnl: p.sz * (m - p.entry), pnl_pct: p.entry ? (m / p.entry - 1) * Math.sign(p.sz) : 0 };
  });
  const met = (a) => {
    const m = (state.metrics || {})[a];
    if (!m) return null;
    return { style: styleName(m.median_hold_h), hold_h: m.median_hold_h, window_days: m.window_days, ret_window: m.ret_window,
             ret_365: m.ret_365, ret_90: m.ret_90 ?? null, dd_30: m.dd_30 ?? null, dd_now: m.dd_now, profitable_share: m.profitable_share, worst_month: m.worst_month,
             months: m.months, history_days: m.history_days, sharpe: m.sharpe ?? null, group: riskGroup(m, cfg),
             trader_ret_since: m.since && m.since === (((state.roles || {})[a] || {}).since) ? m.trader_ret_since : null };
  };
  const row = (a, s) => {
    const r = (state.roles || {})[a] || {};
    const se = subEquity(s, mids);
    return { a, label: r.label || a.slice(0, 8), since: r.since || null, source: r.source || "config", pin: !!r.pin,
             capital: s.capital, equity: se, ret: s.capital ? se / s.capital - 1 : 0, trades: s.trades, skipped: s.skipped,
             realized: s.realized, fees: s.fees, funding: s.funding || 0, delay: s.delay || null, positions: pos(s), metrics: met(a),
             trader_equity: ((state.snapshots || {})[a] || {}).equity ?? null,
             mult: sizeMult((state.metrics || {})[a], (state.snapshots || {})[a], cfg), moves: (state.watch_events || {})[a] || 0 };
  };
  const subs = Object.values(state.subs || {});
  const eq = totalEquity(state, mids), cap = totalCapital(state);
  candles = candles || {};
  const hist = (state.history || []).slice(-2500).map(h => {
    const t = Date.parse(h[0]);
    return [h[0], h[1], h[2] ?? null, h[3] ?? null, h[4] ?? priceAt(candles.ndx, t), h[5] ?? priceAt(candles.gold, t)];
  });
  const last = weekBase(state, cfg);
  return {
    signals: signalData(state, cfg, mids),
    meta: { started: state.started, last_run: state.last_run || (hist.length ? hist[hist.length - 1][0] : null),
            slots: state._slots, per_slot: state._per, free: state._free, max_leverage: cfg.max_leverage ?? 5,
            max_wide: (((cfg.rotation || {}).discovery) || {}).max_wide ?? 4, fee_pct: cfg.fee_pct ?? 0.095, min_order_usd: cfg.min_order_usd ?? 10, now: new Date().toISOString() },
    summary: { equity: eq, capital: cap, ret: cap ? eq / cap - 1 : 0, week_ret: last ? eq / last - 1 : null,
               mdd: maxDrawdown(state.history, eq),
               realized: subs.reduce((t, x) => t + x.realized, 0), fees: subs.reduce((t, x) => t + x.fees, 0),
               funding: subs.reduce((t, x) => t + (x.funding || 0), 0),
               upnl: subs.reduce((t, x) => t + subEquity(x, mids) - x.capital - x.realized + x.fees + (x.funding || 0), 0),
               delay: subs.reduce((t, x) => x.delay ? { cost: t.cost + x.delay.cost, ntl: t.ntl + x.delay.ntl, n: t.n + x.delay.n } : t, { cost: 0, ntl: 0, n: 0 }),
               closed_pnl: state.closed_pnl || 0, btc: mids.BTC || null,
               ndx: mids[BENCH.ndx] || null, gold: mids[BENCH.gold] || null, btc_week: (state.last_report || {}).btc || null },
    history: hist,
    traders: Object.entries(state.subs || {}).map(([a, s]) => row(a, s)).sort((x, y) => y.ret - x.ret),
    bench: Object.entries(state.shadow || {}).map(([a, s]) => row(a, s)).sort((x, y) => y.ret - x.ret),
    changes: (((state.rotation || {}).changes) || []).slice(-80).reverse().map(c => ({ t: c[0], kind: c[1], a: c[2], label: c[3] || null })),
    closed: (state.closed || []).slice(-40).reverse(),
    candidates: state.candidates || null,
    discovery: (state.rotation || {}).discovery ? { checked: state.rotation.discovery.checked || 0,
                 left: (state.rotation.discovery.queue || []).length } : null,
  };
}

const PANEL_HTML = String.raw`<!doctype html>
<html lang="tr">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="robots" content="noindex">
<title>Astral</title>
<link rel="icon" type="image/png" href="data:image/png;base64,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">
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Familjen+Grotesk:wght@500;600;700&family=IBM+Plex+Sans:wght@400;500;600&display=swap">
<style>
/* Ana ekran bir terazi: ortada parite, solda short açanlar, sağda long açanlar.
   Altın yalnızca güçlü sinyal (ve logo) için kullanılır. */
:root {
  --bg: #e8edf5; --surface: #ffffff; --sunk: #f3f6fa; --ink: #17213a; --muted: #56617a; --line: #d3dbe8;
  --gold: #8f6410; --gold-fill: #e3b44e; --gold-soft: #fbf1d8;
  --up: #0f7a57; --down: #bf3f2b; --up-soft: #dff1ea; --down-soft: #fae5e0; --warn: #9a5b00; --warn-soft: #fbeed7;
  --accent: #2d4a86; --accent-soft: #e2e9f6;
  --c-btc: #6d7890; --c-ndx: #3d6fd1; --c-gold: #b8860b;
  --f-head: "Familjen Grotesk", "Helvetica Neue", Arial, sans-serif;
  --f-body: "IBM Plex Sans", system-ui, -apple-system, "Segoe UI", sans-serif;
  color-scheme: light;
}
@media (prefers-color-scheme: dark) {
  :root { --bg: #111a2e; --surface: #18233d; --sunk: #141e35; --ink: #e9edf6; --muted: #9ca8c1; --line: #2a3757;
    --gold: #edc468; --gold-fill: #e3b44e; --gold-soft: #33301f;
    --up: #56cda1; --down: #f38c79; --up-soft: #17372f; --down-soft: #40252a; --warn: #edb75c; --warn-soft: #3a2f1c;
    --accent: #9db8ef; --accent-soft: #22315a; --c-btc: #a4afc6; --c-ndx: #7ea6f2; --c-gold: #e3b54a; color-scheme: dark; }
}
* { box-sizing: border-box; }
html, body { margin: 0; }
body { background: var(--bg); color: var(--ink); font: 15px/1.5 var(--f-body); font-variant-numeric: tabular-nums;
  padding: env(safe-area-inset-top, 0px) 0 env(safe-area-inset-bottom, 0px); -webkit-font-smoothing: antialiased; }
.wrap { max-width: 1080px; margin: 0 auto; padding-left: max(16px, env(safe-area-inset-left, 0px)); padding-right: max(16px, env(safe-area-inset-right, 0px)); }
a { color: var(--accent); text-underline-offset: 3px; }
button, select, input { font: inherit; color: inherit; }
:focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; border-radius: 4px; }
.up { color: var(--up); } .down { color: var(--down); } .muted { color: var(--muted); } .flat { color: inherit; }
h1, h2, h3 { font-family: var(--f-head); margin: 0; letter-spacing: -0.015em; text-wrap: balance; }
h1 { font-size: clamp(26px, 5vw, 38px); line-height: 1.1; font-weight: 600; }
h2 { font-size: 20px; line-height: 1.25; font-weight: 600; }
h3 { font-size: 16px; line-height: 1.3; font-weight: 600; }
p { margin: 0; }
.note { font-size: 13.5px; color: var(--muted); }

/* Üst bölüm */
.top .wrap { display: grid; grid-template-columns: 1fr auto 1fr; align-items: center; gap: 12px; padding-block: 16px 10px; }
.brand { font: 600 32px/1 var(--f-head); letter-spacing: -0.02em; display: flex; align-items: center; justify-content: center; gap: 10px; }
.brand img { height: 46px; width: auto; }
.fresh { font-size: 13.5px; color: var(--muted); }
.fresh i { display: inline-block; width: 9px; height: 9px; border-radius: 50%; background: var(--up); margin-right: 7px; }
.fresh.stale i { background: var(--warn); } .fresh.dead i { background: var(--down); } .fresh.dead { color: var(--down); }
.btn { border: 1px solid var(--line); background: var(--surface); border-radius: 8px; padding: 8px 14px; cursor: pointer; font-size: 14px; }
.btn:hover { border-color: var(--accent); }
.top .btn { justify-self: end; }
nav.tabs { position: sticky; top: 0; z-index: 5; background: var(--bg); border-bottom: 1px solid var(--line); }
nav.tabs .wrap { display: flex; gap: 4px; overflow-x: auto; scrollbar-width: none; }
nav.tabs .wrap::-webkit-scrollbar { display: none; }
nav.tabs button { flex: 0 0 auto; border: 0; background: none; padding: 12px 12px 10px; font-size: 15px; cursor: pointer; color: var(--muted); border-bottom: 3px solid transparent; }
nav.tabs button:hover { color: var(--ink); }
nav.tabs button[aria-selected="true"] { color: var(--ink); font-weight: 600; border-bottom-color: var(--gold-fill); }
@media (min-width: 720px) { nav.tabs .wrap { justify-content: center; } nav.tabs button { padding-inline: 18px; } }
@media (max-width: 640px) { .brand { font-size: 26px; gap: 7px; } .brand img { height: 36px; } nav.tabs .wrap { gap: 0; justify-content: space-between; } nav.tabs button { font-size: 14.5px; padding-inline: 6px; } .fresh { font-size: 12.5px; line-height: 1.3; } }

main { padding-block: 26px 40px; display: grid; grid-template-columns: minmax(0, 1fr); gap: 30px; }
.lead { display: grid; gap: 8px; max-width: 66ch; }
.lead p { color: var(--muted); font-size: 16px; }
section > header { display: flex; align-items: end; justify-content: space-between; gap: 8px 20px; flex-wrap: wrap; margin-bottom: 10px; }
section > header p { max-width: 68ch; }
.seg { display: inline-flex; border: 1px solid var(--line); border-radius: 8px; overflow: hidden; background: var(--surface); }
.seg button { border: 0; background: none; padding: 7px 13px; font-size: 14px; cursor: pointer; color: var(--muted); }
.seg button + button { border-left: 1px solid var(--line); }
.seg button[aria-pressed="true"] { background: var(--accent-soft); color: var(--ink); font-weight: 600; }

/* Terazi */
.board { background: var(--surface); border: 1px solid var(--line); border-radius: 12px; overflow: hidden; }
.b-head, .b-row > summary { display: grid; grid-template-columns: minmax(0, 1fr) 132px minmax(0, 1fr); align-items: center; }
.b-head { padding: 9px 14px; font-size: 13.5px; font-weight: 600; border-bottom: 1px solid var(--line); background: var(--sunk); }
.b-head span:nth-child(1) { color: var(--down); } .b-head span:nth-child(2) { text-align: center; color: var(--muted); font-weight: 400; } .b-head span:nth-child(3) { color: var(--up); text-align: right; }
.b-row + .b-row { border-top: 1px solid var(--line); }
.b-row > summary { list-style: none; cursor: pointer; padding: 10px 14px; min-height: 62px; }
.b-row > summary::-webkit-details-marker { display: none; }
.b-row > summary:hover { background: var(--sunk); }
.b-row[open] > summary { background: var(--sunk); }
.pan { display: flex; align-items: center; gap: 12px; min-width: 0; } .pan.s { padding-right: 14px; } .pan.l { padding-left: 14px; }
.pan.s { flex-direction: row-reverse; }
.pan .n { font: 600 26px/1 var(--f-head); min-width: 0.7em; text-align: center; flex: none; }
.pan.s .n { color: var(--down); } .pan.l .n { color: var(--up); }
.pan.weak .n { font-size: 18px; opacity: 0.75; } .pan.none .n { visibility: hidden; }
.chips { display: flex; flex-wrap: wrap; gap: 5px; min-width: 0; }
.pan.s .chips { justify-content: flex-end; }
.chip { font-size: 13px; line-height: 1; padding: 5px 7px; border-radius: 6px; border: 1px solid currentColor; white-space: nowrap; }
.pan.s .chip, .chip.s { color: var(--down); } .pan.l .chip, .chip.l { color: var(--up); }
.pan.s .chip.big, .chip.s.big { background: var(--down-soft); font-weight: 600; } .pan.l .chip.big, .chip.l.big { background: var(--up-soft); font-weight: 600; }
.chip i { font-style: normal; } .chip.thin { border-style: dashed; border-color: color-mix(in srgb, currentColor 45%, transparent); }
.pivot { text-align: center; border-inline: 1px solid var(--line); padding-inline: 6px; align-self: stretch; display: flex; flex-direction: column; justify-content: center; min-width: 0; }
.pivot b { font: 600 18px/1.15 var(--f-head); overflow-wrap: anywhere; }
.pivot span { font-size: 13px; color: var(--muted); }
.b-row.star .pivot { background: var(--gold-soft); } .b-row.star .pivot b { color: var(--gold); }
.b-row.star { box-shadow: inset 4px 0 0 var(--gold-fill); }
@media (max-width: 640px) {
  .b-head, .b-row > summary { grid-template-columns: minmax(0, 1fr) 84px minmax(0, 1fr); }
  .b-head { padding-inline: 10px; font-size: 13px; } .b-row > summary { padding: 9px 8px; }
  .pan { gap: 7px; } .pan.s { padding-right: 8px; } .pan.l { padding-left: 8px; } .pan .n { font-size: 22px; } .chip { font-size: 12.5px; padding: 4px 5px; } .pan .chip i { display: none; } .pivot b { font-size: 16px; } .pivot span { font-size: 12px; }
}
.b-body { padding: 14px; display: grid; gap: 12px; border-top: 1px solid var(--line); }
.msg { font-size: 14px; padding: 9px 12px; border-radius: 8px; background: var(--sunk); }
.msg.gold { background: var(--gold-soft); color: var(--ink); } .msg.warn { background: var(--warn-soft); }
.msg b { font-weight: 600; }

/* Tablolar: telefonda her satır kendi etiketli bloğuna döner */
.tb { width: 100%; border-collapse: collapse; font-size: 14px; }
.tb th { text-align: right; font-weight: 400; font-size: 13px; color: var(--muted); padding: 6px 10px; border-bottom: 1px solid var(--line); white-space: nowrap; }
.tb td { text-align: right; padding: 8px 10px; border-bottom: 1px solid var(--line); white-space: nowrap; }
.tb tr:last-child td { border-bottom: 0; }
.tb th:first-child, .tb td:first-child { text-align: left; padding-left: 0; } .tb th:last-child, .tb td:last-child { padding-right: 0; }
.tb td small { color: var(--muted); font-size: 12.5px; }
.sheet { background: var(--surface); border: 1px solid var(--line); border-radius: 12px; padding: 6px 16px; }
@media (max-width: 700px) {
  .tb thead { position: absolute; width: 1px; height: 1px; overflow: hidden; clip-path: inset(50%); }
  .tb tr { display: grid; grid-template-columns: 1fr 1fr; gap: 3px 16px; padding: 10px 0; border-bottom: 1px solid var(--line); }
  .tb tr:last-child { border-bottom: 0; } .tb tbody, .tb { display: block; }
  .tb td { display: flex; justify-content: space-between; gap: 8px; border: 0; padding: 1px 0; font-size: 13.5px; white-space: normal; }
  .tb td::before { content: attr(data-l); color: var(--muted); } .tb td:first-child { grid-column: 1 / -1; font-size: 15px; justify-content: flex-start; } .tb td.lev-hi::before { font-weight: 400; } .tb td:first-child::before { content: none; }
}
.lev-hi { color: var(--warn); font-weight: 600; }
.side { font-size: 13px; font-weight: 600; padding: 2px 7px; border-radius: 5px; }
.side.LONG, .side.L { background: var(--up-soft); color: var(--up); } .side.SHORT, .side.S { background: var(--down-soft); color: var(--down); }

/* "Bir kişi daha" satırları */
.near { display: grid; grid-template-columns: repeat(auto-fill, minmax(250px, 1fr)); gap: 0 28px; }
.near div { display: flex; align-items: baseline; gap: 8px; padding: 8px 0; border-bottom: 1px solid var(--line); font-size: 14px; }
.near b { font-family: var(--f-head); font-size: 16px; font-weight: 600; } .near span:last-child { margin-left: auto; color: var(--muted); font-size: 13px; }
details.help { font-size: 14.5px; } details.help summary { cursor: pointer; color: var(--accent); }
details.help ul { margin: 10px 0 0; padding-left: 20px; display: grid; gap: 7px; max-width: 74ch; }

/* Trader'lar */
.t-row { border-bottom: 1px solid var(--line); } .t-row:last-child { border-bottom: 0; }
.t-row > summary { list-style: none; cursor: pointer; padding: 12px 0; display: grid; gap: 4px 14px; align-items: center;
  grid-template-columns: minmax(150px, 1.7fr) repeat(5, minmax(0, 1fr)) 16px; }
.t-row > summary::-webkit-details-marker { display: none; }
.t-row > summary:hover .id { text-decoration: underline; text-underline-offset: 3px; }
.t-row .id { font: 600 17px/1.2 var(--f-head); } .t-row .c { text-align: right; } .t-row .c small { display: block; color: var(--muted); font-size: 12.5px; line-height: 1.3; }
.t-head { display: none; } .t-row .chev { color: var(--muted); transition: transform .15s; justify-self: end; width: 16px; text-align: center; line-height: 1; } .t-row[open] .chev { transform: rotate(90deg); }
.t-row .in { padding: 4px 0 16px; display: grid; gap: 12px; }
.badge { display: inline-block; font-size: 12.5px; padding: 2px 7px; border-radius: 5px; background: var(--warn-soft); color: var(--warn); margin-top: 3px; }
@media (min-width: 761px) { .t-head { display: grid; grid-template-columns: minmax(150px, 1.7fr) repeat(5, minmax(0, 1fr)) 16px; gap: 14px; padding: 8px 0; font-size: 13px; color: var(--muted); border-bottom: 1px solid var(--line); text-align: right; }
  .t-head span:first-child { text-align: left; } .t-row .c small { display: none; } }
@media (max-width: 760px) { .t-row > summary { grid-template-columns: minmax(0, 1fr) minmax(0, 1fr) minmax(0, 1fr) 14px; }
  .t-row > summary > div:first-child { grid-column: 1 / 4; } .t-row > summary .chev { grid-row: 1; grid-column: 4; } .t-row .c { text-align: left; } .t-row .c.hide { display: none; } }
.facts { display: grid; grid-template-columns: repeat(auto-fill, minmax(130px, 1fr)); gap: 10px 20px; margin: 0; }
.facts div { display: flex; flex-direction: column; } .facts dt { font-size: 13px; color: var(--muted); } .facts dd { margin: 0; font-weight: 500; }
select { background: var(--surface); border: 1px solid var(--line); border-radius: 8px; padding: 7px 10px; max-width: 100%; }

/* Karne */
.duel { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); background: var(--surface); border: 1px solid var(--line); border-radius: 12px; overflow: hidden; }
.duel > div { padding: 18px; display: grid; gap: 12px; align-content: start; } .duel > div + div { border-left: 1px solid var(--line); }
.duel .strong { background: var(--gold-soft); } .duel .strong h2 { color: var(--gold); }
.duel .res { font: 600 clamp(28px, 6vw, 40px)/1 var(--f-head); }
@media (max-width: 640px) { .duel { grid-template-columns: minmax(0, 1fr); } .duel > div + div { border-left: 0; border-top: 1px solid var(--line); } }
.prog { height: 10px; background: var(--line); border-radius: 5px; overflow: hidden; } .prog i { display: block; height: 100%; background: var(--gold-fill); min-width: 2px; }

/* Yeni trader'lar */
.cand { padding: 14px 0; border-bottom: 1px solid var(--line); display: grid; gap: 8px; } .cand:last-child { border-bottom: 0; }
.cand .h { display: flex; align-items: center; gap: 12px; flex-wrap: wrap; } .cand .h a { font: 600 17px/1.2 var(--f-head); } .cand .btn { padding: 5px 10px; font-size: 13px; margin-left: auto; }

/* Sanal portföy */
.pf { display: grid; grid-template-columns: minmax(0, 1fr) minmax(0, 1.7fr); gap: 26px; align-items: start; }
@media (max-width: 860px) { .pf { grid-template-columns: minmax(0, 1fr); } }
.bal { font: 600 clamp(34px, 7vw, 46px)/1.05 var(--f-head); letter-spacing: -0.02em; }
.panel { background: var(--surface); border: 1px solid var(--line); border-radius: 12px; padding: 16px; min-width: 0; }
.kpis { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 12px 20px; margin-top: 14px; }
.kpi .k { font-size: 13px; color: var(--muted); } .kpi .v { font-weight: 500; font-size: 16px; } .kpi .v .muted { font-weight: 400; font-size: 13px; }
.risk-k, .expo-k { grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); }
.eyebrow { font: 600 16px/1.3 var(--f-head); }
.num { font-variant-numeric: tabular-nums; }
#chart { position: relative; margin-top: 10px; height: 250px; } #chart svg { display: block; width: 100%; height: 100%; touch-action: pan-y; }
.legend { display: flex; flex-wrap: wrap; gap: 6px 14px; margin-top: 8px; font-size: 13px; color: var(--muted); }
.legend .lg { display: inline-flex; align-items: center; gap: 6px; border: 0; background: none; padding: 4px 0; color: inherit; font: inherit; cursor: default; }
.legend button.lg { cursor: pointer; } .legend button.lg[aria-pressed="false"] { opacity: 0.45; } .legend button.lg:disabled { opacity: 0.35; cursor: default; }
.legend .lg i { display: inline-block; width: 14px; height: 3px; border-radius: 2px; } .legend .lg i.dash { height: 0; border-top: 2px dashed; background: none; }
.legend .lg b { font-weight: 500; color: var(--ink); }
.tip { position: absolute; pointer-events: none; background: var(--ink); color: var(--bg); font: 12.5px/1.45 var(--f-body); padding: 6px 8px; border-radius: 6px; white-space: nowrap; transform: translate(-50%, -110%); }
.bar { height: 6px; border-radius: 3px; background: var(--sunk); position: relative; overflow: hidden; } .bar i { position: absolute; top: 0; bottom: 0; }
.expo-list { display: grid; margin-top: 14px; }
.expo-row { display: grid; grid-template-columns: minmax(0, 1.3fr) minmax(0, 2fr) 100px 56px minmax(0, 1fr); gap: 10px; align-items: center; font-size: 14px; padding: 7px 0; border-bottom: 1px solid var(--line); }
.expo-row:last-child { border-bottom: 0; } .expo-row b { font-weight: 600; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; } .expo-row > span { text-align: right; white-space: nowrap; }
.expo .note { margin-top: 12px; } .tag { font-weight: 400; font-size: 12.5px; color: var(--muted); }
@media (max-width: 640px) { .expo-row { grid-template-columns: minmax(0, 1fr) 92px 50px; } .expo-row .bar, .expo-row > span:last-child { display: none; } }
.feed { background: var(--surface); border: 1px solid var(--line); border-radius: 12px; padding: 0 16px; }
.ev { display: grid; grid-template-columns: 96px minmax(0, 1fr); gap: 12px; padding: 12px 0; border-bottom: 1px solid var(--line); } .ev:last-child { border-bottom: 0; }
.ev time { font-size: 13px; color: var(--muted); } .ev p { margin-top: 4px; font-size: 13.5px; color: var(--muted); }
.kind { font-size: 13px; padding: 2px 7px; border-radius: 5px; margin-right: 8px; background: var(--sunk); color: var(--muted); } .kind.out { background: var(--down-soft); color: var(--down); } .kind.in { background: var(--up-soft); color: var(--up); }

.calc { display: flex; flex-wrap: wrap; gap: 8px 26px; margin: 8px 0 0; }
.calc div { min-width: 0; } .calc dt { font-size: 13px; color: var(--muted); } .calc dd { margin: 0; font-size: 19px; font-weight: 600; font-variant-numeric: tabular-nums; }
.newtag { display: inline-block; font-size: 12px; font-weight: 600; padding: 1px 7px; border-radius: 5px; background: var(--gold-soft); color: var(--ink); white-space: nowrap; }
.empty { padding: 26px 20px; color: var(--muted); background: var(--surface); border: 1px dashed var(--line); border-radius: 12px; max-width: 70ch; }
.empty b { color: var(--ink); display: block; font: 600 17px/1.3 var(--f-head); margin-bottom: 4px; }
.login { max-width: 400px; margin: 12vh auto; display: grid; gap: 14px; }
.login .brand { font-size: 38px; margin-bottom: 8px; } .login .brand img { height: 56px; }
.login input { padding: 11px 12px; border-radius: 8px; border: 1px solid var(--line); background: var(--surface); width: 100%; font-size: 16px; }
.login .btn { background: var(--ink); color: var(--bg); border-color: var(--ink); padding: 11px; font-weight: 600; }
.login .err { color: var(--down); min-height: 1.4em; font-size: 14px; }
footer { color: var(--muted); font-size: 13px; padding-block: 0 30px; }
@media (prefers-reduced-motion: reduce) { * { transition: none !important; } }
</style>
</head>
<body>
<div id="app"></div>
<script>
(function () {
  "use strict";
  var LOGO = "data:image/png;base64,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";

  var KEY = "hlpanel-key", RANGE = "hlpanel-range", TAB = "astral-tab", FILT = "astral-filter", PSORT = "hlpanel-psort", TSORT = "astral-tsort";
  var key = store(KEY), data = null, timer = null, open = {};
  var range = store(RANGE) || "7g", tab = store(TAB) || "sig", filt = store(FILT) || "all", psort = store(PSORT) || "size", tsort = store(TSORT) || "warn";
  function store(k, v) { try { if (v === undefined) return localStorage.getItem(k); localStorage.setItem(k, v); } catch (e) { return null; } }
  function forget(k) { try { localStorage.removeItem(k); } catch (e) {} }
  function el(id) { return document.getElementById(id); }
  function all(q) { return Array.prototype.slice.call(document.querySelectorAll(q)); }
  function esc(s) { return String(s == null ? "" : s).replace(/[&<>"]/g, function (c) { return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]; }); }
  function usd(x, sign) {
    if (x == null || isNaN(x)) return "–";
    var a = Math.abs(x), s = x < 0 ? "−" : (sign && x > 0 ? "+" : "");
    var d = a >= 1e6 ? (a / 1e6).toLocaleString("tr-TR", { maximumFractionDigits: 2 }) + " mn" :
            a >= 1e4 ? (a / 1e3).toLocaleString("tr-TR", { maximumFractionDigits: 0 }) + " bin" :
            a.toLocaleString("tr-TR", { maximumFractionDigits: a >= 1000 ? 0 : 2 });
    return s + d + " $";
  }
  function pct(x, digits) {
    if (x == null || isNaN(x)) return "–";
    var n = digits == null ? 1 : digits, s = x > 0 ? "+" : x < 0 ? "−" : "";
    return s + "%" + Math.abs(x * 100).toLocaleString("tr-TR", { minimumFractionDigits: n, maximumFractionDigits: n });
  }
  function share(x) { return x == null ? "–" : x < 0.01 ? "%1'den az" : "%" + Math.round(x * 100); }
  function cls(x) { return x > 0.00005 ? "up" : x < -0.00005 ? "down" : "flat"; }
  function col(x, t) { return '<span class="' + cls(x) + '">' + t + '</span>'; }
  function num(x, d) { return x == null || isNaN(x) ? "–" : (x < 0 ? "−" : "") + Math.abs(x).toLocaleString("tr-TR", { minimumFractionDigits: d, maximumFractionDigits: d }); }
  function px(x) { if (!x) return "–"; var a = Math.abs(x); return a >= 1000 ? x.toLocaleString("tr-TR", { maximumFractionDigits: 0 }) : a >= 1 ? x.toLocaleString("tr-TR", { maximumFractionDigits: 2 }) : x.toLocaleString("tr-TR", { maximumSignificantDigits: 4 }); }
  function when(iso) { if (!iso) return "–"; return new Date(iso).toLocaleString("tr-TR", { timeZone: "Europe/Istanbul", day: "2-digit", month: "2-digit", hour: "2-digit", minute: "2-digit" }); }
  function ago(iso) {
    if (!iso) return null; var m = Math.round((Date.now() - (typeof iso === "number" ? iso : Date.parse(iso))) / 60000);
    return m < 1 ? "az önce" : m < 90 ? m + " dk önce" : m < 2880 ? Math.round(m / 60) + " saat önce" : Math.round(m / 1440) + " gün önce";
  }
  function hd(a) { return "https://hyperdash.com/address/" + a; }
  function id(a) { return a.slice(0, 6); }
  function out(a, t) { return '<a href="' + hd(a) + '" target="_blank" rel="noopener">' + t + '</a>'; }
  function kpi(k, v, c) { return '<div class="kpi"><div class="k">' + k + '</div><div class="v ' + (c || "") + '">' + v + '</div></div>'; }
  function brand() { return '<div class="brand"><img src="' + LOGO + '" alt="">Astral</div>'; }

  function login(msg) {
    clearInterval(timer);
    el("app").innerHTML = '<div class="wrap"><form class="login" id="lf">' + brand() +
      '<label for="kin">Panel anahtarı</label><input id="kin" type="password" autocomplete="current-password" required>' +
      '<div class="err" id="lerr" role="alert">' + esc(msg || "") + '</div><button class="btn" type="submit">Paneli aç</button>' +
      '<p class="note">Anahtar, Cloudflare\'deki PANEL_KEY değeridir ve yalnızca bu tarayıcıda saklanır.</p></form></div>';
    el("lf").addEventListener("submit", function (e) { e.preventDefault(); key = el("kin").value.trim(); store(KEY, key); load(true); });
    el("kin").focus();
  }
  function fail(t) { el("app").innerHTML = '<div class="wrap"><div class="empty" style="margin:12vh auto">' + t + '</div></div>'; }
  function load(first) {
    if (!key) return login();
    fetch("/panel/data", { headers: { "x-panel-key": key }, cache: "no-store" }).then(function (r) {
      return r.json().then(function (j) { return { s: r.status, j: j }; });
    }).then(function (res) {
      if (res.s === 403) { forget(KEY); key = null; return login(res.j.error); }
      if (res.s !== 200) { if (first || !data) fail('<b>Veri alınamadı</b>' + esc(res.j.error)); return; }
      data = res.j; render();
      clearInterval(timer); timer = setInterval(function () { if (!document.hidden) load(false); }, 60000);
    }).catch(function () { if (!data) fail('<b>Bağlantı kurulamadı</b>İnterneti kontrol edip sayfayı yenile.'); });
  }

  var TABS = [["sig", "Sinyaller"], ["tr", "Trader'lar"], ["card", "Karne"], ["new", "Adaylar"], ["pf", "Portföy"]];
  function render() {
    if (!TABS.some(function (t) { return t[0] === tab; })) tab = "sig";
    var lr = data.meta.last_run, mins = lr ? (Date.now() - Date.parse(lr)) / 60000 : 1e9, st = mins < 15 ? "" : mins < 90 ? " stale" : " dead";
    var h = '<div class="top"><div class="wrap"><div class="fresh' + st + '"><i></i>' + (lr ? "Bot " + ago(lr) + " çalıştı" : "Bot henüz çalışmadı") + '</div>' + brand() +
      '<button class="btn" id="rf">Yenile</button></div></div>' +
      '<nav class="tabs"><div class="wrap" role="tablist">' + TABS.map(function (t) {
        return '<button role="tab" data-t="' + t[0] + '" aria-selected="' + (t[0] === tab) + '">' + t[1] + '</button>'; }).join("") + '</div></nav>' +
      '<main class="wrap">' + (mins >= 15 && lr ? '<div class="msg warn"><b>Bot ' + ago(lr) + ' çalıştı.</b> Pozisyonlar o andan kalma; yalnızca fiyatlar güncel.</div>' : "") +
      ({ sig: sigs, tr: traders, card: card, "new": cands, pf: portfolio })[tab]() +
      '</main><footer class="wrap">Simülasyondur, yatırım tavsiyesi değildir. Pozisyonlar botun 5 dakikada bir okuduğu kayıtlardan, fiyatlar Hyperliquid\'den anlık gelir.</footer>';
    var y = window.scrollY;
    el("app").innerHTML = h;
    window.scrollTo(0, y);
    el("rf").onclick = function () { el("rf").textContent = "Yenileniyor"; load(false); };
    all("nav.tabs button").forEach(function (b) { b.onclick = function () { tab = b.getAttribute("data-t"); store(TAB, tab); window.scrollTo(0, 0); render(); }; });
    all("[data-f]").forEach(function (b) { b.onclick = function () { filt = b.getAttribute("data-f"); store(FILT, filt); render(); }; });
    all("[data-r]").forEach(function (b) { b.onclick = function () { range = b.getAttribute("data-r"); store(RANGE, range); render(); }; });
    all("details[data-k]").forEach(function (d) { d.addEventListener("toggle", function () { open[d.getAttribute("data-k")] = d.open; }); });
    all("[data-copy]").forEach(function (b) { b.onclick = function () { var a = b.getAttribute("data-copy"); (navigator.clipboard ? navigator.clipboard.writeText(a) : Promise.reject()).then(function () { b.textContent = "Adres kopyalandı"; }, function () { b.textContent = a; }); }; });
    if (el("psort")) el("psort").onchange = function () { psort = this.value; store(PSORT, psort); render(); };
    if (el("tsort")) el("tsort").onchange = function () { tsort = this.value; store(TSORT, tsort); render(); };
    if (el("chart")) chart();
  }
  function det(k) { return ' data-k="' + esc(k) + '"' + (open[k] ? " open" : ""); }

  // ---------------------------------------------------------------- Sinyaller
  function groups() {
    var R = data.signals.rules, by = {}, star = {};
    data.signals.list.forEach(function (p) {
      var g = by[p.c] || (by[p.c] = { c: p.c, coin: p.coin, xyz: p.xyz, mark: p.mark, L: [], S: [] });
      g[p.side].push(p);
    });
    ((data.signals.card || {}).open || []).forEach(function (x) { if (x.g) star[x.k] = x; });
    return Object.keys(by).map(function (c) {
      var g = by[c]; ["L", "S"].forEach(function (s) { g[s].sort(function (a, b) { return (b.sh || 0) - (a.sh || 0); }); });
      g.side = g.L.length >= g.S.length ? "L" : "S"; g.n = g[g.side].length; g.o = g[g.side === "L" ? "S" : "L"].length;
      g.type = g.n >= R.min_traders ? (g.n >= R.strong_ratio * g.o ? "net" : "split") : g.n === R.min_traders - 1 && g.o <= 1 ? "near" : "few";
      g.star = star[c + "|" + g.side] || null;
      return g;
    }).filter(function (g) { return filt === "all" || (filt === "xyz") === g.xyz; })
      .sort(function (a, b) { return (b.star ? 1 : 0) - (a.star ? 1 : 0) || (b.n - b.o) - (a.n - a.o) || b.n - a.n || a.coin.localeCompare(b.coin); });
  }
  function yon(s) { return s === "L" ? "long" : "short"; }
  function pan(g, s) {
    var R = data.signals.rules, l = g[s];
    return '<div class="pan ' + (s === "L" ? "l" : "s") + (l.length ? "" : " none") + (g.side !== s ? " weak" : "") + '"><span class="n">' + l.length + '</span><span class="chips">' + l.map(function (p) {
      return '<span class="chip ' + (p.sh >= R.strong_share ? "big" : "thin") + '"><i>0x</i>' + p.a.slice(2, 6) + '</span>'; }).join("") + '</span></div>';
  }
  function board(list) {
    return '<div class="board"><div class="b-head"><span>Short açanlar</span><span>Parite</span><span>Long açanlar</span></div>' + list.map(function (g) {
      return '<details class="b-row' + (g.star ? " star" : "") + '"' + det("g" + g.c) + '><summary>' + pan(g, "S") + '<div class="pivot"><b>' + (g.star ? "⭐ " : "") + esc(g.coin) + '</b><span>' + px(g.mark) + '</span></div>' + pan(g, "L") +
        '</summary><div class="b-body">' + gbody(g) + '</div></details>'; }).join("") + '</div>';
  }
  function money(x, sign) { return (x < 0 ? "−" : sign && x > 0 ? "+" : "") + Math.round(Math.abs(x)).toLocaleString("tr-TR") + " $"; }
  function mid(v) { v = v.slice().sort(function (a, b) { return a - b; }); return (v[(v.length - 1) >> 1] + v[v.length >> 1]) / 2; }
  // Boyut hesabı: hl_watcher.py size_of / size_text / card_cash ile aynı kural
  function sizeOf(g) {
    var R = data.signals.rules, l = g[g.side], ex = l.filter(function (p) { return p.sh != null; }).map(function (p) { return p.sh; });
    if (g.type !== "net" || !ex.length) return null;
    var m = mid(ex), s = { m: m, big: l.filter(function (p) { return p.sh >= R.size_big; }), low: ex.filter(function (x) { return x < R.size_min; }).length, n: ex.length };
    if (m >= R.size_min) { s.z = Math.min(m, R.size_cap); s.lev = Math.max(1, Math.min(R.size_lev, Math.floor(mid(l.map(function (p) { return p.lev; }))))); }
    return s;
  }
  function calc(s) {
    var B = data.signals.rules.size_balance;
    return '<dl class="calc"><div><dt>Teminat</dt><dd>' + money(B * s.z / s.lev) + '</dd></div><div><dt>Kaldıraç</dt><dd>en fazla ' + s.lev + 'x</dd></div><div><dt>Pozisyon</dt><dd>' + money(B * s.z) + '</dd></div><div><dt>%10 terse giderse kayıp</dt><dd>' + money(B * s.z * 0.1) + '</dd></div></dl>';
  }
  function sizeBox(g) {
    var R = data.signals.rules, s = sizeOf(g); if (!s) return "";
    var mids = s.n - s.big.length - s.low, parts = [];
    if (s.big.length) parts.push(s.big.length + ' kişi büyük girmiş (' + s.big.slice(0, 3).map(function (p) { return id(p.a) + ' pozisyonu bakiyesinin %' + Math.round(p.sh * 100) + ' kadarı'; }).join(", ") + (s.big.length > 3 ? " …" : "") + ')');
    if (mids) parts.push(mids + ' kişi orta'); if (s.low) parts.push(s.low + ' kişi küçük');
    return '<div class="msg">' + (s.z ? '<b>' + money(R.size_balance) + ' bakiye için hesap</b>' + calc(s) : '<b>Boyut hesabı yok:</b> trader\'ların çoğu bakiyesinin %' + R.size_min * 100 + '\'sinden azıyla girmiş.') +
      '<p class="note"><b>Ne kadar ciddiler?</b> ' + (s.m >= R.size_big ? "Yüksek" : s.m >= R.size_min ? "Orta" : "Düşük") + ': ' + parts.join(", ") + '.</p></div>';
  }
  function cash(x, ret) {
    var R = data.signals.rules; if (!x.z) return null;
    if (x.v > 1 && Math.min(x.m, ret) <= -(1 / x.v - 0.02)) return -R.size_balance * x.z / x.v;
    return R.size_balance * x.z * (ret - R.card_cost);
  }
  function gbody(g) {
    var R = data.signals.rules, h = "", hi = g[g.side].filter(function (p) { return p.lev >= R.high_lev; });
    if (g.star) h += '<div class="msg gold"><b>Güçlü sinyal sürüyor.</b> ' + ago(g.star.t) + ' ' + px(g.star.p) + ' fiyatından geldi; o zamandan beri ' + col(g.star.l - R.card_cost, pct(g.star.l - R.card_cost)) + ' (kaldıraçsız, masraf dahil).</div>';
    if (g.type === "split") h += '<div class="msg warn"><b>Trader\'lar bölünmüş:</b> ' + g.S.length + ' short, ' + g.L.length + ' long. Geçmiş testte bu tür sinyaller kazandırmadı.</div>';
    h += sizeBox(g);
    h += ptable(g[g.side].concat(g[g.side === "L" ? "S" : "L"]), true, g.S.length && g.L.length);
    if (hi.length) { var m = Math.max.apply(null, hi.map(function (p) { return p.lev; }));
      h += '<p class="note">Yüksek kaldıraç kullananlar var. ' + m + 'x ile girersen fiyatın yaklaşık %' + Math.round(100 / m) + ' terse gitmesi pozisyonunu siler.</p>'; }
    return h;
  }
  function ptable(l, who, sides) {
    var R = data.signals.rules, first = who ? "Trader" : "Parite";
    return '<table class="tb"><thead><tr><th>' + first + '</th><th>Giriş fiyatı</th><th>Kaldıraç</th><th>Bağladığı bakiye</th><th>Büyüklük</th><th>Girişten beri</th><th>Ne zaman açtı</th></tr></thead><tbody>' + l.map(function (p) {
      return '<tr><td>' + (who ? out(p.a, id(p.a)) + (sides ? ' <span class="side ' + p.side + '">' + yon(p.side) + '</span>' : "") : '<b>' + esc(p.coin) + '</b> <span class="side ' + p.side + '">' + yon(p.side) + '</span>') + '</td>' +
        '<td data-l="Giriş">' + px(p.entry) + '</td><td data-l="Kaldıraç"' + (p.lev >= R.high_lev ? ' class="lev-hi"' : "") + '>' + num(p.lev, 0) + 'x</td><td data-l="Bakiye payı">' + share(p.mg) + '</td><td data-l="Büyüklük">' + usd(p.value) + '</td>' +
        '<td data-l="Girişten beri">' + col(p.ret, pct(p.ret)) + '</td><td data-l="Açılış">' + (p.nw ? '<span class="newtag">yeni</span> ' : "") + (p.t ? ago(p.t) : "daha önce") + '</td></tr>'; }).join("") + '</tbody></table>';
  }
  function sigs() {
    var G = groups(), R = data.signals.rules, net = G.filter(function (g) { return g.type === "net"; }), split = G.filter(function (g) { return g.type === "split"; }),
      near = G.filter(function (g) { return g.type === "near"; }), few = filt === "xyz" ? G.filter(function (g) { return g.type === "few"; }) : [];
    var strong = net.filter(function (g) { return g.star; }), t = net[0];
    var h = '<div class="lead"><h1>' + (strong.length ? strong.length + ' güçlü sinyal sürüyor' : net.length ? 'Trader\'ların ' + net.length + ' paritede aynı tarafta' : 'Şu an net bir ortak yön yok') + '</h1><p>' +
      (t ? (t.star ? "" : "En belirgini ") + '<b style="color:var(--ink)">' + esc(t.coin) + ' ' + yon(t.side) + '</b>: ' + t.n + ' kişi ' + yon(t.side) + ', ' + (t.o ? t.o + ' kişi ters yönde. ' : 'ters yönde kimse yok. ') + (t.star && (sizeOf(t) || {}).z ? '<br>' + money(R.size_balance) + ' bakiye için hesap: ' + money(R.size_balance * sizeOf(t).z / sizeOf(t).lev) + ' teminat, en fazla ' + sizeOf(t).lev + 'x. Ayrıntı için aşağıda satırına dokun.' : "") : "") +
      (strong.length ? "" : 'Bunlar zaten açık pozisyonlar; biri yeni pozisyon açınca Telegram\'a haber gelir.') + '</p></div>';
    var seg = '<div class="seg" role="group" aria-label="Göster">' + [["all", "Tümü"], ["crypto", "Kripto"], ["xyz", "Kripto dışı"]].map(function (f) {
      return '<button data-f="' + f[0] + '" aria-pressed="' + (f[0] === filt) + '">' + f[1] + '</button>'; }).join("") + '</div>';
    var since = data.signals.since, rec = data.signals.list.filter(function (p) { return (since ? p.nw : p.t) && (filt === "all" || (filt === "xyz") === p.xyz); }).sort(function (a, b) { return b.t - a.t; });
    var cnt = {}; data.signals.list.forEach(function (p) { var k = p.c + p.side; cnt[k] = (cnt[k] || 0) + 1; });
    h += '<section><header><div><h2>Yeni pozisyonlar' + (rec.length ? ' (' + rec.length + ')' : "") + '</h2>' + (since ? '<p class="note">' + new Date(since).toLocaleString("tr-TR", { timeZone: "Europe/Istanbul", day: "numeric", month: "long", hour: "2-digit", minute: "2-digit" }) + ' sonrasında açılanlar. Telegram yalnızca bunları takip eder.</p>' : "") + '</div></header>' +
      (rec.length ? '<div class="feed">' + rec.slice(0, 5).map(function (p) {
        return '<div class="ev"><time>' + ago(p.t) + '</time><div>' + out(p.a, id(p.a)) + ' <b>' + esc(p.coin) + '</b> <span class="side ' + p.side + '">' + yon(p.side) + '</span> açtı' + (cnt[p.c + p.side] >= R.min_traders ? ' <span class="newtag">🎯 yüksek ihtimalli</span>' : "") + (p.tr ? ' <span class="newtag">Telegram takip ediyor</span>' : "") + '<p>Giriş ' + px(p.entry) + ', ' + num(p.lev, 0) + 'x, ' + usd(p.value) + '. Girişten beri ' + col(p.ret, pct(p.ret)) + '. Bu yönde ' + cnt[p.c + p.side] + ' trader var.</p></div></div>'; }).join("") + '</div>' +
        (rec.length > 5 ? '<p class="note">En yeni 5 tanesi gösteriliyor.</p>' : "") : '<div class="empty"><b>Henüz yeni pozisyon açan yok</b>Biri açınca burada görünür.</div>') + '</section>';
    h += '<section><header><div><h2>Aynı taraftalar</h2><p class="note">En az ' + R.min_traders + ' kişi aynı yönde ve ters yöndekilerin en az ' + R.strong_ratio + ' katı. Ayrıntı için satıra dokun.</p></div>' + seg + '</header>' +
      (net.length ? board(net) : '<div class="empty"><b>Burada henüz bir şey yok</b>En az ' + R.min_traders + ' trader aynı yönde buluşunca parite burada görünür.</div>') + '</section>';
    if (split.length) h += '<section><header><div><h2>Bölünmüşler, uzak dur</h2><p class="note">' + R.min_traders + ' veya daha fazla kişi aynı yönde, ama ters yönde de çok kişi var.</p></div></header>' + board(split) + '</section>';
    if (near.length) h += '<section><header><div><h2>Bir kişi daha açarsa yüksek ihtimalli olur</h2></div></header><div class="near">' + near.map(function (g) {
      return '<div><b>' + esc(g.coin) + '</b><span class="side ' + g.side + '">' + yon(g.side) + '</span><span>' + g[g.side].map(function (p) { return id(p.a); }).join(", ") + '</span></div>'; }).join("") + '</div></section>';
    if (few.length) h += '<section><header><div><h2>Kripto dışında diğer pozisyonlar</h2><p class="note">Hisse, endeks, emtia ve döviz.</p></div></header>' + board(few) + '</section>';
    h += '<details class="help"' + det("help") + '><summary>Bu ekran nasıl okunur?</summary><ul>' +
      '<li><b>Rakamlar</b> o yönde kaç trader olduğunu gösterir. Solda short, sağda long açanlar vardır.</li>' +
      '<li><span class="chip l big">Dolu kutu</span> pozisyonu bakiyesinin en az %' + Math.round(R.strong_share * 100) + '\'i olan trader\'dır, yani ciddi girmiştir. <span class="chip l thin">Kesik çizgili</span> olanın pozisyonu küçüktür.</li>' +
      '<li><b>⭐ Güçlü sinyal</b>, ' + R.strong_ratio + ' kat şartı sağlanırken biri bakiyesinin en az %' + Math.round(R.strong_share * 100) + '\'iyle yeni pozisyon açtığında oluşur. O yönde ' + R.min_traders + ' kişiden az kalınca biter.</li>' +
      '<li><b>Telegram</b> listedeki bir trader yeni pozisyon açınca haber verir, tek kişi bile olsa. Sonra o pozisyonun büyütülmesi, küçültülmesi ve kapatılması gelir. Eski pozisyonların hareketleri bildirilmez.</li>' +
      '<li><b>🎯 Yüksek ihtimalli poz</b>, açılışla birlikte aynı yönde en az ' + R.min_traders + ' kişi olunca bildirimin başlığına yazılır. Eski pozisyonlar da sayıma girer.</li>' +
      '<li><b>Boyut hesabı</b>, o yöndeki trader\'ların pozisyonu bakiyelerinin yüzde kaçı, buna bakar ve tipik olanı ' + money(R.size_balance) + ' bakiyeye uygular. Pozisyon en fazla bakiyenin %' + Math.round(R.size_cap * 100) + '\'i, kaldıraç en fazla ' + R.size_lev + 'x olur. Riski sınırlamak içindir, kazancı artırdığı kanıtlanmadı.</li>' +
      '<li><b>Bağladığı bakiye</b>, pozisyon için ayırdığı teminattır. Kaldıraçla çarpınca pozisyonun bakiyesine göre büyüklüğünü verir.</li></ul></details>';
    return h;
  }

  // ---------------------------------------------------------------- Trader'lar
  function traders() {
    var by = {}; data.signals.list.forEach(function (p) { (by[p.a] = by[p.a] || []).push(p); });
    var L = data.traders.map(function (t) {
      var ps = (by[t.a] || []).slice().sort(function (a, b) { return b.value - a.value; }), eq = t.trader_equity || 0, m = t.metrics || {};
      var loss = ps.reduce(function (s, p) { return s + Math.min(0, p.pnl); }, 0), pnl = ps.reduce(function (s, p) { return s + p.pnl; }, 0), v = ps.reduce(function (s, p) { return s + p.value; }, 0), w = [];
      if (eq < 1000) w.push("Hesabı boş");
      if (eq > 0 && pnl < 0 && -loss / eq >= 0.1) w.push("Açık zararı büyük, bakiyesine göre %" + Math.round(-loss / eq * 100));
      if (eq > 0 && v / eq > 10) w.push("Kaldıracı çok yüksek");
      if (m.dd_30 > 0.25) w.push("30 günde %" + Math.round(m.dd_30 * 100) + " düştü");
      return { t: t, ps: ps, eq: eq, m: m, loss: loss, pnl: pnl, lev: eq > 0 ? v / eq : 0, w: w };
    });
    var S = { warn: ["Uyarısı olanlar önce", function (a, b) { return b.w.length - a.w.length || b.eq - a.eq; }], r90: ["Son 3 ay getirisi", function (a, b) { return (b.m.ret_90 == null ? -9 : b.m.ret_90) - (a.m.ret_90 == null ? -9 : a.m.ret_90); }],
      eq: ["Bakiye", function (a, b) { return b.eq - a.eq; }], pnl: ["Açık zarar (bakiyeye göre)", function (a, b) { return (a.eq ? a.loss / a.eq : 0) - (b.eq ? b.loss / b.eq : 0); }], n: ["Açık pozisyon sayısı", function (a, b) { return b.ps.length - a.ps.length; }] };
    if (!S[tsort]) tsort = "warn"; L.sort(S[tsort][1]);
    var warn = L.filter(function (x) { return x.w.length; }).length, idle = L.filter(function (x) { return !x.ps.length; }).length;
    return '<div class="lead"><h1>' + L.length + ' trader izleniyor</h1><p>' + (warn ? warn + ' tanesinde uyarı var. ' : 'Hiçbirinde uyarı yok. ') + (idle ? idle + ' kişinin şu an açık pozisyonu yok. ' : "") + 'Liste sabit: bot kendiliğinden kimseyi eklemez ya da çıkarmaz.</p></div>' +
      '<section><header><h2>Listedekiler</h2><label class="note">Sırala <select id="tsort">' + Object.keys(S).map(function (k) { return '<option value="' + k + '"' + (k === tsort ? " selected" : "") + '>' + S[k][0] + '</option>'; }).join("") + '</select></label></header><div class="sheet"><div class="t-head" aria-hidden="true"><span>Trader</span><span>Son 3 ay</span><span>Bakiyesi</span><span>Açık kâr/zarar</span><span>Pozisyon</span><span>Kaldıraç</span></div>' +
      L.map(function (x) {
        var t = x.t, m = x.m;
        return '<details class="t-row"' + det("t" + t.a) + '><summary><div><span class="id">' + id(t.a) + '</span>' + (x.w.length ? '<br><span class="badge">' + x.w.map(esc).join(", ") + '</span>' : "") + '</div>' +
          '<div class="c"><small>Son 3 ay</small>' + col(m.ret_90, pct(m.ret_90, 0)) + '</div><div class="c"><small>Bakiyesi</small>' + usd(x.eq) + '</div>' +
          '<div class="c"><small>Açık kâr/zarar</small>' + (x.ps.length ? col(x.pnl, usd(x.pnl, true)) : '<span class="muted">pozisyon yok</span>') + '</div>' +
          '<div class="c hide"><small>Pozisyon</small>' + x.ps.length + '</div><div class="c hide"><small>Kaldıraç</small>' + num(x.lev, 1) + 'x</div><span class="chev" aria-hidden="true">›</span></summary><div class="in">' +
          '<dl class="facts">' + [["Sharpe", num(m.sharpe, 2)], ["En kötü ayı", pct(m.worst_month, 0)], ["Son 12 ay", pct(m.ret_365, 0)], ["Kârlı ay oranı", m.profitable_share == null ? "–" : "%" + Math.round(m.profitable_share * 100)],
            ["Geçmişi", m.history_days ? Math.round(m.history_days / 30.4) + " ay" : "–"], ["Toplam kaldıraç", num(x.lev, 1) + "x"], ["Bizdeki sanal kopyası", t.trades ? pct(t.ret) : "henüz işlem yok"]].map(function (f) { return '<div><dt>' + f[0] + '</dt><dd>' + f[1] + '</dd></div>'; }).join("") + '</dl>' +
          (x.ps.length ? ptable(x.ps.slice(0, 25), false) + (x.ps.length > 25 ? '<p class="note">En büyük 25 pozisyon gösteriliyor, toplam ' + x.ps.length + '.</p>' : "") : "") +
          '<p>' + out(t.a, "Hyperdash\'te aç") + '</p></div></details>'; }).join("") + '</div></section>';
  }

  // ---------------------------------------------------------------- Karne
  function card() {
    var C = data.signals.card, cost = data.signals.rules.card_cost, need = 50;
    if (!C || !(C.open.length || C.hist.length)) return '<div class="lead"><h1>Karne ilk sinyalle başlar</h1><p>Bot her yeni sinyale sanal olarak girer, o yönde 3 kişiden az kalınca çıkar ve sonucu buraya yazar. Böylece gerçek paranla girmeden önce sinyallerin işe yarayıp yaramadığını görürsün.</p></div>' +
      '<div class="empty"><b>Henüz yeni sinyal çıkmadı</b>Şu an açık olan ortaklıklar sayılmaz; yalnızca bundan sonra gelen sinyaller kaydedilir.</div>';
    function avg(v) { return v.reduce(function (a, b) { return a + b; }, 0) / v.length; }
    function name(k) { var x = k.split("|"); return '<b>' + esc(x[0].split(":").pop()) + '</b> <span class="side ' + x[1] + '">' + yon(x[1]) + '</span>'; }
    function side(g) {
      var H = C.hist.filter(function (x) { return x.g === g; }), O = C.open.filter(function (x) { return x.g === g; }), r = H.map(function (x) { return x.r - cost; }), z = H.map(function (x) { return cash(x, x.r); }).filter(function (v) { return v != null; }), d = H.concat(O).filter(function (x) { return x.d != null; }).map(function (x) { return x.d - cost; });
      return '<div class="' + (g ? "strong" : "") + '"><h2>' + (g ? "⭐ Güçlü sinyaller" : "Zayıf sinyaller") + '</h2>' +
        (r.length ? '<div><div class="res ' + cls(avg(r)) + '">' + pct(avg(r)) + '</div><p class="note">sinyal başına ortalama</p></div>' : '<p class="note">Henüz biten yok.</p>') +
        '<dl class="facts"><div><dt>Biten / süren</dt><dd>' + H.length + ' / ' + O.length + '</dd></div>' + (r.length ? '<div><dt>Kazandıran</dt><dd>%' + Math.round(r.filter(function (v) { return v > 0; }).length / r.length * 100) + '</dd></div><div><dt>En iyi, en kötü</dt><dd>' + pct(Math.max.apply(null, r)) + ', ' + pct(Math.min.apply(null, r)) + '</dd></div>' +
          '<div><dt>%10\'dan çok terse giden</dt><dd>' + H.filter(function (x) { return x.m <= -0.1; }).length + '</dd></div>' : "") + (d.length ? '<div><dt>1 gün tutulsaydı</dt><dd>' + pct(avg(d)) + '</dd></div>' : "") +
          (z.length ? '<div><dt>' + money(data.signals.rules.size_balance) + ' bakiyede, boyut hesabıyla</dt><dd>' + col(z.reduce(function (a, b) { return a + b; }, 0), money(z.reduce(function (a, b) { return a + b; }, 0), true)) + ' (' + z.length + ' sinyal)</dd></div>' : "") + '</dl></div>';
    }
    var n = C.hist.filter(function (x) { return x.g; }).length;
    var h = '<div class="lead"><h1>' + (n < need ? "Karar için daha erken" : "Karne karar vermeye yetecek kadar doldu") + '</h1><p>' + need + ' biten güçlü sinyalden ' + n + ' tanesi tamam. Sonuçlar kaldıraçsız, masraf dahil, fonlama hariç. "Hesapla" sütunu, ' + money(data.signals.rules.size_balance) + ' bakiyede botun boyut hesabıyla girilseydi ne olacağını gösterir.</p><div class="prog" role="img" aria-label="' + n + ' / ' + need + '"><i style="width:' + Math.min(100, n / need * 100) + '%"></i></div></div>' +
      '<div class="duel">' + side(1) + side(0) + '</div>';
    if (C.open.length) h += '<section><header><h2>Süren sinyaller</h2></header><div class="sheet"><table class="tb"><thead><tr><th>Sinyal</th><th>Tür</th><th>Geldiği fiyat</th><th>Ne zaman</th><th>Şu ana kadar</th><th>Hesapla</th><th>En kötü an</th></tr></thead><tbody>' + C.open.slice().sort(function (a, b) { return b.t - a.t; }).map(function (x) {
      return '<tr><td>' + name(x.k) + '</td><td data-l="Tür">' + (x.g ? "⭐ güçlü" : "zayıf") + '</td><td data-l="Geldiği fiyat">' + px(x.p) + '</td><td data-l="Ne zaman">' + ago(x.t) + '</td><td data-l="Şu ana kadar">' + col(x.l - cost, pct(x.l - cost)) + '</td><td data-l="Hesapla">' + (x.z ? col(cash(x, x.l), money(cash(x, x.l), true)) : "–") + '</td><td data-l="En kötü an">' + pct(x.m) + '</td></tr>'; }).join("") + '</tbody></table></div></section>';
    if (C.hist.length) h += '<section><header><h2>Son biten sinyaller</h2></header><div class="sheet"><table class="tb"><thead><tr><th>Sinyal</th><th>Tür</th><th>Sürdü</th><th>Bitti</th><th>Sonuç</th><th>Hesapla</th><th>En kötü an</th></tr></thead><tbody>' + C.hist.slice(-25).reverse().map(function (x) {
      var s = (x.e - x.t) / 36e5; return '<tr><td>' + name(x.k) + '</td><td data-l="Tür">' + (x.g ? "⭐ güçlü" : "zayıf") + '</td><td data-l="Sürdü">' + (s < 48 ? Math.max(1, Math.round(s)) + " saat" : Math.round(s / 24) + " gün") + '</td><td data-l="Bitti">' + ago(x.e) + '</td><td data-l="Sonuç">' + col(x.r - cost, pct(x.r - cost)) + '</td><td data-l="Hesapla">' + (x.z ? col(cash(x, x.r), money(cash(x, x.r), true)) : "–") + '</td><td data-l="En kötü an">' + pct(x.m) + '</td></tr>'; }).join("") + '</tbody></table></div></section>';
    return h;
  }

  // ---------------------------------------------------------------- Yeni trader'lar
  function cands() {
    var c = data.candidates || {}, top = c.top || [], run = c.phase === "scan" || c.phase === "deep", done = c.phase === "scan" ? c.scanned : c.deep_done, tot = c.phase === "scan" ? c.total : c.deep_total;
    var mine = {}; data.traders.forEach(function (t) { mine[t.a] = 1; }); top = top.filter(function (x) { return !mine[x.a]; });
    var h = '<div class="lead"><h1>' + (run ? "Yeni trader'lar aranıyor" : top.length ? top.length + ' yeni aday bulundu' : "Şu an yeni aday yok") + '</h1><p>Bot her pazar arar, pazartesi 09:00\'dan sonra listeyi Telegram\'a gönderir. Kimseyi kendiliğinden eklemez; beğendiğinin adresini kopyalayıp Claude\'a yazman yeterli.</p></div>';
    if (run) h += '<section><p class="note" style="margin-bottom:8px">' + (c.phase === "scan" ? "Hesapların kâr geçmişi taranıyor" : "Uygun görünenlerin işlemleri inceleniyor") + ': ' + (done || 0).toLocaleString("tr-TR") + ' / ' + (tot || 0).toLocaleString("tr-TR") + '</p><div class="prog"><i style="width:' + (tot ? Math.min(100, done / tot * 100) : 0) + '%"></i></div></section>';
    if (top.length) h += '<section><header><div><h2>Adaylar</h2>' + (c.last_finished_ms ? '<p class="note">Tarama ' + when(new Date(c.last_finished_ms).toISOString()) + ' tarihinde bitti.</p>' : "") + '</div></header><div class="sheet">' + top.map(function (x) {
      var d = String(x.desc || "").split(" · ⚠️ ");
      return '<div class="cand"><div class="h">' + out(x.a, id(x.a)) + '<button class="btn" data-copy="' + esc(x.a) + '">Adresi kopyala</button></div><p class="note">' + esc(d[0].replace(/ · /g, ", ")) + '</p>' + (d[1] ? '<div class="msg warn" style="margin-top:8px">⚠️ ' + esc(d[1].charAt(0).toLocaleUpperCase("tr-TR") + d[1].slice(1)) + '</div>' : "") + '</div>'; }).join("") + '</div></section>';
    return h;
  }

  // ---------------------------------------------------------------- Sanal portföy
  function portfolio() {
    var s = data.summary, m = data.meta, idle = data.traders.filter(function (t) { return !t.trades; }).length;
    var h = '<div class="pf"><div><div class="lead"><h1>Sanal portföy</h1><p>Bot, listedeki her trader\'ı 300 dolarlık sanal parayla ayrı ayrı kopyalıyor. Sinyallerden bağımsızdır.</p></div>'.replace("300", Math.round(m.per_slot).toLocaleString("tr-TR")) +
      '<div class="bal" style="margin-top:18px">' + s.equity.toLocaleString("tr-TR", { maximumFractionDigits: 0 }) + ' $</div><p>' + col(s.ret, pct(s.ret, 2)) + ' toplam' + (s.week_ret == null ? "" : ', ' + col(s.week_ret, pct(s.week_ret, 2)) + ' bu hafta') + '</p>' +
      '<div class="kpis">' + kpi("Sermaye", usd(s.capital)) + kpi("En büyük düşüş", pct(-s.mdd)) + kpi("Açık pozisyonlar", usd(s.upnl, true), cls(s.upnl)) + kpi("Gerçekleşen", usd(s.realized, true), cls(s.realized)) +
      kpi("Çıkarılanların sonucu", usd(s.closed_pnl, true), cls(s.closed_pnl)) + kpi("Ücret ve fonlama", usd(-s.fees - s.funding, true)) + '</div></div>' +
      '<div class="panel"><header style="display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap"><h2 id="ctitle"></h2><div class="seg" role="group" aria-label="Zaman aralığı">' + ["24s", "7g", "30g", "Tümü"].map(function (r) { return '<button data-r="' + r + '" aria-pressed="' + (r === range) + '">' + ({ "24s": "1 gün", "7g": "1 hafta", "30g": "1 ay" }[r] || r) + '</button>'; }).join("") +
      '</div></header><div class="legend" id="clegend"></div><div id="chart"></div></div></div>';
    var r = riskStats();
    h += '<section><header><div><h2>Risk ölçümleri</h2><p class="note">' + r.days + ' günlük veriden, yıllığa çevrilmiş.' + (r.days < 30 ? " 30 günden kısa veride çok oynaktır." : "") + '</p></div></header>' + (r.days < 8 ? '<div class="empty">En az 8 günlük veri gerekiyor.</div>' :
      '<div class="panel"><div class="kpis risk-k" style="margin-top:0">' + kpi("Oynaklık", pct(r.vol).replace("+", "")) + kpi("Sharpe", num(r.sharpe, 2)) + kpi("Sortino", num(r.sortino, 2)) + kpi("En kötü gün", pct(r.worst, 2), "down") + kpi("En iyi gün", pct(r.best, 2), "up") + kpi("BTC ile birlikte hareket", num(r.corr, 2)) + kpi("BTC %1 artınca", pct(r.beta / 100, 2)) + '</div></div>') + '</section>';
    h += '<section><header><h2>Kopyalar</h2></header><div class="sheet"><table class="tb"><thead><tr><th>Trader</th><th>Değer</th><th>Getiri</th><th>İşlem</th><th>Açık pozisyon</th></tr></thead><tbody>' + data.traders.filter(function (t) { return t.trades; }).map(function (t) {
      return '<tr><td>' + out(t.a, id(t.a)) + '</td><td data-l="Değer">' + usd(t.equity) + '</td><td data-l="Getiri">' + col(t.ret, pct(t.ret)) + '</td><td data-l="İşlem">' + t.trades + '</td><td data-l="Açık pozisyon">' + t.positions.length + '</td></tr>'; }).join("") + '</tbody></table></div>' + (idle ? '<p class="note" style="margin-top:8px">Diğer ' + idle + ' kopya henüz işlem yapmadı; trader yeni pozisyon açınca başlar.</p>' : "") + '</section>';
    h += '<section>' + positions() + '</section><section><header><h2>Liste değişiklikleri</h2></header>' + changes() + '</section>';
    return h;
  }
  function positions() {
    var L = []; data.traders.forEach(function (t) { t.positions.forEach(function (p) { if (Math.abs(p.value) >= 1) L.push([t, p]); }); });
    if (!L.length) return '<header><h2>Sanal pozisyonlar</h2></header><div class="empty">Açık sanal pozisyon yok.</div>';
    var S = { size: ["Büyüklük", function (a, b) { return b[1].value - a[1].value; }], pnl_asc: ["Kâr/zarar $, en zararda olan önce", function (a, b) { return a[1].pnl - b[1].pnl; }], pnl_desc: ["Kâr/zarar $, en kârlı önce", function (a, b) { return b[1].pnl - a[1].pnl; }],
      pct_asc: ["Kâr/zarar %, en zararda olan önce", function (a, b) { return a[1].pnl_pct - b[1].pnl_pct; }], pct_desc: ["Kâr/zarar %, en kârlı önce", function (a, b) { return b[1].pnl_pct - a[1].pnl_pct; }] };
    if (!S[psort]) psort = "size"; L.sort(S[psort][1]);
    return '<header><h2>Sanal pozisyonlar</h2><label class="note">Sırala <select id="psort">' + Object.keys(S).map(function (k) { return '<option value="' + k + '"' + (k === psort ? " selected" : "") + '>' + S[k][0] + '</option>'; }).join("") + '</select></label></header>' + exposure(L) +
      '<div class="sheet" style="margin-top:14px"><table class="tb"><thead><tr><th>Parite</th><th>Trader</th><th>Büyüklük</th><th>Giriş</th><th>Şimdi</th><th>Kâr/zarar</th></tr></thead><tbody>' + L.map(function (x) { var p = x[1];
        return '<tr><td><b>' + esc(p.coin) + '</b> <span class="side ' + p.side + '">' + p.side.toLowerCase() + '</span></td><td data-l="Trader">' + id(x[0].a) + '</td><td data-l="Büyüklük">' + usd(p.value) + '</td><td data-l="Giriş">' + px(p.entry) + '</td><td data-l="Şimdi">' + px(p.mark) + '</td><td data-l="Kâr/zarar">' + col(p.pnl, usd(p.pnl, true) + ' (' + pct(p.pnl_pct) + ')') + '</td></tr>'; }).join("") + '</tbody></table></div>';
  }
  function riskStats() {
    var all = returnSeries(), byDay = {}, keys = [];
    all.forEach(function (p) {
      var k = new Date(p[0]).toLocaleDateString("sv-SE", { timeZone: "Europe/Istanbul" });
      if (!(k in byDay)) keys.push(k);
      byDay[k] = p;
    });
    var d = keys.map(function (k) { return byDay[k]; });
    if (d.length < 8) return { days: d.length };
    var r = [], b = [];
    for (var i = 1; i < d.length; i++) {
      r.push(d[i][1] / d[i - 1][1] - 1);
      b.push(d[i][3] && d[i - 1][3] ? d[i][3] / d[i - 1][3] - 1 : null);
    }
    function mean(a) { return a.reduce(function (t, x) { return t + x; }, 0) / a.length; }
    function sd(a) { var m = mean(a); return Math.sqrt(a.reduce(function (t, x) { return t + (x - m) * (x - m); }, 0) / (a.length - 1)); }
    var m = mean(r), s = sd(r), down = Math.sqrt(mean(r.map(function (x) { return Math.min(0, x) * Math.min(0, x); })));
    var pr = [], pb = [];
    r.forEach(function (x, i) { if (b[i] != null) { pr.push(x); pb.push(b[i]); } });
    var corr = null, beta = null;
    if (pr.length >= 7) {
      var mr = mean(pr), mb = mean(pb), cov = 0, vb = 0, vr = 0;
      for (var j = 0; j < pr.length; j++) { cov += (pr[j] - mr) * (pb[j] - mb); vb += (pb[j] - mb) * (pb[j] - mb); vr += (pr[j] - mr) * (pr[j] - mr); }
      if (vb > 0 && vr > 0) { corr = cov / Math.sqrt(vb * vr); beta = cov / vb; }
    }
    var ann = Math.sqrt(365);
    return { days: d.length, vol: s * ann, sharpe: s > 0 ? m / s * ann : null, sortino: down > 0 ? m / down * ann : null,
             worst: Math.min.apply(null, r), best: Math.max.apply(null, r), corr: corr, beta: beta };
  }
  function returnSeries() {
    var raw = data.history.map(function (p) { return [Date.parse(p[0]), p[1], p.length > 2 ? p[2] : null, p.length > 3 ? p[3] : null,
                                                     p.length > 4 ? p[4] : null, p.length > 5 ? p[5] : null]; });
    raw.push([Date.now(), data.summary.equity, data.summary.capital, data.summary.btc, data.summary.ndx, data.summary.gold]);
    var out = [], idx = 1;
    for (var i = 0; i < raw.length; i++) {
      if (i > 0) {
        var a = raw[i - 1], b = raw[i], r;
        if (a[2] != null && b[2] != null) r = (b[1] - (b[2] - a[2])) / a[1] - 1;     // sermaye farkını düş
        else { r = b[1] / a[1] - 1; if (Math.abs(r) > 0.08) r = 0; }                 // eski kayıtlar: ani sıçrama = sermaye değişimi
        idx *= 1 + r;
      }
      out.push([raw[i][0], idx, raw[i][1], raw[i][3], raw[i][4], raw[i][5]]);
    }
    return out;
  }
  var BENCHES = [{ k: 3, id: "btc", name: "BTC", col: "var(--c-btc)", dash: "2 3" },
                 { k: 4, id: "ndx", name: "Nasdaq", col: "var(--c-ndx)", dash: "6 3" },
                 { k: 5, id: "gold", name: "Altın", col: "var(--c-gold)", dash: "1 2" }];
  var BKEY = "hlpanel-bench", shown = (function () { try { return JSON.parse(store(BKEY) || "null"); } catch (e) { return null; } })() || { btc: 1, ndx: 1, gold: 1 };
  function chart() {
    var box = el("chart"), all = returnSeries();
    var span = { "24s": 864e5, "7g": 7 * 864e5, "30g": 30 * 864e5 }[range];
    var pts = span ? all.filter(function (p) { return p[0] >= Date.now() - span; }) : all;
    if (pts.length < 2) pts = all.slice(-2);
    var base = pts[0][1];
    // her ölçüt, seçili aralıkta ilk değeri olan noktadan başlar (%0)
    var b0 = BENCHES.map(function (b) { var f = pts.filter(function (p) { return p[b.k]; }); return f.length ? f[0][b.k] : null; });
    pts = pts.map(function (p) {
      return [p[0], p[1] / base - 1, p[2]].concat(BENCHES.map(function (b, i) { return p[b.k] && b0[i] ? p[b.k] / b0[i] - 1 : null; }));
    });
    var last = pts[pts.length - 1][1];
    var series = BENCHES.map(function (b, i) {
      var f = pts.filter(function (p) { return p[3 + i] != null; });
      return { b: b, i: i, pts: f, on: !!shown[b.id] && f.length > 1, last: f.length ? f[f.length - 1][3 + i] : null };
    });
    el("ctitle").innerHTML = '<span class="num ' + cls(last) + '">' + pct(last, 2) + '</span> <span class="muted" style="font:400 13px var(--f-body)">seçili aralıkta</span>';
    el("clegend").innerHTML = '<span class="lg"><i style="background:' + (last >= 0 ? "var(--up)" : "var(--down)") + '"></i>Portföy <b class="num ' + cls(last) + '">' + pct(last, 2) + '</b></span>' +
      series.map(function (s) {
        return '<button class="lg" data-b="' + s.b.id + '" aria-pressed="' + s.on + '"' + (s.pts.length > 1 ? '' : ' disabled title="Veri henüz yok"') + '>' +
          '<i class="dash" style="border-color:' + s.b.col + '"></i>' + s.b.name + ' <b class="num">' + (s.last == null || s.pts.length < 2 ? "–" : pct(s.last, 2)) + '</b></button>';
      }).join("");
    Array.prototype.forEach.call(document.querySelectorAll("#clegend button"), function (btn) {
      btn.onclick = function () { var id = btn.getAttribute("data-b"); shown[id] = shown[id] ? 0 : 1; store(BKEY, JSON.stringify(shown)); chart(); };
    });
    var W = box.clientWidth || 600, H = box.clientHeight || 250, L = 8, R = 58, T = 12, B = 26;
    var xs = pts.map(function (p) { return p[0]; }), ys = pts.map(function (p) { return p[1]; });
    series.forEach(function (s) { if (s.on) ys = ys.concat(s.pts.map(function (p) { return p[3 + s.i]; })); });
    var y0 = Math.min.apply(null, ys.concat([0])), y1 = Math.max.apply(null, ys.concat([0]));
    var pad = (y1 - y0) * 0.15 || 0.002; y0 -= pad; y1 += pad;
    var x0 = xs[0], x1 = xs[xs.length - 1] === x0 ? x0 + 1 : xs[xs.length - 1];
    function X(t) { return L + (t - x0) / (x1 - x0) * (W - L - R); }
    function Y(v) { return T + (1 - (v - y0) / (y1 - y0)) * (H - T - B); }
    var line = pts.map(function (p, i) { return (i ? "L" : "M") + X(p[0]).toFixed(1) + " " + Y(p[1]).toFixed(1); }).join(" ");
    var zero = Y(0);
    var blines = series.filter(function (s) { return s.on; }).map(function (s) {
      var d = s.pts.map(function (p, i) { return (i ? "L" : "M") + X(p[0]).toFixed(1) + " " + Y(p[3 + s.i]).toFixed(1); }).join(" ");
      return '<path d="' + d + '" fill="none" stroke="' + s.b.col + '" stroke-width="1.5" stroke-dasharray="' + s.b.dash + '" opacity="0.9"/>';
    }).join("");
    var area = line + " L" + X(x1).toFixed(1) + " " + zero.toFixed(1) + " L" + X(x0).toFixed(1) + " " + zero.toFixed(1) + " Z";
    var col = last >= 0 ? "var(--up)" : "var(--down)";
    var ticks = 4, g = "";
    for (var i = 0; i <= ticks; i++) { var v = y0 + (y1 - y0) * i / ticks, yy = Y(v);
      g += '<line x1="' + L + '" x2="' + (W - R) + '" y1="' + yy + '" y2="' + yy + '" stroke="var(--line)" stroke-width="1"/>' +
           '<text x="' + (W - R + 8) + '" y="' + (yy + 4) + '" fill="var(--muted)" font-size="11" font-family="IBM Plex Sans, sans-serif">' + pct(v, Math.abs(y1 - y0) < 0.02 ? 2 : 1) + '</text>'; }
    var xt = "", n = W < 500 ? 3 : 4;
    for (var j = 0; j <= n; j++) { var t = x0 + (x1 - x0) * j / n, lbl = new Date(t).toLocaleString("tr-TR", (x1 - x0) <= 2 * 864e5 ? { hour: "2-digit", minute: "2-digit", timeZone: "Europe/Istanbul" } : { day: "2-digit", month: "2-digit", timeZone: "Europe/Istanbul" });
      xt += '<text x="' + X(t) + '" y="' + (H - 7) + '" fill="var(--muted)" font-size="11" text-anchor="' + (j === 0 ? "start" : j === n ? "end" : "middle") + '" font-family="IBM Plex Sans, sans-serif">' + lbl + '</text>'; }
    box.innerHTML = '<svg viewBox="0 0 ' + W + ' ' + H + '" role="img" aria-label="Portföy getirisi grafiği, BTC, Nasdaq ve altınla karşılaştırmalı">' +
      '<defs><linearGradient id="ga" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="' + col + '" stop-opacity="0.22"/><stop offset="1" stop-color="' + col + '" stop-opacity="0.02"/></linearGradient></defs>' +
      g + '<line x1="' + L + '" x2="' + (W - R) + '" y1="' + zero + '" y2="' + zero + '" stroke="var(--muted)" stroke-dasharray="4 4" stroke-width="1"/>' +
      '<path d="' + area + '" fill="url(#ga)"/>' + blines +
      '<path d="' + line + '" fill="none" stroke="' + col + '" stroke-width="2" stroke-linejoin="round"/>' +
      '<circle cx="' + X(xs[xs.length - 1]) + '" cy="' + Y(last) + '" r="4" fill="' + col + '"/>' + xt +
      '<line id="cx" y1="' + T + '" y2="' + (H - B) + '" stroke="var(--muted)" stroke-width="1" visibility="hidden"/></svg><div class="tip" id="ctip" hidden></div>';
    var svg = box.querySelector("svg"), tip = el("ctip"), cx = el("cx");
    function move(ev) {
      var r = svg.getBoundingClientRect(), mx = ((ev.touches ? ev.touches[0].clientX : ev.clientX) - r.left) * W / r.width;
      var best = 0; for (var k = 1; k < pts.length; k++) if (Math.abs(X(pts[k][0]) - mx) < Math.abs(X(pts[best][0]) - mx)) best = k;
      var p = pts[best], px_ = X(p[0]); cx.setAttribute("x1", px_); cx.setAttribute("x2", px_); cx.setAttribute("visibility", "visible");
      tip.hidden = false; tip.style.top = (Y(p[1]) * r.height / H) + "px";
      tip.innerHTML = esc(when(new Date(p[0]).toISOString())) + " · portföy " + pct(p[1], 2) + " (" + usd(p[2]) + ")" +
        series.filter(function (s) { return s.on && p[3 + s.i] != null; }).map(function (s) { return "<br>" + s.b.name + " " + pct(p[3 + s.i], 2); }).join("");
      var half = tip.offsetWidth / 2 + 4;   // ipucu kutusu grafiğin dışına taşmasın
      tip.style.left = Math.min(Math.max(px_ * r.width / W, half), Math.max(half, r.width - half)) + "px";
    }
    function out() { tip.hidden = true; cx.setAttribute("visibility", "hidden"); }
    svg.addEventListener("mousemove", move); svg.addEventListener("touchmove", move, { passive: true });
    svg.addEventListener("mouseleave", out); svg.addEventListener("touchend", out);
  }
  function exposure(all) {
    var eq = data.summary.equity || 1, by = {}, gross = 0, net = 0, xyz = 0;
    all.forEach(function (x) {
      var t = x[0], p = x[1], v = p.side === "LONG" ? p.value : -p.value;
      var k = (p.xyz ? "xyz:" : "") + p.coin;
      var b = by[k] || (by[k] = { coin: p.coin, xyz: p.xyz, net: 0, gross: 0, long: {}, short: {} });
      b.net += v; b.gross += p.value; b[p.side === "LONG" ? "long" : "short"][t.a] = 1;
      gross += p.value; net += v; if (p.xyz) xyz += p.value;
    });
    var rows = Object.keys(by).map(function (k) { return by[k]; }).sort(function (a, b) { return Math.abs(b.net) - Math.abs(a.net); });
    var maxAbs = rows.length ? Math.abs(rows[0].net) : 1, LIM = 0.10;
    var hot = rows.filter(function (r) { return Math.abs(r.net) / eq > LIM; });
    var crowd = rows.filter(function (r) { return Object.keys(r.long).length + Object.keys(r.short).length > 1; });
    // Zıt yönde pozisyonlar: bir trader long, diğeri short; portföy açısından birbirini götürür ama iki taraf da ücret öder
    var opp = rows.filter(function (r) { return Object.keys(r.long).length && Object.keys(r.short).length; });
    var off = rows.reduce(function (t, r) { return t + (r.gross - Math.abs(r.net)); }, 0);
    var h = '<div class="panel expo"><div class="eyebrow">Yoğunlaşma</div>' +
      '<div class="kpis expo-k">' +
      kpi("Toplam pozisyon", usd(gross) + ' <span class="muted">· portföyün ' + pct(gross / eq, 0).replace("+", "") + '</span>') +
      kpi("Net yön", usd(net, true) + ' <span class="muted">' + (net < 0 ? "short" : "long") + '</span>', net < 0 ? "down" : "up") +
      kpi("Hisse ve endeks kontratları", pct(gross ? xyz / gross : 0, 0).replace("+", "") + ' <span class="muted">toplamın</span>') +
      kpi("Birbirini götüren pozisyon", usd(off) + ' <span class="muted">· ' + opp.length + ' varlık</span>') + '</div>';
    h += '<div class="expo-list">' + rows.slice(0, 8).map(function (r) {
      var w = Math.max(2, Math.abs(r.net) / maxAbs * 50), nl = Object.keys(r.long).length, ns = Object.keys(r.short).length;
      return '<div class="expo-row"><b>' + esc(r.coin) + (r.xyz ? ' <span class="tag">hisse/endeks</span>' : '') + '</b>' +
        '<div class="bar"><i style="' + (r.net >= 0 ? "left:50%;width:" + w + "%;background:var(--up)" : "right:50%;width:" + w + "%;background:var(--down)") + '"></i><i style="left:50%;width:1px;background:var(--line)"></i></div>' +
        '<span class="num ' + cls(r.net) + '">' + usd(r.net, true) + '</span>' +
        '<span class="muted num">' + pct(Math.abs(r.net) / eq, 1).replace("+", "") + '</span>' +
        '<span class="muted">' + (nl ? nl + ' long' : '') + (nl && ns ? ' · ' : '') + (ns ? ns + ' short' : '') + '</span></div>';
    }).join("") + '</div>';
    h += '<div class="note">' + (hot.length ? '⚠️ ' + hot.map(function (r) { return esc(r.coin); }).join(", ") + ': net pozisyon portföyün %10\'unu aşıyor. ' : 'Hiçbir varlıkta net pozisyon portföyün %10\'unu aşmıyor. ') +
      crowd.length + ' varlıkta birden çok trader var. Yüzdeler portföy değerine göre; aynı yöndeki trader\'lar aynı riski taşır, zıt yöndekiler birbirini götürür (ama iki taraf da ücret öder).</div></div>';
    return h;
  }
  function changes() {
    var names = { risk: ["Gözleme alındı · risk", "out"], perf: ["Gözleme alındı · performans", "out"], quality: ["Gözleme alındı · kalite (Sharpe)", "out"], swap: ["Yer değiştirdi · çıktı", "out"],
      "swap-in": ["Yer değiştirdi · girdi", "in"], promote: ["Gözlemden geri döndü", "in"], "new": ["Yeni aday · ana kopya", "in"],
      manual: ["Elle değiştirildi", "other"], manual_up: ["Elle listeye alındı", "in"], remove: ["Listeden silindi", "out"] };
    var why = {};
    data.closed.forEach(function (c) { why[c.a + "|" + String(c.to).slice(0, 16)] = c; });
    if (!data.changes.length) return '<div class="empty">Henüz kadro değişikliği yok.</div>';
    return '<div class="feed">' + data.changes.map(function (c) {
      var n = names[c.kind] || [c.kind, "other"], w = why[c.a + "|" + String(c.t).slice(0, 16)];
      return '<div class="ev"><time>' + when(c.t) + '</time><div><span class="kind ' + n[1] + '">' + n[0] + '</span><a href="' + hd(c.a) + '" target="_blank" rel="noopener"><b>' + esc(c.label || c.a.slice(0, 8)) + '</b></a>' +
        (w ? '<p>' + esc(w.why) + '<br>Kopya sonucu: <span class="num ' + cls(w.pnl) + '">' + usd(w.pnl, true) + ' (' + pct(w.ret) + ')</span></p>' : '') + '</div></div>';
    }).join("") + '</div>';
  }

  window.addEventListener("resize", function () { if (data && el("chart")) chart(); });
  document.addEventListener("visibilitychange", function () { if (!document.hidden && data) load(false); });
  load(true);
})();
</script>
</body>
</html>`;
