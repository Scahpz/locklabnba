// Grades tracked props / parlay legs against final box scores from the backend's
// game-log endpoint (ESPN data). Each pick: { player_name, prop_type, line,
// direction: 'over'|'under', scheduled_at?, game_date? }.
import { NBA_API } from './config';

// Pick's game day as YYYY-MM-DD in the viewer's timezone
function pickDate(pick) {
  if (pick.scheduled_at) {
    const d = new Date(pick.scheduled_at);
    if (!isNaN(d)) return d.toLocaleDateString('en-CA');
  }
  return pick.game_date || null;
}

function addDays(ymd, n) {
  const d = new Date(`${ymd}T12:00:00`);
  d.setDate(d.getDate() + n);
  return d.toLocaleDateString('en-CA');
}

async function fetchLogs(playerName) {
  try {
    const res = await fetch(`${NBA_API}/api/player-gamelogs`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ playerName }),
    });
    if (!res.ok) return null;
    return (await res.json()).analytics || null;
  } catch {
    return null;
  }
}

/** Returns one status per pick: 'correct' | 'wrong' | 'push' | 'pending'. */
export async function gradePicks(picks) {
  const names = [...new Set(picks.map(p => p.player_name))];
  const logsByName = Object.fromEntries(
    await Promise.all(names.map(async n => [n, await fetchLogs(n)])),
  );

  return picks.map(pick => {
    const date = pickDate(pick);
    const logs = logsByName[pick.player_name]?.[pick.prop_type]?.game_logs_last_20;
    if (!date || !logs?.length) return 'pending';
    // Box-score dates are US-local; allow the next day for late tip-offs
    const game = logs.find(g => g.date === date) || logs.find(g => g.date === addDays(date, 1));
    if (!game || game.value == null) return 'pending';
    if (game.value === pick.line) return 'push';
    const wentOver = game.value > pick.line;
    const pickedOver = String(pick.direction).toLowerCase() === 'over';
    return wentOver === pickedOver ? 'correct' : 'wrong';
  });
}
