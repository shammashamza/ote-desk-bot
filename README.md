# OTE Desk — Fibonacci OTE Paper Bot

Separate PAPER-only bot. No broker, no real orders. $100 paper, 1% risk.

- Markets: Gold, US100 (NASDAQ), S&P 500 — Deriv feed with fallbacks
- Entry: BOS impulse leg → Fib OTE 0.705 limit, SL beyond leg origin,
  TP1 +1.5R (50% partial, SL to entry), TP2 +2R, TP3 +3R shown, 24h expiry
- Agents: 13 Routine Desk agents + FIB, CONFLUENCE, PRECISION = 16
- Gate: Grade A/A+ only, >=11/16 agree, no veto, max 2 open/pending, max 2/day
- Guards: USD news blackout (-30m/+15m), correlation vs Routine Desk
- Hosted page scans every 15 min via GitHub Actions (`ote.py scan`)
- Backtest basis: Dukascopy CFD 1H ~3y TP2R Gold +176.7R / US100 +160.6R /
  SPX +216.7R — mechanical approximation, not proof. Forward paper is judge.
- TradingView indicator: `SMS_OTE_Indicator_v6.pine`
