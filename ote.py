#!/usr/bin/env python3
"""
OTE Desk — separate PAPER bot for Shammas (2026-12-29).
Fibonacci Optimal Trade Entry (ICT) + all 13 Routine Desk agents
+ 3 new agents: FIB, CONFLUENCE, PRECISION (16 total, gate 11/16).

Advanced vs Market Monitor + Routine Desk:
  * Pinpoint levels: impulse leg A->B, Fib 0.500/0.618/0.705/0.790,
    entry limit at 0.705, SL beyond leg origin, TP1 +1.5R (50% partial,
    SL to entry), TP2 +2R, TP3 +3R, invalidation + 24h expiry.
  * Confluence: liquidity sweep before leg, FVG overlap with OTE zone,
    HTF EMA bias, killzone session, news-sentiment (Routine FUND).
  * Only Grade A/A+ (>=65) + >=11/16 agents + no veto + SIZER ok
    creates a paper pending limit. Paper $100, 1% risk, max 2 open,
    max 2/day, daily loss stop 2%. No broker, no real orders.
  * Backtest basis (Dukascopy CFD 1H ~3y, TP2R): Gold +176.7R,
    US100 +160.6R, SPX +216.7R — mechanical, not proof. Paper is judge.

Usage: python3 ote.py scan | status
"""
import json, os, sys
from datetime import datetime, timezone, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)  # routine.py bundled beside ote.py (GitHub Actions standalone)
sys.path.insert(0, os.path.expanduser("~/workspace/routine-desk-bot"))
import routine as R  # 13 agents, Deriv feed, news

STATE = os.path.join(HERE, "state.json")
DESK = os.path.join(HERE, "desk.json")
DASH = os.path.join(HERE, "dashboard.html")
MARKETS = [m for m in R.MARKETS if m["id"] in ("gold", "nasdaq", "spx")]
OTE = 0.705
GATE = 11  # of 16

def load_state():
    if os.path.exists(STATE):
        return json.load(open(STATE))
    return {"balance": 100.0, "open": [], "pending": [], "closed": 0, "wins": 0,
            "closed_pnl": [], "trades_today": {}, "log": []}

def save_state(s): json.dump(s, open(STATE, "w"), indent=2)

def fetch_candles(m, gran=3600, count=200):
    sym = R.DERIV_SYMBOLS[m["id"]]
    s, buf = R._deriv_ws()
    try:
        R._ws_send(s, json.dumps({"ticks_history": sym, "style": "candles",
                                  "granularity": gran, "count": count, "end": "latest"}))
        msg, buf = R._ws_recv(s, buf)
        candles = json.loads(msg).get("candles") or []
    finally:
        try: s.close()
        except Exception: pass
    rows = [{"t": int(c["epoch"]), "o": float(c["open"]), "h": float(c["high"]),
             "l": float(c["low"]), "c": float(c["close"])} for c in candles]
    if len(rows) >= 60:
        return rows
    # Deriv 15m fallback aggregated to 1h when OTC 1h history thin
    s2, buf2 = R._deriv_ws()
    try:
        R._ws_send(s2, json.dumps({"ticks_history": sym, "style": "candles",
                                   "granularity": 900, "count": 800, "end": "latest"}))
        msg, buf2 = R._ws_recv(s2, buf2)
        c15 = json.loads(msg).get("candles") or []
    finally:
        try: s2.close()
        except Exception: pass
    agg = {}
    for c in c15:
        h = int(c["epoch"]) // 3600 * 3600
        a = agg.setdefault(h, {"t": h, "o": float(c["open"]), "h": float(c["high"]),
                               "l": float(c["low"]), "c": float(c["close"])})
        a["h"] = max(a["h"], float(c["high"])); a["l"] = min(a["l"], float(c["low"]))
        a["c"] = float(c["close"])
    return [agg[k] for k in sorted(agg)]

def pivots(rows, k=2):
    hi, lo = [], []
    for i in range(k, len(rows) - k):
        if all(rows[i]["h"] > rows[i+j]["h"] for j in range(-k, k+1) if j): hi.append((i, rows[i]["h"]))
        if all(rows[i]["l"] < rows[i+j]["l"] for j in range(-k, k+1) if j): lo.append((i, rows[i]["l"]))
    return hi, lo

def find_ote(rows, price):
    """Most recent BOS impulse leg each direction; pinpoint Fib levels."""
    hi, lo = pivots(rows)
    setups = []
    # LONG: low pivot -> high pivot breaking previous high (BOS up)
    for li, lv in lo[-12:]:
        cand = [(i, v) for i, v in hi if i > li]
        if not cand: continue
        hi_i, hi_v = cand[0]
        prev = [v for i, v in hi if i < li]
        if not prev or hi_v <= prev[-1]: continue
        leg = hi_v - lv
        if leg <= 0: continue
        entry = hi_v - OTE * leg; sl = lv; risk = entry - sl
        if risk <= 0: continue
        setups.append(mk_setup("LONG", li, lv, hi_i, hi_v, entry, sl, risk, rows, price))
    for hi_i, hi_v in hi[-12:]:
        cand = [(i, v) for i, v in lo if i > hi_i]
        if not cand: continue
        li, lv = cand[0]
        prev = [v for i, v in lo if i < hi_i]
        if not prev or lv >= prev[-1]: continue
        leg = hi_v - lv
        if leg <= 0: continue
        entry = lv + OTE * leg; sl = hi_v; risk = sl - entry
        if risk <= 0: continue
        setups.append(mk_setup("SHORT", hi_i, hi_v, li, lv, entry, sl, risk, rows, price))
    # freshest leg, entry not yet invalidated (price hasn't crossed SL),
    # entry still ahead of price (limit not already passed through zone)
    valid = []
    for s in setups:
        if s["side"] == "LONG" and price > s["sl"] and price > s["fib"]["0.790"]:
            valid.append(s)
        if s["side"] == "SHORT" and price < s["sl"] and price < s["fib"]["0.790"]:
            valid.append(s)
    valid.sort(key=lambda s: s["leg_end_i"], reverse=True)
    return valid[0] if valid else None

