/**
 * Hyperliquid takip botu — anlık komut yanıtlayıcı (Cloudflare Worker)
 *
 * Telegram'da /durum, /siralama veya /adaylar yazınca birkaç saniye içinde cevap verir.
 * GitHub deposundaki hl_state.json ve hl_traders.json dosyalarını okur,
 * trader'ların pozisyonlarını Hyperliquid'in o anki fiyatlarıyla değerler ve siteyi (panel) sunar.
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
        const mids = await fetchMids(cfg.dexes || [""]);
        return json(panelData(state, cfg, mids));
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
        if (text === "/durum" || text === "/adaylar" || text === "/siralama" || text === "/sıralama") {
          const { cfg, state } = await loadRepo(env);
          if (!state) {
            await send(env, "Henüz kayıt yok. GitHub'daki bot ilk kez çalıştıktan sonra tekrar dene.");
          } else {
            if (text === "/adaylar") await send(env, candidatesText(state));
            else if (text !== "/durum") await send(env, boardText(state, cfg) + "\n\n" + DISCLAIMER);
            else await send(env, statusText(state, cfg, await fetchMids(cfg.dexes || [""])) + "\n\n" + DISCLAIMER);
          }
        } else {
          await send(env, "Komutlar: /durum · /siralama · /adaylar\nCevaplar birkaç saniye içinde gelir. " +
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

function pct(x) { return `${x > 0 ? "+" : x < 0 ? "−" : ""}%${(Math.abs(x) * 100).toFixed(1)}`; }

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

// /durum: son çalışma ve süren sinyaller (hl_watcher.py status_text ile aynı)
function statusText(state, cfg, mids) {
  const cost = (cfg.consensus || {}).card_cost ?? 0.0029, card = signalData(state, cfg, mids).card, xs = ((card || {}).open || []).sort((a, b) => b.g - a.g || b.t - a.t);
  const ago = (t) => { const m = (Date.now() - t) / 6e4; return m < 10 ? "şimdi" : m < 90 ? `${Math.round(m)} dk önce` : m < 2880 ? `${Math.round(m / 60)} sa önce` : `${Math.round(m / 1440)} gün önce`; };
  const lines = ["📡 <b>Bot durumu</b>", `Son çalışma ${String(state.last_run || "–").slice(11, 16)} · ${roster(state, cfg).length} trader izleniyor`, "",
                 xs.length ? `<b>Süren sinyaller (${xs.length})</b>` : "Süren sinyal yok."];
  for (const x of xs.slice(0, 20)) {
    const [c, sd] = x.k.split("|");
    lines.push(`${x.g ? "⭐" : "🎯"} <b>${esc(c.split(":").pop())} ${sd === "L" ? "LONG" : "SHORT"}</b> · ${ago(x.t)} · ${pct(x.l - cost)}`);
  }
  if (xs.length) lines.push("\n<i>Yüzdeler sinyal fiyatından bu yana; kaldıraçsız, masraf dahil.</i>");
  return lines.join("\n");
}

// Sıralama: her dönemde en çok kazanan ve kaybeden 5 trader (veriyi hl_watcher.py refresh_board yazar)
const BOARD = [["Son 3 gün", 3], ["Son 1 hafta", 7], ["Son 1 ay", 30]];
function boardText(state, cfg) {
  const L = roster(state, cfg).map(([a, r]) => ({ a, r: ((state.board || {})[a] || {}).r || [], days: r.since ? (Date.now() - Date.parse(r.since)) / 864e5 : null }));
  const out = ["🏆 <b>Trader sıralaması</b>"];
  BOARD.forEach(([ad, gun], i) => {
    const X = L.filter(x => x.r[i] != null), up = X.filter(x => x.r[i] >= 0.0005).sort((a, b) => b.r[i] - a.r[i]).slice(0, 5), dn = X.filter(x => x.r[i] <= -0.0005).sort((a, b) => a.r[i] - b.r[i]).slice(0, 5);
    const row = (x, n) => `${n + 1}. <a href="https://hyperdash.com/address/${x.a}">${x.a.slice(0, 6)}</a> ${pct(x.r[i])}` + (x.days != null && x.days < gun ? ` <i>(${x.days < 1 ? Math.max(1, Math.round(x.days * 24)) + " saattir" : Math.floor(x.days) + " gündür"} listede)</i>` : "");
    out.push("", `<b>${ad}</b>`, "📈 En çok kazananlar", ...(up.length ? up.map(row) : ["yok"]), "📉 En çok kaybedenler", ...(dn.length ? dn.map(row) : ["yok"]));
  });
  out.push("", "<i>Trader'ın kendi hesabındaki getiri; para yatırma ve çekme ayıklanmış. Listeye yeni girenler, girdikleri andan beri ölçülür.</i>");
  return out.join("\n");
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
    const tag = role ? " · <b>listende</b>" : "";
    lines.push(`${i + 1}. <a href="https://hyperdash.com/address/${x.a}">${x.a.slice(0, 6)}</a>${tag}\n   ${esc(x.desc || "")}`);
  });
  lines.push("\n<i>Bot kimseyi kendiliğinden eklemez; eklemek istediklerini sen seçersin.</i>");
  return lines.join("\n");
}

// ------------------------------------------------------------------ panel

function json(obj, status = 200) {
  return new Response(JSON.stringify(obj), { status, headers: { "content-type": "application/json; charset=utf-8", "cache-control": "no-store" } });
}

// Sinyal ekranı: aktif trader'ların kendi hesaplarındaki pozisyonlar (botun son okuduğu haliyle, fiyatlar anlık)
// ve sinyal karnesi. Eşikler hl_watcher.py CONSENSUS_DEFAULTS ile aynıdır; ayarda "consensus" varsa o geçerlidir.
function signalData(state, cfg, mids) {
  const al = Object.assign({ min_traders: 3, strong_ratio: 2, strong_share: 0.05, high_lev: 10, card_cost: 0.0029, min_usd: 100,
                              size_min: 0.02, size_big: 0.10 }, cfg.consensus || {});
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

// Listedeki trader'lar: ayar dosyasında olanlar; ölçümleri botun durum dosyasından
function roster(state, cfg) {
  const want = new Set((cfg.traders || []).filter(t => t.copy !== false).map(t => t.address.toLowerCase()));
  return Object.entries(state.roles || {}).filter(([a, r]) => r.role === "active" && want.has(a));
}

function panelData(state, cfg, mids) {
  const met = (m) => m ? { ret_90: m.ret_90 ?? null, ret_365: m.ret_365, dd_30: m.dd_30 ?? null, profitable_share: m.profitable_share,
                           worst_month: m.worst_month, history_days: m.history_days, sharpe: m.sharpe ?? null } : null;
  return {
    signals: signalData(state, cfg, mids),
    meta: { last_run: state.last_run || null, now: new Date().toISOString() },
    traders: roster(state, cfg).map(([a, r]) => ({ a, label: r.label || a.slice(0, 8), metrics: met((state.metrics || {})[a]),
                                                   trader_equity: ((state.snapshots || {})[a] || {}).equity ?? null,
                                                   since: r.since || null, board: (state.board || {})[a] || null, skill: (state.skill || {})[a] || null })),
    changes: (((state.rotation || {}).changes) || []).slice(-80).reverse().map(c => ({ t: c[0], kind: c[1], a: c[2], label: c[3] || null })),
    candidates: state.candidates || null,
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
 
  --f-head: "Familjen Grotesk", "Helvetica Neue", Arial, sans-serif;
  --f-body: "IBM Plex Sans", system-ui, -apple-system, "Segoe UI", sans-serif;
  color-scheme: light;
}
@media (prefers-color-scheme: dark) {
  :root { --bg: #111a2e; --surface: #18233d; --sunk: #141e35; --ink: #e9edf6; --muted: #9ca8c1; --line: #2a3757;
    --gold: #edc468; --gold-fill: #e3b44e; --gold-soft: #33301f;
    --up: #56cda1; --down: #f38c79; --up-soft: #17372f; --down-soft: #40252a; --warn: #edb75c; --warn-soft: #3a2f1c;
    --accent: #9db8ef; --accent-soft: #22315a; color-scheme: dark; }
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
.badge.gold { background: var(--gold-soft); color: var(--ink); } .medal { display: block; } h3.sub { font-size: 15px; margin-bottom: 4px; }
.facts { display: grid; grid-template-columns: repeat(auto-fill, minmax(130px, 1fr)); gap: 10px 20px; margin: 0; }
.facts div { display: flex; flex-direction: column; } .facts dt { font-size: 13px; color: var(--muted); } .facts dd { margin: 0; font-weight: 500; }
select { background: var(--surface); border: 1px solid var(--line); border-radius: 8px; padding: 7px 10px; max-width: 100%; }

/* Sıralama */
.r2 { width: 100%; border-collapse: collapse; font-size: 14.5px; } .r2 th, .r2 td { text-align: right; padding: 8px 10px; border-bottom: 1px solid var(--line); white-space: nowrap; }
.r2 th { font-weight: 400; font-size: 13px; color: var(--muted); } .r2 tr:last-child td { border-bottom: 0; } .r2 th:first-child, .r2 td:first-child { text-align: left; padding-left: 0; }
.r2 th button { border: 0; background: none; padding: 6px 0; cursor: pointer; color: inherit; font-size: inherit; } .r2 th[aria-sort$="ending"] button { color: var(--ink); font-weight: 600; }
.r2 td small { display: block; font-size: 12px; color: var(--muted); } .r2 td.on { background: var(--accent-soft); }
@media (max-width: 640px) { .r2 { font-size: 13px; } .r2 th { font-size: 12.5px; } .r2 th, .r2 td { padding: 7px 4px; } .r2 td small { font-size: 11px; } nav.tabs button { padding-inline: 3px; font-size: 13px; } }
.boards { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 16px; }
@media (max-width: 860px) { .boards { grid-template-columns: minmax(0, 1fr); } }
.boards .sheet { padding: 16px; display: grid; gap: 10px; align-content: start; } .boards h3 { font-size: 14px; color: var(--muted); margin-top: 6px; }
.rank { list-style: none; margin: 0; padding: 0; display: grid; gap: 9px; counter-reset: r; } .rank li { counter-increment: r; }
.rank .r-t { display: flex; align-items: baseline; gap: 8px; font-size: 15px; } .rank .r-t::before { content: counter(r); width: 1ch; color: var(--muted); font-size: 13px; }
.rank .r-t span { font-size: 12.5px; color: var(--muted); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; min-width: 0; } .rank .r-t b { margin-left: auto; font-weight: 600; font-variant-numeric: tabular-nums; }
.rank .r-t a { color: var(--ink); } .rank i { display: block; height: 4px; border-radius: 2px; margin-top: 4px; background: currentColor; opacity: 0.55; }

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

