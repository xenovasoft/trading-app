/**
 * The league: every lab strategy that is trading live with pretend dollars.
 *
 * livestrats.py keeps one row per strategy in paper_state (ids 101-199),
 * written by the engine on every cycle. This returns them as a list of
 * cards: the strategy, its backtest evidence, and the live account's
 * headline numbers and open order. The full order history of one account
 * comes from /api/paper?id=<row>.
 *
 * Same-origin for the same reason as /api/signals: cross-origin fetches to
 * supabase.co fail inside the iOS app's webview.
 */

const SUPABASE_URL =
  process.env.SUPABASE_URL || "https://vjjnowmsvngijxvkvqhx.supabase.co";
const SUPABASE_KEY =
  process.env.SUPABASE_PUBLISHABLE_KEY ||
  "sb_publishable_FE879GUYSj-Pw1gp1-kZ2g_h9qbtHmP";

export default async function handler(req, res) {
  res.setHeader("Cache-Control", "no-store");
  try {
    const r = await fetch(
      `${SUPABASE_URL}/rest/v1/paper_state?id=gte.101&id=lte.199&select=id,payload,updated_at&order=id.asc`,
      { headers: { apikey: SUPABASE_KEY, Authorization: `Bearer ${SUPABASE_KEY}` } }
    );
    if (!r.ok) {
      const detail = await r.text();
      return res
        .status(r.status)
        .json({ error: `supabase ${r.status}`, detail: detail.slice(0, 300) });
    }
    const rows = await r.json();
    const out = rows
      .filter((row) => row.payload && row.payload.league && row.payload.account)
      .map((row) => {
        const p = row.payload;
        const a = p.account;
        return {
          row: row.id,
          status: p.status,
          started_at: p.started_at,
          last_step: p.last_step,
          league: p.league,
          account: {
            starting_balance: a.starting_balance,
            balance: a.balance,
            pnl_usd: a.pnl_usd,
            return_pct: a.return_pct,
            orders_closed: a.orders_closed,
            wins: a.wins,
            fee_rate: a.fee_rate,
            max_drawdown_pct: a.max_drawdown_pct,
            open_orders: a.open_orders,
          },
        };
      });
    return res.status(200).json(out);
  } catch (e) {
    return res.status(502).json({ error: "fetch failed", detail: String(e) });
  }
}