def mk_setup(side, a_i, a_v, b_i, b_v, entry, sl, risk, rows, price):
    d = 1 if side == "LONG" else -1
    leg = abs(b_v - a_v)
    fib = {f"{f:.3f}": round(b_v - d * f * leg, 5) for f in (0.5, 0.618, 0.705, 0.79)}
    # FVG overlap: gap in impulse leg intersecting OTE zone 0.618-0.79
    zone_lo, zone_hi = sorted([fib["0.618"], fib["0.790"]])
    fvg = False
    for k in range(a_i + 2, b_i + 1):
        if d > 0 and rows[k]["l"] > rows[k-2]["h"]:
            if rows[k-2]["h"] <= zone_hi and rows[k]["l"] >= zone_lo: fvg = True
        if d < 0 and rows[k]["h"] < rows[k-2]["l"]:
            if rows[k]["h"] <= zone_hi and rows[k-2]["l"] >= zone_lo: fvg = True
    # liquidity sweep before leg origin (wick beyond prior swing, close back)
    sweep = False
    for k in range(max(0, a_i - 10), a_i):
        if d > 0 and rows[k]["l"] < a_v and rows[k]["c"] > a_v: sweep = True
        if d < 0 and rows[k]["h"] > a_v and rows[k]["c"] < a_v: sweep = True
    return {"side": side, "leg_a": a_v, "leg_b": b_v, "leg_end_i": b_i,
            "fib": fib, "entry": round(entry, 5), "sl": round(sl, 5),
            "tp1": round(entry + d * 1.5 * risk, 5), "tp2": round(entry + d * 2 * risk, 5),
            "tp3": round(entry + d * 3 * risk, 5), "risk_dist": round(risk, 5),
            "fvg_overlap": fvg, "sweep_before": sweep,
            "dist_to_entry_pct": round(abs(price - entry) / price * 100, 3)}

def extra_agents(mk, setup, state, today):
    """FIB + CONFLUENCE + PRECISION on top of Routine Desk's 13."""
    votes = []
    if not setup:
        for name, role in [("FIB", "OTE zone quality"), ("CONFLUENCE", "Sweep/FVG/session stack"),
                           ("PRECISION", "Level accuracy / RR")]:
            votes.append({"agent": name, "role": role, "vote": "NO", "conf": 0,
                          "reason": "No valid OTE leg (BOS + fresh 0.705 zone) right now"})
        return votes
    side = setup["side"]
    zone_w = abs(setup["fib"]["0.790"] - setup["fib"]["0.618"])
    fib_ok = setup["dist_to_entry_pct"] <= 1.5
    votes.append({"agent": "FIB", "role": "OTE zone quality",
                  "vote": side if fib_ok else "NO", "conf": 85 if fib_ok else 40,
                  "reason": f"Leg {setup['leg_a']:,.2f}->{setup['leg_b']:,.2f}, OTE 0.705 @ {setup['entry']:,.2f}, "
                            f"zone width {zone_w:,.2f}, price {setup['dist_to_entry_pct']:.2f}% from entry"})
    hour = datetime.now(timezone.utc).hour
    killzone = (7 <= hour < 10.5) or (12.5 <= hour < 16)
    pts = sum([setup["fvg_overlap"], setup["sweep_before"], killzone])
    votes.append({"agent": "CONFLUENCE", "role": "Sweep/FVG/session stack",
                  "vote": side if pts >= 2 else "NO", "conf": round(pts / 3 * 100),
                  "reason": f"{'FVG overlaps OTE zone' if setup['fvg_overlap'] else 'no FVG overlap'}, "
                            f"{'liquidity swept before leg' if setup['sweep_before'] else 'no pre-leg sweep'}, "
                            f"{'killzone' if killzone else 'off-killzone'} ({pts}/3)"})
    rr2 = abs(setup["tp2"] - setup["entry"]) / setup["risk_dist"]
    prec_ok = rr2 >= 1.9 and setup["risk_dist"] >= 0.25 * mk.get("atr1h", 0)
    votes.append({"agent": "PRECISION", "role": "Level accuracy / RR",
                  "vote": side if prec_ok else "NO", "conf": 90 if prec_ok else 30,
                  "reason": f"Entry {setup['entry']:,.2f} SL {setup['sl']:,.2f} TP1 {setup['tp1']:,.2f} "
                            f"TP2 {setup['tp2']:,.2f} TP3 {setup['tp3']:,.2f} = {rr2:.1f}R to TP2, "
                            f"50% partial +1.5R then SL->entry, expiry 24h"})
    return votes

def manage(state, prices):
    """Fill pending limits, partial/BE, TP2/SL closes. Paper only."""
    now = datetime.now(timezone.utc)
    for p in list(state["pending"]):
        price = prices.get(p["market"])
        if price is None: continue
        if now > datetime.fromisoformat(p["expires"]):
            state["pending"].remove(p); state["log"].append(f"{p['name']} {p['side']} OTE expired unfilled")
            continue
        filled = price <= p["entry"] if p["side"] == "LONG" else price >= p["entry"]
        if filled:
            state["pending"].remove(p); p["filled_at"] = now.isoformat(); p["partial_done"] = False
            state["open"].append(p); state["log"].append(f"{p['name']} {p['side']} OTE filled @ {p['entry']}")
    for p in list(state["open"]):
        price = prices.get(p["market"])
        if price is None: continue
        d = 1 if p["side"] == "LONG" else -1
        r_now = d * (price - p["entry"]) / p["risk_dist"]
        if not p.get("partial_done") and r_now >= 1.5:
            p["partial_done"] = True; p["sl"] = p["entry"]
            state["log"].append(f"{p['name']} +1.5R partial 50% (+0.75R locked), SL->entry")
        hit_sl = price <= p["sl"] if d > 0 else price >= p["sl"]
        hit_tp = price >= p["tp2"] if d > 0 else price <= p["tp2"]
        if hit_sl or hit_tp:
            if hit_tp: r = 0.75 + 1.0 if p.get("partial_done") else 2.0
            else: r = 0.75 if p.get("partial_done") else -1.0
            pnl = round(state["balance"] * 0.01 * r, 2)
            state["balance"] = round(state["balance"] + pnl, 2)
            state["closed"] += 1; state["wins"] += 1 if pnl > 0 else 0
            state["closed_pnl"].append({"name": p["name"], "pnl": pnl, "r": r, "votes": p.get("votes", []), "side": p["side"]})
            state["open"].remove(p)
            state["log"].append(f"{p['name']} {p['side']} closed {'TP2' if hit_tp else 'SL/BE'} {r:+.2f}R ${pnl:+.2f}")