/* Liste değişiklikleri, yeni pozisyonlar */
.feed { background: var(--surface); border: 1px solid var(--line); border-radius: 12px; padding: 0 16px; }
.ev { display: grid; grid-template-columns: 96px minmax(0, 1fr); gap: 12px; padding: 12px 0; border-bottom: 1px solid var(--line); } .ev:last-child { border-bottom: 0; }
.ev time { font-size: 13px; color: var(--muted); } .ev p { margin-top: 4px; font-size: 13.5px; color: var(--muted); }
.kind { font-size: 13px; padding: 2px 7px; border-radius: 5px; margin-right: 8px; background: var(--sunk); color: var(--muted); } .kind.out { background: var(--down-soft); color: var(--down); } .kind.in { background: var(--up-soft); color: var(--up); }

.nr { display: grid; grid-template-columns: 76px 150px minmax(0, 1fr); gap: 4px 12px; align-items: baseline; padding: 9px 0; border-bottom: 1px solid var(--line); font-size: 14px; } .nr:first-child { padding-top: 0; } .nr:last-child { border-bottom: 0; padding-bottom: 0; }
.nr b { font-family: var(--f-head); font-size: 16px; font-weight: 600; } .nr p { margin: 0; color: var(--muted); }
@media (max-width: 640px) { .nr { grid-template-columns: auto 1fr; } .nr p { grid-column: 1 / -1; } }
.icons { display: grid; gap: 4px; margin-bottom: 10px; }
.hot { display: block; margin: 3px auto 0; width: fit-content; font-size: 11.5px !important; line-height: 1.25; font-weight: 600; padding: 1px 6px; border-radius: 5px; background: var(--gold-soft); color: var(--ink) !important; text-align: center; }
.b-row.star .hot { background: var(--surface); }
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

  var KEY = "hlpanel-key", TAB = "astral-tab", FILT = "astral-filter", TSORT = "astral-tsort", R2 = "astral-rank2";
  var key = store(KEY), data = null, timer = null, open = {};
  var tab = store(TAB) || "sig", filt = store(FILT) || "all", tsort = store(TSORT) || "warn", r2 = (store(R2) || "2:-1").split(":").map(Number);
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
  function id(a) { return iconOf(a) + a.slice(0, 6); }
  function out(a, t) { return '<a href="' + hd(a) + '" target="_blank" rel="noopener">' + t + '</a>'; }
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

  var SK = {};
  var TABS = [["sig", "Sinyaller"], ["tr", "Trader'lar"], ["rank", "Sıralama"], ["rank2", "Sıralama2"], ["card", "Karne"], ["new", "Adaylar"]];
  function render() {
    SK = {}; data.traders.forEach(function (t) { SK[t.a] = t.skill || {}; });
    if (!TABS.some(function (t) { return t[0] === tab; })) tab = "sig";
    var lr = data.meta.last_run, mins = lr ? (Date.now() - Date.parse(lr)) / 60000 : 1e9, st = mins < 15 ? "" : mins < 90 ? " stale" : " dead";
    var h = '<div class="top"><div class="wrap"><div class="fresh' + st + '"><i></i>' + (lr ? "Bot " + ago(lr) + " çalıştı" : "Bot henüz çalışmadı") + '</div>' + brand() +
      '<button class="btn" id="rf">Yenile</button></div></div>' +
      '<nav class="tabs"><div class="wrap" role="tablist">' + TABS.map(function (t) {
        return '<button role="tab" data-t="' + t[0] + '" aria-selected="' + (t[0] === tab) + '">' + t[1] + '</button>'; }).join("") + '</div></nav>' +
      '<main class="wrap">' + (mins >= 15 && lr ? '<div class="msg warn"><b>Bot ' + ago(lr) + ' çalıştı.</b> Pozisyonlar o andan kalma; yalnızca fiyatlar güncel.</div>' : "") +
      ({ sig: sigs, tr: traders, rank: ranks, rank2: ranks2, card: card, "new": cands })[tab]() +
      '</main><footer class="wrap">Simülasyondur, yatırım tavsiyesi değildir. Pozisyonlar botun 5 dakikada bir okuduğu kayıtlardan, fiyatlar Hyperliquid\'den anlık gelir.</footer>';
    var y = window.scrollY;
    el("app").innerHTML = h;
    window.scrollTo(0, y);
    el("rf").onclick = function () { el("rf").textContent = "Yenileniyor"; load(false); };
    all("nav.tabs button").forEach(function (b) { b.onclick = function () { tab = b.getAttribute("data-t"); store(TAB, tab); window.scrollTo(0, 0); render(); }; });
    all("[data-f]").forEach(function (b) { b.onclick = function () { filt = b.getAttribute("data-f"); store(FILT, filt); render(); }; });
    all("details[data-k]").forEach(function (d) { d.addEventListener("toggle", function () { open[d.getAttribute("data-k")] = d.open; }); });
    all("[data-copy]").forEach(function (b) { b.onclick = function () { var a = b.getAttribute("data-copy"); (navigator.clipboard ? navigator.clipboard.writeText(a) : Promise.reject()).then(function () { b.textContent = "Adres kopyalandı"; }, function () { b.textContent = a; }); }; });
    all("[data-r2]").forEach(function (b) { b.onclick = function () { var i = +b.getAttribute("data-r2"); r2 = [i, r2[0] === i ? -r2[1] : -1]; store(R2, r2.join(":")); render(); }; });
    if (el("tsort")) el("tsort").onchange = function () { tsort = this.value; store(TSORT, tsort); render(); };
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
      g.star = star[c + "|" + g.side] || null; g.one = g.n >= R.min_traders && !g.o;   // one: ters yönde kimse yok
      return g;
    }).filter(function (g) { return filt === "all" || (filt === "xyz") === g.xyz; })
      .sort(function (a, b) { return (b.star ? 1 : 0) - (a.star ? 1 : 0) || (b.n - b.o) - (a.n - a.o) || b.n - a.n || a.coin.localeCompare(b.coin); });
  }
  // Paritesinde başarılı: 7'den fazla işlem, %80'den fazla kazanç, net kârda (hl_watcher.py skill_ok ile aynı kural)
  function good(r) { return r && r[0] > 7 && r[1] / r[0] > 0.8 && r[2] > 0; }
  function skillOf(a, c) { var r = ((SK[a] || {}).c || {})[c]; return good(r) ? r : null; }
  // Adın başındaki simge (hl_watcher.py icon_of ile aynı kural): 🤴 BTC ve ANT, 👑 yalnızca BTC, ✅ yalnızca ANT
  function iconFor(c) {
    var b = c.BTC, n = c["xyz:ANT"];
    if (n && n[0] >= 5 && n[1] / n[0] >= 0.6 && n[2] > 0) return b && b[0] > 7 && b[1] / b[0] > 0.5 && b[2] > 0 ? "🤴 " : "✅ ";
    return good(b) ? "👑 " : "";
  }
  function iconOf(a) { return iconFor((SK[a] || {}).c || {}); }
  function rate(r) { return "%" + Math.round(r[1] / r[0] * 100); }
  function short(c) { return esc(c.split(":").pop()); }
  function yon(s) { return s === "L" ? "long" : "short"; }
  function pan(g, s) {
    var R = data.signals.rules, l = g[s];
    return '<div class="pan ' + (s === "L" ? "l" : "s") + (l.length ? "" : " none") + (g.side !== s ? " weak" : "") + '"><span class="n">' + l.length + '</span><span class="chips">' + l.map(function (p) {
      return '<span class="chip ' + (p.sh >= R.strong_share ? "big" : "thin") + '">' + iconOf(p.a) + (skillOf(p.a, p.c) ? "🏅" : "") + '<i>0x</i>' + p.a.slice(2, 6) + '</span>'; }).join("") + '</span></div>';
  }
  function board(list) {
    return '<div class="board"><div class="b-head"><span>Short açanlar</span><span>Parite</span><span>Long açanlar</span></div>' + list.map(function (g) {
      return '<details class="b-row' + (g.star ? " star" : "") + '"' + det("g" + g.c) + '><summary>' + pan(g, "S") + '<div class="pivot"><b>' + (g.star ? "⭐ " : "") + esc(g.coin) + '</b><span>' + px(g.mark) + '</span>' + (g.one ? '<span class="hot">🎯 yüksek ihtimalli</span>' : "") + '</div>' + pan(g, "L") +
        '</summary><div class="b-body">' + gbody(g) + '</div></details>'; }).join("") + '</div>';
  }
  function mid(v) { v = v.slice().sort(function (a, b) { return a - b; }); return (v[(v.length - 1) >> 1] + v[v.length >> 1]) / 2; }
  // Trader'lar bakiyelerine göre ne kadar büyük girmiş
  function sizeOf(g) {
    var R = data.signals.rules, l = g[g.side], ex = l.filter(function (p) { return p.sh != null; }).map(function (p) { return p.sh; });
    if (g.type !== "net" || !ex.length) return null;
    var m = mid(ex), s = { m: m, big: l.filter(function (p) { return p.sh >= R.size_big; }), low: ex.filter(function (x) { return x < R.size_min; }).length, n: ex.length };
    return s;
  }
  function sizeBox(g) {
    var R = data.signals.rules, s = sizeOf(g); if (!s) return "";
    var mids = s.n - s.big.length - s.low, parts = [];
    if (s.big.length) parts.push(s.big.length + ' kişi büyük girmiş (' + s.big.slice(0, 3).map(function (p) { return id(p.a) + ' pozisyonu bakiyesinin %' + Math.round(p.sh * 100) + ' kadarı'; }).join(", ") + (s.big.length > 3 ? " …" : "") + ')');
    if (mids) parts.push(mids + ' kişi orta'); if (s.low) parts.push(s.low + ' kişi küçük');
    return '<div class="msg">' +
      '<p class="note"><b>Ne kadar ciddiler?</b> ' + (s.m >= R.size_big ? "Yüksek" : s.m >= R.size_min ? "Orta" : "Düşük") + ': ' + parts.join(", ") + '.</p></div>';
  }
  // Fiyat, o yöndeki trader'lardan kimlerin giriş fiyatına en fazla NEAR kadar uzak; hangi yönde daha çok kişiye yakınsa o yön
  var NEAR = 0.02;
  function nearOf(g) {
    var R = data.signals.rules, w = {};
    ["L", "S"].forEach(function (s) { w[s] = g[s].filter(function (p) { return p.entry && Math.abs(p.mark / p.entry - 1) <= NEAR; }).sort(function (a, b) { return Math.abs(a.mark / a.entry - 1) - Math.abs(b.mark / b.entry - 1); }); });
    if (Math.max(g.L.length, g.S.length) < R.min_traders || !(w.L.length + w.S.length)) return null;
    if (w.L.length === w.S.length) return { tie: 1, w: w };
    var s = w.L.length > w.S.length ? "L" : "S", o = s === "L" ? "S" : "L";
    if (g[s].length < R.min_traders) return null;
    return { s: s, w: w, ok: g[s].length >= R.strong_ratio * g[o].length };
  }
  function nearText(g, x) {
    var n = x.w[x.s].length, o = x.w[x.s === "L" ? "S" : "L"].length;
    return 'Fiyat, ' + g[x.s].length + ' ' + yon(x.s) + ' açandan ' + n + ' kişinin girişine yakın: ' + x.w[x.s].slice(0, 4).map(function (p) {
      var d = p.mark / p.entry - 1; return id(p.a) + ' (' + px(p.entry) + ', fiyat ' + (Math.abs(d) < 0.0005 ? 'aynı' : '%' + (Math.abs(d) * 100).toFixed(1).replace(".", ",") + (d > 0 ? ' üstünde' : ' altında')) + ')'; }).join(", ") + (n > 4 ? " …" : "") + '.' + (o ? ' Ters yönde ' + o + ' kişinin girişine yakın.' : "") +
      (x.ok ? "" : ' Ama trader\'lar bölünmüş (' + g.S.length + ' short, ' + g.L.length + ' long).');
  }
  function gbody(g) {
    var R = data.signals.rules, h = "", hi = g[g.side].filter(function (p) { return p.lev >= R.high_lev; });
    if (g.star) h += '<div class="msg gold"><b>Güçlü sinyal sürüyor.</b> ' + ago(g.star.t) + ' ' + px(g.star.p) + ' fiyatından geldi; o zamandan beri ' + col(g.star.l - R.card_cost, pct(g.star.l - R.card_cost)) + ' (kaldıraçsız, masraf dahil).</div>';
    if (g.one) h += '<div class="msg gold"><b>🎯 Yüksek ihtimalli poz:</b> ' + g.n + ' kişi ' + yon(g.side) + ', ters yönde kimse yok.' + (g[g.side].some(function (p) { return p.tr; }) ? "" : " Hepsi eski pozisyon olduğu için Telegram bildirimi gitmedi.") + '</div>';
    var nr = nearOf(g); if (nr && !nr.tie) h += '<div class="msg"><b>📍 ' + (nr.ok ? yon(nr.s) + ' düşünülebilir.' : 'Net değil.') + '</b> ' + nearText(g, nr) + '</div>';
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
      return '<tr><td>' + (who ? out(p.a, id(p.a)) + (sides ? ' <span class="side ' + p.side + '">' + yon(p.side) + '</span>' : "") : '<b>' + esc(p.coin) + '</b> <span class="side ' + p.side + '">' + yon(p.side) + '</span>') + (skillOf(p.a, p.c) ? '<small class="medal">🏅 ' + short(p.c) + ' paritesinde başarılı</small>' : "") + '</td>' +
        '<td data-l="Giriş">' + px(p.entry) + '</td><td data-l="Kaldıraç"' + (p.lev >= R.high_lev ? ' class="lev-hi"' : "") + '>' + num(p.lev, 0) + 'x</td><td data-l="Bakiye payı">' + share(p.mg) + '</td><td data-l="Büyüklük">' + usd(p.value) + '</td>' +
        '<td data-l="Girişten beri">' + col(p.ret, pct(p.ret)) + '</td><td data-l="Açılış">' + (p.nw ? '<span class="newtag">yeni</span> ' : "") + (p.t ? ago(p.t) : "daha önce") + '</td></tr>'; }).join("") + '</tbody></table>';
  }
  function sigs() {
    var G = groups(), R = data.signals.rules, net = G.filter(function (g) { return g.type === "net"; }), split = G.filter(function (g) { return g.type === "split"; }),
      near = G.filter(function (g) { return g.type === "near"; }), few = filt === "xyz" ? G.filter(function (g) { return g.type === "few"; }) : [];
    var strong = net.filter(function (g) { return g.star; }), t = net[0];
    var h = '<div class="lead"><h1>' + (strong.length ? strong.length + ' güçlü sinyal sürüyor' : net.length ? 'Trader\'ların ' + net.length + ' paritede aynı tarafta' : 'Şu an net bir ortak yön yok') + '</h1><p>' +
      (t ? (t.star ? "" : "En belirgini ") + '<b style="color:var(--ink)">' + esc(t.coin) + ' ' + yon(t.side) + '</b>: ' + t.n + ' kişi ' + yon(t.side) + ', ' + (t.o ? t.o + ' kişi ters yönde. ' : 'ters yönde kimse yok. ') : "") +
      (strong.length ? "" : 'Bunlar zaten açık pozisyonlar; biri yeni pozisyon açınca Telegram\'a haber gelir.') + '</p></div>';
    var seg = '<div class="seg" role="group" aria-label="Göster">' + [["all", "Tümü"], ["crypto", "Kripto"], ["xyz", "Kripto dışı"]].map(function (f) {
      return '<button data-f="' + f[0] + '" aria-pressed="' + (f[0] === filt) + '">' + f[1] + '</button>'; }).join("") + '</div>';
    var since = data.signals.since, rec = data.signals.list.filter(function (p) { return (since ? p.nw : p.t) && (filt === "all" || (filt === "xyz") === p.xyz); }).sort(function (a, b) { return b.t - a.t; });
    var cnt = {}; data.signals.list.forEach(function (p) { var k = p.c + p.side; cnt[k] = (cnt[k] || 0) + 1; });
    h += '<section><header><div><h2>Yeni pozisyonlar' + (rec.length ? ' (' + rec.length + ')' : "") + '</h2>' + (since ? '<p class="note">' + new Date(since).toLocaleString("tr-TR", { timeZone: "Europe/Istanbul", day: "numeric", month: "long", hour: "2-digit", minute: "2-digit" }) + ' sonrasında açılanlar. Telegram yalnızca bunları takip eder.</p>' : "") + '</div></header>' +
      (rec.length ? '<div class="feed">' + rec.slice(0, 5).map(function (p) {
        return '<div class="ev"><time>' + ago(p.t) + '</time><div>' + out(p.a, id(p.a)) + ' <b>' + esc(p.coin) + '</b> <span class="side ' + p.side + '">' + yon(p.side) + '</span> açtı' + (cnt[p.c + p.side] >= R.min_traders ? ' <span class="newtag">🎯 yüksek ihtimalli</span>' : "") + (skillOf(p.a, p.c) ? ' <span class="newtag">🏅 bu paritede başarılı</span>' : "") + (p.tr ? ' <span class="newtag">Telegram takip ediyor</span>' : "") + '<p>Giriş ' + px(p.entry) + ', ' + num(p.lev, 0) + 'x, ' + usd(p.value) + '. Girişten beri ' + col(p.ret, pct(p.ret)) + '. Bu yönde ' + cnt[p.c + p.side] + ' trader var.</p></div></div>'; }).join("") + '</div>' +
        (rec.length > 5 ? '<p class="note">En yeni 5 tanesi gösteriliyor.</p>' : "") : '<div class="empty"><b>Henüz yeni pozisyon açan yok</b>Biri açınca burada görünür.</div>') + '</section>';
    var N = G.map(function (g) { return { g: g, x: nearOf(g) }; }).filter(function (v) { return v.x; }), T = N.filter(function (v) { return v.x.tie; });
    N = N.filter(function (v) { return !v.x.tie; }).sort(function (a, b) { return (b.x.ok ? 1 : 0) - (a.x.ok ? 1 : 0) || b.x.w[b.x.s].length - a.x.w[a.x.s].length || b.g.n - a.g.n; });
    if (N.length || T.length) h += '<section><header><div><h2>📍 Fiyatı girişe yakın olanlar' + (N.length ? ' (' + N.length + ')' : "") + '</h2><p class="note">Şu anki fiyat, trader\'ların giriş fiyatına en fazla %' + NEAR * 100 + ' uzakta. Hangi yönde daha çok kişinin girişine yakınsa o yön yazar.</p></div></header><div class="sheet">' +
      N.map(function (v) { return '<div class="nr"><b>' + esc(v.g.coin) + '</b><span>' + (v.x.ok ? '<span class="side ' + v.x.s + '">' + yon(v.x.s) + ' düşünülebilir</span>' : '<span class="newtag">net değil</span>') + '</span><p>' + nearText(v.g, v.x) + '</p></div>'; }).join("") +
      (T.length ? '<p class="note"' + (N.length ? ' style="padding-top:10px"' : "") + '>İki yöne de eşit yakın, net değil: ' + T.map(function (v) { return esc(v.g.coin); }).join(", ") + '.</p>' : "") + '</div>' +
      '<p class="note" style="margin-top:8px">Yalnızca fiyat bilgisidir. Geçmiş testte girişe yakın olmanın kazancı artırdığı görülmedi.</p></section>';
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
      '<li><b>🎯 Yüksek ihtimalli poz</b>, açılışla birlikte aynı yönde en az ' + R.min_traders + ' kişi olunca bildirimin başlığına yazılır. Eski pozisyonlar da sayıma girer. Bu ekranda, en az ' + R.min_traders + ' kişi aynı yöndeyken ters yönde hiç kimse yoksa paritenin altında da görünür.</li>' +
      '<li><b>🏅 Paritesinde başarılı</b>, o trader\'ın bu paritede 7\'den fazla işlem yapıp %80\'den fazlasını kazandığını ve toplamda kârda olduğunu gösterir.</li>' +
      '<li><b>👑</b> BTC\'de 🏅 şartını sağlıyor. <b>✅</b> ANT\'te başarılı: en az 5 işlem, en az %60 kazanç, net kâr. <b>🤴</b> ANT\'te başarılı ve BTC\'de de işlemlerinin yarısından fazlasını kazanıp net kârda.</li>' +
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
      var c = (t.skill || {}).c || {}, g = Object.keys(c).filter(function (k) { return good(c[k]); });
      return { t: t, c: c, g: g, ps: ps, eq: eq, m: m, loss: loss, pnl: pnl, lev: eq > 0 ? v / eq : 0, w: w };
    });
    var S = { warn: ["Uyarısı olanlar önce", function (a, b) { return b.w.length - a.w.length || b.eq - a.eq; }], skill: ["Başarılı paritesi olanlar önce", function (a, b) { return b.g.length - a.g.length || b.eq - a.eq; }], r90: ["Son 3 ay getirisi", function (a, b) { return (b.m.ret_90 == null ? -9 : b.m.ret_90) - (a.m.ret_90 == null ? -9 : a.m.ret_90); }],
      eq: ["Bakiye", function (a, b) { return b.eq - a.eq; }], pnl: ["Açık zarar (bakiyeye göre)", function (a, b) { return (a.eq ? a.loss / a.eq : 0) - (b.eq ? b.loss / b.eq : 0); }], n: ["Açık pozisyon sayısı", function (a, b) { return b.ps.length - a.ps.length; }] };
    if (!S[tsort]) tsort = "warn"; L.sort(S[tsort][1]);
    var warn = L.filter(function (x) { return x.w.length; }).length, idle = L.filter(function (x) { return !x.ps.length; }).length;
    return '<div class="lead"><h1>' + L.length + ' trader izleniyor</h1><p>' + (warn ? warn + ' tanesinde uyarı var. ' : 'Hiçbirinde uyarı yok. ') + (idle ? idle + ' kişinin şu an açık pozisyonu yok. ' : "") + 'Liste sabit: bot kendiliğinden kimseyi eklemez ya da çıkarmaz.</p></div>' + experts(L) +
      '<section><header><h2>Listedekiler</h2><label class="note">Sırala <select id="tsort">' + Object.keys(S).map(function (k) { return '<option value="' + k + '"' + (k === tsort ? " selected" : "") + '>' + S[k][0] + '</option>'; }).join("") + '</select></label></header><div class="sheet"><div class="t-head" aria-hidden="true"><span>Trader</span><span>Son 3 ay</span><span>Bakiyesi</span><span>Açık kâr/zarar</span><span>Pozisyon</span><span>Kaldıraç</span></div>' +
      L.map(function (x) {
        var t = x.t, m = x.m;
        return '<details class="t-row"' + det("t" + t.a) + '><summary><div><span class="id">' + id(t.a) + '</span>' + (x.w.length ? '<br><span class="badge">' + x.w.map(esc).join(", ") + '</span>' : "") + (x.g.length ? '<br><span class="badge gold">🏅 ' + x.g.slice(0, 4).map(short).join(", ") + (x.g.length > 4 ? " +" + (x.g.length - 4) : "") + '</span>' : "") + '</div>' +
          '<div class="c"><small>Son 3 ay</small>' + col(m.ret_90, pct(m.ret_90, 0)) + '</div><div class="c"><small>Bakiyesi</small>' + usd(x.eq) + '</div>' +
          '<div class="c"><small>Açık kâr/zarar</small>' + (x.ps.length ? col(x.pnl, usd(x.pnl, true)) : '<span class="muted">pozisyon yok</span>') + '</div>' +
          '<div class="c hide"><small>Pozisyon</small>' + x.ps.length + '</div><div class="c hide"><small>Kaldıraç</small>' + num(x.lev, 1) + 'x</div><span class="chev" aria-hidden="true">›</span></summary><div class="in">' +
          '<dl class="facts">' + [["Sharpe", num(m.sharpe, 2)], ["En kötü ayı", pct(m.worst_month, 0)], ["Son 12 ay", pct(m.ret_365, 0)], ["Kârlı ay oranı", m.profitable_share == null ? "–" : "%" + Math.round(m.profitable_share * 100)],
            ["Geçmişi", m.history_days ? Math.round(m.history_days / 30.4) + " ay" : "–"], ["Toplam kaldıraç", num(x.lev, 1) + "x"]].map(function (f) { return '<div><dt>' + f[0] + '</dt><dd>' + f[1] + '</dd></div>'; }).join("") + '</dl>' +
          (x.ps.length ? ptable(x.ps.slice(0, 25), false) + (x.ps.length > 25 ? '<p class="note">En büyük 25 pozisyon gösteriliyor, toplam ' + x.ps.length + '.</p>' : "") : "") +
          perf(x.c) +
          '<p>' + out(t.a, "Hyperdash\'te aç") + '</p></div></details>'; }).join("") + '</div></section>' +
      (data.changes.length ? '<section><header><h2>Son liste değişiklikleri</h2></header>' + changes() + '</section>' : "");
  }

  // Paritesinde başarılı trader'lar: bütün liste
  function experts(L) {
    var X = [], n = L.filter(function (x) { return x.t.skill; }).length;
    L.forEach(function (x) { x.g.forEach(function (c) { X.push({ a: x.t.a, c: c, r: x.c[c], on: x.ps.filter(function (p) { return p.c === c; })[0] }); }); });
    X.sort(function (a, b) { return (b.on ? 1 : 0) - (a.on ? 1 : 0) || b.r[1] / b.r[0] - a.r[1] / a.r[0] || b.r[0] - a.r[0]; });
    var h = '<section><header><div><h2>🏅 Paritesinde başarılı trader\'lar' + (X.length ? ' (' + X.length + ')' : "") + '</h2><p class="note">Bir paritede 7\'den fazla işlem yapıp %80\'den fazlasını kazanan ve o paritede net kârda olanlar. Yaklaşık 6 saatte bir güncellenir.</p></div></header>';
    if (n < L.length) h += '<p class="note" style="margin-bottom:10px">' + (n ? n + ' trader ölçüldü, ' + (L.length - n) + ' trader sırada.' : 'Bot işlem geçmişlerini okuyor. İlk sonuçlar birkaç dakika içinde burada görünür.') + '</p>';
    var I = [["🤴 ", "BTC ve ANT"], ["👑 ", "BTC"], ["✅ ", "ANT"]].map(function (k) { return [k, L.filter(function (x) { return iconFor(x.c) === k[0]; }).map(function (x) { return out(x.t.a, x.t.a.slice(0, 6)); })]; }).filter(function (k) { return k[1].length; });
    if (I.length) h += '<div class="msg icons">' + I.map(function (k) { return '<div><b>' + k[0][0] + k[0][1] + '</b> ' + k[1].join(", ") + '</div>'; }).join("") + '</div>';
    if (!X.length) return h + (n ? '<div class="empty"><b>Şu an bu şartı sağlayan yok</b>Biri sağlayınca burada görünür.</div>' : "") + '</section>';
    return h + '<div class="sheet"><table class="tb"><thead><tr><th>Trader</th><th>Parite</th><th>Başarı oranı</th><th>Kazanç / işlem</th><th>Net kâr</th><th>Şu anki pozisyonu</th></tr></thead><tbody>' + X.map(function (x) {
      return '<tr><td>' + out(x.a, id(x.a)) + '</td><td data-l="Parite"><b>' + short(x.c) + '</b></td><td data-l="Başarı oranı">' + rate(x.r) + '</td><td data-l="Kazanç / işlem">' + x.r[1] + ' / ' + x.r[0] + '</td><td data-l="Net kâr">' + col(x.r[2], usd(x.r[2], true)) + '</td>' +
        '<td data-l="Pozisyonu">' + (x.on ? '<span class="side ' + x.on.side + '">' + yon(x.on.side) + '</span>' : '<span class="muted">yok</span>') + '</td></tr>'; }).join("") + '</tbody></table></div>' +
      '</section>';
  }
  function perf(c) {
    var K = Object.keys(c).sort(function (a, b) { return c[b][0] - c[a][0]; });
    if (!K.length) return "";
    return '<div><h3 class="sub">Parite performansı</h3><table class="tb"><thead><tr><th>Parite</th><th>Başarı oranı</th><th>Kazanç / işlem</th><th>Net kâr</th></tr></thead><tbody>' + K.slice(0, 10).map(function (k) {
      return '<tr><td><b>' + short(k) + '</b>' + (good(c[k]) ? ' <span class="newtag">🏅 başarılı</span>' : "") + '</td><td data-l="Başarı oranı">' + rate(c[k]) + '</td><td data-l="Kazanç / işlem">' + c[k][1] + ' / ' + c[k][0] + '</td><td data-l="Net kâr">' + col(c[k][2], usd(c[k][2], true)) + '</td></tr>'; }).join("") + '</tbody></table>' +
      '<p class="note">En çok işlem yaptığı ' + (K.length > 10 ? "10 parite" : "pariteler") + ', en az 5 işlem.</p></div>';
  }

  function changes() {
    var outk = { risk: 1, perf: 1, quality: 1, swap: 1, remove: 1 };
    return '<div class="feed">' + data.changes.slice(0, 10).map(function (c) {
      return '<div class="ev"><time>' + when(c.t) + '</time><div><span class="kind ' + (outk[c.kind] ? 'out">Çıkarıldı' : 'in">Eklendi') + '</span>' + out(c.a, esc(c.label || id(c.a))) + '</div></div>'; }).join("") + '</div>';
  }

  // ---------------------------------------------------------------- Sıralama
  // Bütün liste, listeye giriş gününden bağımsız (hl_watcher.py full_board)
  function ranks2() {
    var P = ["3 gün", "1 hafta", "1 ay", "3 ay"], i = r2[0] >= 0 && r2[0] < 4 ? r2[0] : 2, s = r2[1] > 0 ? 1 : -1;
    var L = data.traders.map(function (t) { var b = t.board || {}; return { a: t.a, f: b.f || [], u: b.u || [], at: b.f ? b.t : null }; }), M = L.filter(function (x) { return x.at; });
    if (!M.length) return '<div class="lead"><h1>Sıralama2 hazırlanıyor</h1><p>Bot trader\'ların kâr ve zararlarını topluyor. İlk sonuçlar birkaç dakika içinde burada görünür.</p></div>';
    M.sort(function (x, y) { var a = x.f[i], b = y.f[i]; return a == null ? (b == null ? 0 : 1) : b == null ? -1 : s * (a - b); });
    var up = M.filter(function (x) { return x.f[i] > 0; }).length, dn = M.filter(function (x) { return x.f[i] < 0; }).length, wait = L.length - M.length;
    return '<div class="lead"><h1>Son ' + ["3 günde", "1 haftada", "1 ayda", "3 ayda"][i] + ' ' + up + ' trader kârda, ' + dn + ' trader zararda</h1><p>Trader\'ların kendi hesaplarındaki kâr ve zarar. Listeye ne zaman girdiklerine bakılmaz. Açık pozisyonlar dahil, para yatırma ve çekme ayıklanmış.</p></div>' +
      '<section><p class="note" style="margin-bottom:8px">Sıralamak için döneme dokun; bir daha dokununca sıra tersine döner.</p><div class="sheet"><table class="r2"><thead><tr><th>Trader</th>' + P.map(function (p, k) {
        return '<th aria-sort="' + (k === i ? (s < 0 ? "descending" : "ascending") : "none") + '"><button data-r2="' + k + '">' + p + (k === i ? (s < 0 ? " ▼" : " ▲") : "") + '</button></th>'; }).join("") + '</tr></thead><tbody>' +
      M.map(function (x) { return '<tr><td>' + out(x.a, id(x.a)) + '</td>' + P.map(function (p, k) {
        return '<td' + (k === i ? ' class="on"' : "") + '>' + (x.f[k] == null ? '<span class="muted">yok</span>' : col(x.f[k], pct(x.f[k])) + (x.u[k] == null ? "" : '<small>' + usd(x.u[k], true) + '</small>')) + '</td>'; }).join("") + '</tr>'; }).join("") + '</tbody></table></div>' +
      '<p class="note" style="margin-top:10px">Üstteki yüzde getiri, alttaki dolar kâr veya zarar. "yok": hesap o kadar eski değil ya da bakiyesi ölçülemeyecek kadar küçük. 3 ay değeri daha seyrek kayıtlardan hesaplandığı için yaklaşıktır. Her trader yaklaşık saatte bir ölçülür.' + (wait ? ' ' + wait + ' trader henüz ölçülmedi.' : "") + '</p></section>';
  }
  function ranks() {
    var B = [["Son 3 gün", 3], ["Son 1 hafta", 7], ["Son 1 ay", 30]], now = Date.now();
    var L = data.traders.map(function (t) { return { a: t.a, r: (t.board || {}).r || [], at: (t.board || {}).t, d: t.since ? (now - Date.parse(t.since)) / 864e5 : null }; }), M = L.filter(function (x) { return x.at; });
    if (!M.length) return '<div class="lead"><h1>Sıralama hazırlanıyor</h1><p>Bot trader\'ların getirilerini topluyor. İlk sonuçlar birkaç dakika içinde burada görünür.</p></div>';
    function pick(i, s) { return M.filter(function (x) { return x.r[i] != null && s * x.r[i] >= 0.0005; }).sort(function (x, y) { return s * (y.r[i] - x.r[i]); }).slice(0, 5); }
    function rows(l, i, s, max) {
      if (!l.length) return '<p class="note">' + (s > 0 ? "Bu dönemde kazanan yok." : "Bu dönemde kaybeden yok.") + '</p>';
      return '<ol class="rank ' + (s > 0 ? "up" : "down") + '">' + l.map(function (x) {
        return '<li><div class="r-t">' + out(x.a, id(x.a)) + (x.d != null && x.d < B[i][1] ? '<span>' + (x.d < 1 ? Math.max(1, Math.round(x.d * 24)) + " saattir" : Math.floor(x.d) + " gündür") + ' listede</span>' : "") + '<b>' + pct(x.r[i]) + '</b></div><i style="width:' + Math.max(1.5, Math.abs(x.r[i]) / max * 100).toFixed(1) + '%"></i></li>'; }).join("") + '</ol>';
    }
    var young = L.filter(function (x) { return x.d != null && x.d < 7; }).length, wait = L.length - M.length, old = Math.min.apply(null, M.map(function (x) { return x.at; }));
    return '<div class="lead"><h1>Trader sıralaması</h1><p>Listendeki trader\'ların kendi hesaplarındaki getiri; açık pozisyonlar dahil, para yatırma ve çekme ayıklanmış. Listeye dönem başladıktan sonra girenler, girdikleri andan beri ölçülür.</p></div>' +
      (young > L.length / 2 ? '<div class="msg">' + L.length + ' trader\'ın ' + young + ' tanesi listeye son bir haftada girdi. Bu yüzden üç sıralama şimdilik birbirine benzer, günler geçtikçe ayrışır.</div>' : "") +
      '<section><div class="boards">' + B.map(function (b, i) {
        var u = pick(i, 1), d = pick(i, -1), max = Math.max.apply(null, u.concat(d).map(function (x) { return Math.abs(x.r[i]); }).concat([0.0001]));
        return '<div class="sheet"><h2>' + b[0] + '</h2><h3>En çok kazananlar</h3>' + rows(u, i, 1, max) + '<h3>En çok kaybedenler</h3>' + rows(d, i, -1, max) + '</div>'; }).join("") + '</div>' +
      '<p class="note" style="margin-top:10px">Her trader yaklaşık saatte bir ölçülür; en eski ölçüm ' + ago(old) + '.' + (wait ? ' ' + wait + ' trader henüz ölçülmedi.' : "") + '</p></section>';
  }

  // ---------------------------------------------------------------- Karne
  function card() {
    var C = data.signals.card, cost = data.signals.rules.card_cost, need = 50;
    if (!C || !(C.open.length || C.hist.length)) return '<div class="lead"><h1>Karne ilk sinyalle başlar</h1><p>Bot her yeni sinyale sanal olarak girer, o yönde 3 kişiden az kalınca çıkar ve sonucu buraya yazar. Böylece gerçek paranla girmeden önce sinyallerin işe yarayıp yaramadığını görürsün.</p></div>' +
      '<div class="empty"><b>Henüz yeni sinyal çıkmadı</b>Şu an açık olan ortaklıklar sayılmaz; yalnızca bundan sonra gelen sinyaller kaydedilir.</div>';
    function avg(v) { return v.reduce(function (a, b) { return a + b; }, 0) / v.length; }
    function name(k) { var x = k.split("|"); return '<b>' + esc(x[0].split(":").pop()) + '</b> <span class="side ' + x[1] + '">' + yon(x[1]) + '</span>'; }
    function side(g) {
      var H = C.hist.filter(function (x) { return x.g === g; }), O = C.open.filter(function (x) { return x.g === g; }), r = H.map(function (x) { return x.r - cost; }), d = H.concat(O).filter(function (x) { return x.d != null; }).map(function (x) { return x.d - cost; });
      return '<div class="' + (g ? "strong" : "") + '"><h2>' + (g ? "⭐ Güçlü sinyaller" : "Zayıf sinyaller") + '</h2>' +
        (r.length ? '<div><div class="res ' + cls(avg(r)) + '">' + pct(avg(r)) + '</div><p class="note">sinyal başına ortalama</p></div>' : '<p class="note">Henüz biten yok.</p>') +
        '<dl class="facts"><div><dt>Biten / süren</dt><dd>' + H.length + ' / ' + O.length + '</dd></div>' + (r.length ? '<div><dt>Kazandıran</dt><dd>%' + Math.round(r.filter(function (v) { return v > 0; }).length / r.length * 100) + '</dd></div><div><dt>En iyi, en kötü</dt><dd>' + pct(Math.max.apply(null, r)) + ', ' + pct(Math.min.apply(null, r)) + '</dd></div>' +
          '<div><dt>%10\'dan çok terse giden</dt><dd>' + H.filter(function (x) { return x.m <= -0.1; }).length + '</dd></div>' : "") + (d.length ? '<div><dt>1 gün tutulsaydı</dt><dd>' + pct(avg(d)) + '</dd></div>' : "") + '</dl></div>';
    }
    var n = C.hist.filter(function (x) { return x.g; }).length;
    var h = '<div class="lead"><h1>' + (n < need ? "Karar için daha erken" : "Karne karar vermeye yetecek kadar doldu") + '</h1><p>' + need + ' biten güçlü sinyalden ' + n + ' tanesi tamam. Sonuçlar kaldıraçsız, masraf dahil, fonlama hariç.</p><div class="prog" role="img" aria-label="' + n + ' / ' + need + '"><i style="width:' + Math.min(100, n / need * 100) + '%"></i></div></div>' +
      '<div class="duel">' + side(1) + side(0) + '</div>';
    if (C.open.length) h += '<section><header><h2>Süren sinyaller</h2></header><div class="sheet"><table class="tb"><thead><tr><th>Sinyal</th><th>Tür</th><th>Geldiği fiyat</th><th>Ne zaman</th><th>Şu ana kadar</th><th>En kötü an</th></tr></thead><tbody>' + C.open.slice().sort(function (a, b) { return b.t - a.t; }).map(function (x) {
      return '<tr><td>' + name(x.k) + '</td><td data-l="Tür">' + (x.g ? "⭐ güçlü" : "zayıf") + '</td><td data-l="Geldiği fiyat">' + px(x.p) + '</td><td data-l="Ne zaman">' + ago(x.t) + '</td><td data-l="Şu ana kadar">' + col(x.l - cost, pct(x.l - cost)) + '</td><td data-l="En kötü an">' + pct(x.m) + '</td></tr>'; }).join("") + '</tbody></table></div></section>';
    if (C.hist.length) h += '<section><header><h2>Son biten sinyaller</h2></header><div class="sheet"><table class="tb"><thead><tr><th>Sinyal</th><th>Tür</th><th>Sürdü</th><th>Bitti</th><th>Sonuç</th><th>En kötü an</th></tr></thead><tbody>' + C.hist.slice(-25).reverse().map(function (x) {
      var s = (x.e - x.t) / 36e5; return '<tr><td>' + name(x.k) + '</td><td data-l="Tür">' + (x.g ? "⭐ güçlü" : "zayıf") + '</td><td data-l="Sürdü">' + (s < 48 ? Math.max(1, Math.round(s)) + " saat" : Math.round(s / 24) + " gün") + '</td><td data-l="Bitti">' + ago(x.e) + '</td><td data-l="Sonuç">' + col(x.r - cost, pct(x.r - cost)) + '</td><td data-l="En kötü an">' + pct(x.m) + '</td></tr>'; }).join("") + '</tbody></table></div></section>';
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

  document.addEventListener("visibilitychange", function () { if (!document.hidden && data) load(false); });
  load(true);
})();
</script>
</body>
</html>`;