# --- Telegram alerts (closed-app): token/chat from env (GitHub Actions secrets).
# Events: ORDER PENDING placed, RUNNING filled, +1.5R partial/BE, closed TP/SL, expired.
# Deduped via state["alerted"] keys; no token -> prints dry-run, never crashes scan.
def _tg_send(text):
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chats = [c.strip() for c in os.environ.get("TELEGRAM_CHAT_ID", "").split(",") if c.strip()]
    if not token or not chats:
        print("TELEGRAM (dry-run, secrets not set):", text.replace(chr(10), " | "))
        return False
    import urllib.request
    ok = True
    for chat in chats:
        try:
            req = urllib.request.Request(
                f"https://api.telegram.org/bot{token}/sendMessage",
                data=json.dumps({"chat_id": chat, "text": text}).encode(),
                headers={"Content-Type": "application/json"})
            urllib.request.urlopen(req, timeout=15).read()
        except Exception as e:
            print("TELEGRAM failed", chat, e); ok = False
    return ok

def _order_key(p):
    return f"{p.get('market')}:{p.get('side')}:{round(float(p.get('entry',0)),2)}"

def _order_card(icon, title, p, note):
    return (f"{icon} OTE Desk — {title}\n"
            f"{p['name']} {p['side']} · Grade {p.get('grade','A')} · {p.get('agree','')}\n"
            f"🎯 Entry {p['entry']:,.2f}\n🛑 SL {p['sl']:,.2f}\n"
            f"✅ TP1 {p['tp1']:,.2f} (+1.5R partial) · TP2 {p['tp2']:,.2f} (+2R) · TP3 {p['tp3']:,.2f}\n"
            f"{note}\nPaper only · https://shammashamza.github.io/ote-desk-bot/")

def telegram_events(state, prev_pending, prev_open, prev_closed):
    """Diff pre/post scan state, send one alert per genuine transition."""
    alerted = state.setdefault("alerted", [])
    def send(key, text):
        if key in alerted: return
        if _tg_send(text): alerted.append(key)  # failed/no-secret: retry next scan, never lose alert
    pend_now = {_order_key(p): p for p in state["pending"]}
    open_now = {_order_key(p): p for p in state["open"]}
    for k, p in pend_now.items():
        if k not in prev_pending and k not in prev_open:
            send(k+":pending", _order_card("🟡", "ORDER PENDING", p,
                 f"Limit waiting fill · expires {str(p.get('expires',''))[:16]} UTC"))
    for k, p in open_now.items():
        if k not in prev_open:
            send(k+":running", _order_card("🟢", "RUNNING — filled", p, "Entry reached — trade is live."))
        if p.get("partial_done"):
            send(k+":partial", _order_card("🛡️", "+1.5R PARTIAL — SL to entry", p,
                 "50% closed (+0.75R locked), rest running risk-free to TP2."))
    for k, p in prev_pending.items():
        if k not in pend_now and k not in open_now:
            send(k+":expired", _order_card("⌛", "ORDER EXPIRED unfilled", p, "No fill in 24h — order cancelled, no loss."))
    for c in state["closed_pnl"][prev_closed:]:
        icon = "✅" if c["r"] > 0 else "❌" if c["r"] < 0 else "🟡"
        send(f"closed:{c['name']}:{c['side']}:{state['closed']}:{c['r']}",
             f"{icon} OTE Desk — CLOSED {c['r']:+.2f}R (${c['pnl']:+.2f})\n"
             f"{c['name']} {c['side']} · Balance ${state['balance']:,.2f}\n"
             f"Paper only · https://shammashamza.github.io/ote-desk-bot/")
    state["alerted"] = alerted[-200:]

def correlation_block(market_id, side):
    """Block duplicate USD/index exposure vs Routine Desk open trades."""
    try:
        rd = json.load(open(os.path.expanduser("~/workspace/routine-desk-bot/state.json")))
    except Exception:
        try:  # hosted (GitHub Actions): read Routine Desk public state
            import urllib.request
            req = urllib.request.Request(
                "https://raw.githubusercontent.com/shammashamza/routine-desk-bot/main/state.json",
                headers={"User-Agent": "Mozilla/5.0"})
            rd = json.loads(urllib.request.urlopen(req, timeout=15).read())
        except Exception:
            return None
    usd_short = {"gold", "eurusd", "gbpusd", "audusd", "nzdusd"}
    def exp(mid, sd):
        if mid in usd_short: return -1 if sd == "LONG" else 1
        if mid in ("nasdaq", "spx"): return 1 if sd == "LONG" else -1
        return 0
    mine = exp(market_id, side)
    for p in rd.get("open", []):
        if exp(p.get("market", ""), p.get("side", "")) == mine and mine != 0:
            return f"Routine Desk already {p.get('name')} {p.get('side')} — same exposure"
    return None

def news_blackout():
    """ForexFactory USD red/orange window: -30m/+15m. Returns label or None."""
    try:
        import urllib.request
        req = urllib.request.Request("https://nfs.faireconomy.media/ff_calendar_thisweek.json",
                                     headers={"User-Agent": "Mozilla/5.0"})
        events = json.loads(urllib.request.urlopen(req, timeout=15).read())
        now = datetime.now(timezone.utc)
        for e in events:
            if e.get("country") != "USD" or e.get("impact") not in ("High", "Medium"):
                continue
            t = datetime.fromisoformat(e["date"].replace("Z", "+00:00"))
            if t - timedelta(minutes=30) <= now <= t + timedelta(minutes=15):
                return f"{e.get('title')} ({e.get('impact')}) {t.strftime('%H:%M')} UTC"
    except Exception:
        return None
    return None

def scan():
    state = load_state()
    prev_pending = {_order_key(p): p for p in state["pending"]}
    prev_open = {_order_key(p): dict(p) for p in state["open"]}
    prev_closed = len(state["closed_pnl"])
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    news, news_score = R.scan_news()
    cards, prices = [], {}
    for m in MARKETS:
        try:
            import time as _t
            for _try in range(3):
                try:
                    mk = R.fetch_market(m); rows = fetch_candles(m); break
                except Exception:
                    if _try == 2: raise
                    _t.sleep(2)
        except Exception as e:
            cards.append({"name": m["name"], "error": str(e)}); continue
        prices[m["id"]] = mk["price"]
        setup = find_ote(rows, mk["price"])
        # align agent direction with OTE side when setup exists
        if setup:
            mk["score"] = abs(mk["score"]) if setup["side"] == "LONG" else -abs(mk["score"])
        votes, agree13, _ = R.agent_votes(mk, news_score, state, today)
        votes = votes + extra_agents(mk, setup, state, today)
        side = setup["side"] if setup else ("LONG" if mk["score"] > 0 else "SHORT")
        agree = sum(1 for v in votes if v["vote"] == side)
        vetoed = any(v["vote"] == "VETO" for v in votes)
        grade = R.grade(mk["score"])
        decision = "NO TRADE"
        blackout = news_blackout()
        corr = correlation_block(m["id"], setup["side"]) if setup else None
        if blackout:
            votes.append({"agent": "NEWS GUARD", "role": "Red-folder blackout", "vote": "VETO",
                          "conf": 100, "reason": f"USD news window: {blackout} — no new trade"})
            vetoed = True
        if corr:
            votes.append({"agent": "CORR GUARD", "role": "Cross-bot exposure", "vote": "VETO",
                          "conf": 100, "reason": corr})
            vetoed = True
        if (setup and agree >= GATE and grade in ("A", "A+") and not vetoed
                and not any(p["market"] == m["id"] for p in state["open"] + state["pending"])
                and len(state["open"]) + len(state["pending"]) < 2
                and state["trades_today"].get(today, 0) < 2):
            decision = side
            state["pending"].append({**setup, "market": m["id"], "name": m["name"],
                "expires": (datetime.now(timezone.utc) + timedelta(hours=24)).isoformat(),
                "grade": grade, "agree": f"{agree}/16", "votes": votes})
            state["trades_today"][today] = state["trades_today"].get(today, 0) + 1
            state["log"].append(f"{m['name']} {side} OTE pending @ {setup['entry']} Grade {grade} {agree}/16")
        cards.append({"name": m["name"], "price": mk["price"], "score": mk["score"],
                      "candles": rows[-60:],
                      "grade": grade, "setup": setup, "votes": votes,
                      "agree": agree, "decision": decision, "feed": mk.get("feed", "TV")})
        print(f"{m['name']}: {mk['price']:,.2f} score {mk['score']:+.0f} Grade {grade} "
              f"agents {agree}/16 -> {decision}" +
              (f" | OTE {setup['side']} entry {setup['entry']:,.2f} SL {setup['sl']:,.2f} "
               f"TP2 {setup['tp2']:,.2f}" if setup else " | no OTE setup"))
    manage(state, prices)
    telegram_events(state, prev_pending, prev_open, prev_closed)
    save_state(state)
    desk = {"updated": datetime.now(timezone.utc).isoformat(), "balance": state["balance"],
            "open": state["open"], "pending": state["pending"], "cards": cards,
            "closed": state["closed"], "wins": state["wins"], "log": state["log"][-20:],
            "total_r": round(sum(c.get("r", 0) for c in state["closed_pnl"]), 2),
            "closed_pnl": state["closed_pnl"],
            "backtest": {"GOLD": "+176.7R · 746 trades · 42.9% · DD 13.8R",
                         "NASDAQ": "+160.6R · 647 trades · 43.3% · DD 10.7R",
                         "SPX500": "+216.7R · 685 trades · 45.5% · DD 9.6R"},
            "news": news[:8],
            "alerts": [{"title": f"{c['name']} {c['decision']} OTE Grade {c['grade']} {c['agree']}/16",
                        "body": (f"Entry {c['setup']['entry']:,.2f} SL {c['setup']['sl']:,.2f} "
                                 f"TP1 {c['setup']['tp1']:,.2f} TP2 {c['setup']['tp2']:,.2f} TP3 {c['setup']['tp3']:,.2f}")
                        if c.get("setup") else ""}
                       for c in cards if c.get("decision") not in (None, "NO TRADE")]}
    json.dump(desk, open(DESK, "w"), indent=2)
    write_dashboard(desk)
    print(f"Balance ${state['balance']:.2f} open {len(state['open'])} pending {len(state['pending'])}")

POPUP = '\n<div id=popup style="display:none;position:fixed;inset:0;background:rgba(0,0,0,.7);z-index:99;align-items:center;justify-content:center">\n <div style="background:#0d1f38;border:2px solid #e3b341;color:#eef4fb;border-radius:16px;padding:22px;max-width:420px;width:90%">\n  <h2 id=popTitle style="margin:0 0 8px"></h2><p id=popBody></p>\n  <button onclick="closePop()" style="background:linear-gradient(135deg,#e3b341,#b8860b);color:#1d1503;font-weight:800;border:0;border-radius:10px;padding:10px 22px;font-size:16px">OK</button>\n </div></div>\n<script>\nconst ALERTS = __ALERTS__;\nlet audioCtx=null;\nfunction beep(){try{audioCtx=audioCtx||new (window.AudioContext||window.webkitAudioContext)();\n [880,1174,1568].forEach((f,i)=>{const o=audioCtx.createOscillator(),g=audioCtx.createGain();\n o.frequency.value=f;o.connect(g);g.connect(audioCtx.destination);\n g.gain.setValueAtTime(.25,audioCtx.currentTime+i*.18);\n g.gain.exponentialRampToValueAtTime(.001,audioCtx.currentTime+i*.18+.35);\n o.start(audioCtx.currentTime+i*.18);o.stop(audioCtx.currentTime+i*.18+.4);});}catch(e){}}\nfunction showPop(title,body){document.getElementById(\'popTitle\').textContent=title;\n document.getElementById(\'popBody\').textContent=body;\n document.getElementById(\'popup\').style.display=\'flex\';beep();\n if(navigator.vibrate)navigator.vibrate([200,100,200]);\n if(window.Notification&&Notification.permission===\'granted\')new Notification(title,{body});}\nfunction closePop(){document.getElementById(\'popup\').style.display=\'none\';}\nfunction testPop(){if(window.Notification&&Notification.permission===\'default\')Notification.requestPermission();\n showPop(\'🎯 OTE Desk TEST ALERT\',\'NASDAQ SHORT Grade A 12/16 — Entry 27,963 SL 28,117 TP1 27,733 TP2 27,656 TP3 27,502\');}\nwindow.addEventListener(\'load\',()=>{ALERTS.forEach((a,i)=>setTimeout(()=>showPop(\'🎯 \'+a.title,a.body),600+i*800));});\n</script>\n'

def write_dashboard(desk):
    def esc(x): return str(x).replace("&", "&amp;").replace("<", "&lt;")
    cards = ""
    for c in desk["cards"]:
        if "error" in c:
            cards += f"<section class=card><h2>{c['name']}</h2><p class=bad>Feed error: {esc(c['error'])}</p></section>"
            continue
        st = c["setup"]; side = st["side"] if st else "-"
        side_cls = "long" if side == "LONG" else "short" if side == "SHORT" else ""
        dec_cls = "trade" if c["decision"] != "NO TRADE" else "notrade"
        pend = next((p for p in desk.get("pending", []) if p.get("name") == c["name"]), None)
        run = next((p for p in desk.get("open", []) if p.get("name") == c["name"]), None)
        if run:
            order_status = f"🟢 RUNNING — {run['side']} filled @ {run['entry']:,.2f}" + (" · partial done, SL at entry" if run.get("partial_done") else "")
            order_cls = "running"
        elif pend:
            order_status = f"🟡 ORDER PENDING — {pend['side']} limit @ {pend['entry']:,.2f} · waiting fill · expires {str(pend.get('expires',''))[:16]} UTC"
            order_cls = "pending"
        else:
            order_status = "⚪ No order — no pending / running trade"
            order_cls = "none"
        if st:
            # price ladder: TP3 TP2 TP1 ENTRY NOW SL (sorted by price desc)
            ladder_items = [("TP3 +3R", st["tp3"], "tp"), ("TP2 +2R", st["tp2"], "tp"),
                            ("TP1 +1.5R", st["tp1"], "tp"), ("ENTRY 0.705", st["entry"], "entry"),
                            ("NOW", c["price"], "now"), ("SL", st["sl"], "sl")]
            ladder_items.sort(key=lambda x: -x[1])
            ladder = "".join(f"<div class='rung {cls}'><span>{label}</span><b>{val:,.2f}</b></div>"
                             for label, val, cls in ladder_items)
            levels = f"""<div class=ladder>{ladder}</div>
            <div class=meta><span>Leg {st['leg_a']:,.2f} → {st['leg_b']:,.2f}</span>
            <span>Fib .618 {st['fib']['0.618']:,.2f}</span><span>.790 {st['fib']['0.790']:,.2f}</span>
            <span>{'✅ FVG overlap' if st['fvg_overlap'] else '— FVG'}</span>
            <span>{'✅ sweep' if st['sweep_before'] else '— sweep'}</span>
            <span>{st['dist_to_entry_pct']:.2f}% to entry</span></div>"""
        else:
            levels = "<p class=muted>No valid OTE setup — waiting for BOS leg + fresh 0.705 zone.</p>"
        agents = "".join(
            f"<div class='agent {'yes' if v['vote'] in ('LONG','SHORT') else 'veto' if v['vote']=='VETO' else ''}' "
            f"title=\"{esc(v['reason'])}\"><b>{v['agent']}</b><span>{v['vote']} · {v['conf']}%</span></div>"
            for v in c["votes"])
        cards += f"""<section class=card>
          <header><div><h2>{c['name']} <span class="side {side_cls}">{side}</span></h2>
          <div class=price>{c['price']:,.2f}</div></div>
          <div class="decision {dec_cls}">{c['decision']}<small>Grade {c['grade']} · {c['agree']}/16 agents</small></div></header>
          <div class=scorebar><div style="width:{min(100, abs(c['score']))}%" class="{'neg' if c['score']<0 else 'pos'}"></div></div>
          <div class="order {order_cls}">{order_status}</div>
          <div class=meta><span>Score {c['score']:+.0f}</span><span>Feed {c['feed']}</span><span>Gate 11/16 · A/A+ only</span></div>
          <canvas class=chart data-candles='{json.dumps(c.get("candles", []))}'
            data-setup='{json.dumps(st)}' width=1640 height=760></canvas>
          {levels}
          <div class=agents>{agents}</div>
          <details><summary>Agent reasons</summary><table>
          {''.join(f"<tr><td>{v['agent']}</td><td>{v['vote']}</td><td>{esc(v['reason'])}</td></tr>" for v in c['votes'])}
          </table></details></section>"""
    sample = """<section class="card sample"><h2>📌 Sample Trade — NASDAQ SHORT
      <small>illustration, not taken (Grade C)</small></h2>
      <div class=ladder>
      <div class="rung sl"><span>SL</span><b>28,117</b></div>
      <div class="rung entry"><span>ENTRY 0.705</span><b>27,963</b></div>
      <div class="rung now"><span>NOW</span><b>27,791</b></div>
      <div class="rung tp"><span>TP1 +1.5R</span><b>27,733</b></div>
      <div class="rung tp"><span>TP2 +2R</span><b>27,656</b></div>
      <div class="rung tp"><span>TP3 +3R</span><b>27,502</b></div></div>
      <p class=muted>Leg 28,117 → 27,596 · Fib .618 27,918 / .790 28,008 · ✅ FVG overlap · 24h expiry<br>
      Paper $100, 1% risk: SL <span class=bad>−$1.00</span> · TP1 partial locks <span class=good>+$0.75</span> ·
      TP2 total <span class=good>+$1.75</span></p></section>"""
    css = '''
*{box-sizing:border-box;-webkit-tap-highlight-color:transparent}
:root{--bg:#071426;--card:#0d1f38;--card2:#0a1930;--line:#1c3557;--txt:#eef4fb;--mut:#93a9c4;
--teal:#2dd4bf;--grn:#34d399;--red:#fb7185;--gold:#e3b341;--r:20px}
body{margin:0;background:radial-gradient(900px 420px at 50% -8%,#123a5e 0%,transparent 60%),
radial-gradient(700px 380px at 95% 0%,rgba(45,212,191,.14) 0%,transparent 55%),
radial-gradient(700px 400px at 0% 35%,rgba(227,179,65,.07) 0%,transparent 55%),var(--bg);
color:var(--txt);font-family:-apple-system,BlinkMacSystemFont,"SF Pro Display",system-ui,sans-serif;
padding:0 14px 48px;line-height:1.45}
.wrap{max-width:880px;margin:auto}
.topbar{position:sticky;top:0;z-index:20;backdrop-filter:blur(14px);background:rgba(7,20,38,.82);
margin:0 -14px;padding:14px 18px 10px;border-bottom:1px solid rgba(45,212,191,.18)}
.brand{display:flex;align-items:center;gap:12px;max-width:880px;margin:auto}
.logo{width:44px;height:44px;border-radius:14px;display:grid;place-items:center;font-size:22px;
background:linear-gradient(135deg,#0f766e,#134e4a);border:1px solid rgba(227,179,65,.55);
box-shadow:0 8px 24px rgba(20,184,166,.35)}
.brand h1{margin:0;font-size:21px}.brand p{margin:0;color:var(--mut);font-size:12.5px}
.live{margin-left:auto;display:flex;align-items:center;gap:7px;color:var(--teal);font-size:12px;font-weight:700;letter-spacing:1px}
.dot{width:9px;height:9px;border-radius:50%;background:var(--teal);box-shadow:0 0 0 0 rgba(45,212,191,.6);animation:pulse 2s infinite}
@keyframes pulse{70%{box-shadow:0 0 0 9px rgba(45,212,191,0)}100%{box-shadow:0 0 0 0 rgba(45,212,191,0)}}
.hero{margin:18px 0 6px;background:linear-gradient(135deg,rgba(20,184,166,.16),rgba(227,179,65,.08));
border:1px solid rgba(45,212,191,.3);border-radius:var(--r);padding:18px}
.hero h2{margin:0 0 4px;font-size:17px}.hero p{margin:0;color:var(--mut);font-size:13.5px}
.stats{display:grid;grid-template-columns:repeat(4,1fr);gap:10px;margin:14px 0}
.stat{background:var(--card);border:1px solid var(--line);border-radius:16px;padding:14px 8px;text-align:center}
.stat b{display:block;font-size:21px;font-variant-numeric:tabular-nums;color:var(--gold)}
.stat span{color:var(--mut);font-size:11px;text-transform:uppercase;letter-spacing:.8px}
.card{background:linear-gradient(180deg,#0e2242,#0a1930);border:1px solid var(--line);
border-radius:var(--r);padding:20px;margin:16px 0;box-shadow:0 16px 40px rgba(0,0,0,.45)}
.card.sample{border-color:rgba(227,179,65,.6)}
header{display:flex;justify-content:space-between;align-items:flex-start;gap:14px}
h2{margin:0;font-size:20px}h2 small{color:var(--mut);font-size:13px;font-weight:400}
.price{font-size:34px;font-weight:800;letter-spacing:-.5px;font-variant-numeric:tabular-nums;margin-top:2px}
.side{font-size:11px;font-weight:800;letter-spacing:.8px;padding:4px 10px;border-radius:99px;vertical-align:3px}
.side.long{background:rgba(45,212,191,.16);color:var(--teal)}
.side.short{background:rgba(251,113,133,.16);color:var(--red)}
.decision{text-align:center;border-radius:16px;padding:12px 18px;font-weight:800;font-size:17px;min-width:158px}
.decision small{display:block;font-weight:600;font-size:12px;opacity:.85;margin-top:3px}
.decision.trade{background:linear-gradient(135deg,#0f766e,#14b8a6);color:#ecfdf5;
box-shadow:0 10px 26px rgba(20,184,166,.4)}
.decision.notrade{background:#12283f;color:var(--mut)}
.order{margin:12px 0 4px;border-radius:14px;padding:11px 14px;font-weight:800;font-size:14.5px}
.order.running{background:rgba(45,212,191,.16);color:var(--teal);border:1px solid rgba(45,212,191,.55)}
.order.pending{background:rgba(227,179,65,.16);color:var(--gold);border:1px solid rgba(227,179,65,.6)}
.order.none{background:var(--card2);color:var(--mut);border:1px solid var(--line)}
.scorebar{height:8px;background:#12283f;border-radius:99px;overflow:hidden;margin:14px 0 8px}
.scorebar div{height:100%;border-radius:99px;transition:width .6s}
.scorebar .pos{background:linear-gradient(90deg,#0d9488,var(--teal))}
.scorebar .neg{background:linear-gradient(90deg,#e11d48,var(--red))}
.meta{display:flex;flex-wrap:wrap;gap:7px;margin:10px 0}
.meta span{background:var(--card2);border:1px solid var(--line);color:var(--mut);
border-radius:99px;padding:4px 11px;font-size:12.5px}
.ladder{margin:14px 0 4px;border:1px solid var(--line);border-radius:16px;overflow:hidden}
.rung{display:flex;justify-content:space-between;align-items:center;padding:11px 16px;
background:var(--card2);border-bottom:1px solid #142c4d;font-size:15px}
.rung:last-child{border-bottom:0}.rung span{color:var(--mut);font-size:13px;font-weight:600;letter-spacing:.4px}
.rung b{font-variant-numeric:tabular-nums;font-size:16px}
.rung.tp b{color:var(--teal)}.rung.sl b{color:var(--red)}
.rung.entry{background:linear-gradient(90deg,rgba(227,179,65,.18),rgba(227,179,65,.05))}
.rung.entry span,.rung.entry b{color:var(--gold)}
.rung.now{background:linear-gradient(90deg,rgba(45,212,191,.16),rgba(45,212,191,.04))}
.rung.now span,.rung.now b{color:var(--teal)}
.agents{display:grid;grid-template-columns:repeat(4,1fr);gap:8px;margin:14px 0 6px}
.agent{background:var(--card2);border:1px solid var(--line);border-radius:14px;padding:10px 6px;text-align:center}
.agent b{display:block;font-size:10.5px;letter-spacing:.6px;color:var(--mut)}
.agent span{font-size:12.5px;font-weight:700;color:var(--mut)}
.agent.yes{border-color:rgba(45,212,191,.55);background:rgba(45,212,191,.07)}
.agent.yes span{color:var(--teal)}
.agent.veto{border-color:rgba(251,113,133,.6);background:rgba(251,113,133,.08)}
.agent.veto span{color:var(--red)}
table{width:100%;border-collapse:collapse;font-size:13px}
td{padding:7px 6px;border-bottom:1px solid #142c4d;vertical-align:top}
details summary{cursor:pointer;color:var(--teal);font-weight:600;padding:8px 0}
.muted{color:var(--mut)}.good{color:var(--teal)}.bad{color:var(--red)}
.testbtn{display:block;width:100%;margin:14px 0 4px;background:linear-gradient(135deg,#e3b341,#b8860b);
color:#1d1503;border:0;border-radius:16px;padding:15px;font-size:16px;font-weight:800;cursor:pointer;
box-shadow:0 12px 28px rgba(227,179,65,.3)}
.testbtn:active{transform:scale(.985)}
.chart{width:100%;height:auto;min-height:340px;border:1px solid var(--line);border-radius:16px;margin:12px 0 4px;background:#0a1930}
.foot{text-align:center;color:var(--mut);font-size:12px;margin-top:22px}
@media(max-width:640px){.stats{grid-template-columns:repeat(2,1fr)}
.agents{grid-template-columns:repeat(2,1fr)}header{flex-direction:column}
.decision{width:100%}.price{font-size:30px}.card{padding:16px}}
'''
    html = f"""<!doctype html><html><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1">
<title>OTE Desk — Fib OTE Paper Bot</title><link rel=manifest href=manifest.json><link rel=icon href=icon.svg><meta name=theme-color content="#071426"><style>{css}</style></head><body><div class=wrap>
<div class=topbar><div class=brand><div class=logo>🎯</div>
<div><h1>OTE Desk</h1><p>Fibonacci Optimal Trade Entry · 16 agents</p></div>
<div class=live><span class=dot></span>PAPER LIVE</div></div></div>
<div class=hero><h2>Pinpoint levels. No noise.</h2>
<p>Only Grade A/A+ setups with 11/16 agents agreeing create a paper trade.
Entry at Fib 0.705 · TP1 +1.5R partial · TP2 +2R · 1% risk · Updated {desk['updated'][:16]} UTC<br><b id=kz>Killzone: …</b> · <span id=refreshIn></span></p></div>
<div class=stats>
<div class=stat><b>${desk['balance']:.2f}</b><span>Balance</span></div>
<div class=stat><b>{len(desk['open'])}</b><span>Open</span></div>
<div class=stat><b>{len(desk['pending'])}</b><span>Pending</span></div>
<div class=stat><b>{desk['closed']} · {desk['wins']}W</b><span>Closed</span></div></div>
<button class=testbtn onclick="testPop()">🔔 Test trade pop-up</button>
{sample}{cards}
<section class=card><h2>🧾 Orders — Pending / Running</h2>
{''.join(f"<div class='order running'>🟢 RUNNING — {p['name']} {p['side']} @ {p['entry']:,.2f} · SL {p['sl']:,.2f} · TP2 {p['tp2']:,.2f}{' · partial done' if p.get('partial_done') else ''}</div>" for p in desk.get('open', []))}
{''.join(f"<div class='order pending'>🟡 PENDING — {p['name']} {p['side']} limit @ {p['entry']:,.2f} · SL {p['sl']:,.2f} · TP2 {p['tp2']:,.2f} · expires {str(p.get('expires',''))[:16]} UTC</div>" for p in desk.get('pending', []))}
{'<p class=muted>No pending or running orders right now.</p>' if not desk.get('open') and not desk.get('pending') else ''}</section>
<section class=card><h2>📊 Journal Stats</h2>
<div class=stats>
<div class=stat><b>{desk['closed']}</b><span>Closed</span></div>
<div class=stat><b>{desk['wins']}</b><span>Wins</span></div>
<div class=stat><b>{(desk['wins']/desk['closed']*100 if desk['closed'] else 0):.0f}%</b><span>Win rate</span></div>
<div class=stat><b>{desk.get('total_r',0):+.2f}R</b><span>Total R</span></div></div>
<button class=testbtn onclick="exportCSV()">⬇ Export journal CSV</button></section>
<section class=card><h2>🧪 Backtest (Dukascopy CFD 1H ~3y, TP2R)</h2>
{''.join(f"<p class=muted><b>{k}</b> — {v}</p>" for k,v in desk.get('backtest',{}).items())}
<p class=muted>Mechanical approximation, not proof. Forward paper record is the judge.</p></section>
<section class=card><h2>🤖 Agent Accuracy</h2>
<p class=muted>{'Learning — accuracy appears after first closed trades (votes stored per trade).' if not desk['closed'] else 'See journal export for per-agent vote record.'}</p></section>
<section class=card><h2>⚙️ Settings</h2>
<label class=muted>Auto-refresh 60s <input type=checkbox id=setRefresh checked></label><br>
<label class=muted>Sound alerts <input type=checkbox id=setSound checked></label><br>
<label class=muted>Show sample trade <input type=checkbox id=setSample checked
 onchange="document.querySelector('.sample').style.display=this.checked?'':'none'"></label>
<p class=muted>Gate 11/16 · Grade A/A+ · Risk 1% · TP2 +2R (fixed safety rules)</p></section>
<section class=card><h2>Journal</h2>{''.join(f'<p class=muted>{esc(x)}</p>' for x in desk['log']) or '<p class=muted>No trades yet.</p>'}</section>
<p class=foot>OTE Desk · paper only · backtest is not proof — forward record is the judge</p></div></body></html>"""
    html = html.replace("</body>", "\n<script>\ndocument.querySelectorAll('canvas.chart').forEach(cv=>{\n const rows=JSON.parse(cv.dataset.candles||'[]'), st=JSON.parse(cv.dataset.setup||'null');\n if(!rows.length)return; const x=cv.getContext('2d'),W=cv.width,H=cv.height;\n let lo=Math.min(...rows.map(r=>r.l)),hi=Math.max(...rows.map(r=>r.h));\n if(st){lo=Math.min(lo,st.sl,st.tp3);hi=Math.max(hi,st.sl,st.tp3);}\n const pad=(hi-lo)*.06;lo-=pad;hi+=pad;const Y=v=>H-(v-lo)/(hi-lo)*H;\n x.fillStyle='#0a1930';x.fillRect(0,0,W,H);\n if(st){const z1=Y(st.fib['0.618']),z2=Y(st.fib['0.790']);\n  x.fillStyle='rgba(227,179,65,.16)';x.fillRect(0,Math.min(z1,z2),W,Math.abs(z2-z1));\n  x.fillStyle='#e3b341';x.font='bold 26px system-ui';x.fillText('OTE ZONE 0.618-0.790',10,Math.min(z1,z2)+16);}\n x.strokeStyle='rgba(147,169,196,.18)';x.lineWidth=1;x.fillStyle='#93a9c4';x.font='22px system-ui';\n for(let g=0;g<=4;g++){const v=lo+(hi-lo)*g/4,y=Y(v);x.beginPath();x.moveTo(0,y);x.lineTo(W,y);x.stroke();\nx.fillText(v.toLocaleString(undefined,{maximumFractionDigits:2}),12,y-8);}\nconst cw=W/rows.length;\n rows.forEach((r,i)=>{const up=r.c>=r.o;x.strokeStyle=x.fillStyle=up?'#2dd4bf':'#fb7185';\n  x.beginPath();x.moveTo(i*cw+cw/2,Y(r.h));x.lineTo(i*cw+cw/2,Y(r.l));x.stroke();\n  const y1=Y(Math.max(r.o,r.c)),y2=Y(Math.min(r.o,r.c));\n  x.fillRect(i*cw+1,y1,Math.max(2,cw-2),Math.max(2,y2-y1));});\n if(st){[['ENTRY',st.entry,'#e3b341'],['SL',st.sl,'#fb7185'],['TP1',st.tp1,'#2dd4bf'],\n  ['TP2',st.tp2,'#2dd4bf'],['TP3',st.tp3,'#2dd4bf']].forEach(([l,v,col])=>{\n  x.strokeStyle=col;x.setLineDash([12,10]);x.lineWidth=3;x.beginPath();x.moveTo(0,Y(v));x.lineTo(W,Y(v));x.stroke();\n  x.setLineDash([]);x.fillStyle=col;x.font='bold 26px system-ui';\n  x.fillText(l+' '+v.toLocaleString(undefined,{maximumFractionDigits:2}),W-300,Y(v)-10);});}\n});\nfunction kzTick(){const n=new Date(),h=n.getUTCHours()+n.getUTCMinutes()/60;\n const zones=[[7,10.5,'London killzone'],[12.5,16,'New York killzone']];\n let txt='Off-killzone';\n for(const[a,b,name]of zones){if(h>=a&&h<b)txt='🟢 '+name+' active';}\n if(txt==='Off-killzone'){const next=zones.map(z=>z[0]).find(a=>a>h);\n  txt='Next killzone '+(next?next+':00 UTC':'tomorrow 07:00 UTC');}\n const el=document.getElementById('kz');if(el)el.textContent=txt;}\nkzTick();setInterval(kzTick,30000);\nlet secs=60;setInterval(()=>{const on=document.getElementById('setRefresh');\n const el=document.getElementById('refreshIn');\n if(on&&on.checked){secs--;if(el)el.textContent='Refresh in '+secs+'s';\n  if(secs<=0)location.reload();}else if(el)el.textContent='Auto-refresh off';},1000);\nfunction exportCSV(){const rows=[['market','pnl','r']];\n __CLOSED__.forEach(c=>rows.push([c.name,c.pnl,c.r]));\n const a=document.createElement('a');\n a.href=URL.createObjectURL(new Blob([rows.map(r=>r.join(',')).join('\\n')],{type:'text/csv'}));\n a.download='ote-journal.csv';a.click();}\n</script>\n".replace("__CLOSED__", json.dumps(desk.get("closed_pnl", []))) + POPUP.replace("__ALERTS__", json.dumps(desk.get("alerts", []))) + "</body>")
    open(DASH, "w").write(html)

if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "scan"
    if cmd == "scan": scan()
    elif cmd == "status":
        s = load_state(); print(json.dumps(s, indent=2))
