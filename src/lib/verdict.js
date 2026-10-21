/**
 * EV-based verdict engine.
 *
 * Tiers:
 *   GREEN  "BET IT OVER/UNDER" — model beats market by ≥ 8pp
 *   YELLOW "LEAN OVER/UNDER"   — model beats market by 3–8pp
 *   RED    "SKIP"              — edge < 3pp, no clear value
 *   TRAP   "TRAP"              — line is artificially juiced (overround > 10%)
 *                                or grading says UNSAFE — avoid both sides
 */

function impliedProb(odds) {
  if (odds == null) return 0.5;
  return odds < 0
    ? Math.abs(odds) / (Math.abs(odds) + 100)
    : 100 / (odds + 100);
}

// Weight of the Poisson estimate, in games, when blended with the actual hit record
const POISSON_PRIOR_GAMES = 5;
// Fewest games of real data before the model may call a bet
const MIN_SAMPLE_GAMES = 5;
// Share of the final probability taken from the de-vigged market price
const MARKET_SHRINK = 0.5;
// Raw model-vs-market gap (percentage points) treated as missing information
const MARKET_KNOWS_GAP_PP = 30;

function hasRealMarket(overOdds, underOdds) {
  return overOdds !== -110 || underOdds !== -110;
}

/**
 * P(X > line) for a Poisson count with mean = the player's projection, measured
 * against THIS prop's line. The backend's poisson_hit_prob is computed against its
 * own rounded-average line, so it can't be reused for a sportsbook line.
 */
export function poissonOverProb(prop) {
  const lambda = prop.projection ?? prop.avg_last_10;
  if (lambda == null || lambda <= 0 || prop.line == null) return null;
  const k = Math.floor(prop.line);
  let term = Math.exp(-lambda), cdf = term;
  for (let i = 1; i <= k; i++) { term *= lambda / i; cdf += term; }
  return Math.max(0, Math.min(1, 1 - cdf));
}

/** De-vig: remove the book's margin to get true market probability of OVER. */
function devig(overOdds, underOdds) {
  const rawOver  = impliedProb(overOdds ?? -110);
  const rawUnder = impliedProb(underOdds ?? -110);
  const total    = rawOver + rawUnder;
  return total > 0 ? rawOver / total : 0.5;
}

/**
 * @param {object} prop   — prop object with over_odds, under_odds, projection, last_10_games, etc.
 * @param {object} grade  — result of gradeProp(prop): { verdict, confidence, lean, dataQuality }
 * @returns {{ tier, label, direction, edgePP, modelProb, marketProb, hasRealOdds }}
 */
export function calcEVVerdict(prop, grade) {
  const overOdds  = prop.over_odds  ?? -110;
  const underOdds = prop.under_odds ?? -110;

  // Detect artificially juiced lines: standard vig is ~4-5%, >10% means books are
  // extracting extra margin — the line looks appealing but value is squeezed out both ways
  const rawOver    = impliedProb(overOdds);
  const rawUnder   = impliedProb(underOdds);
  const overround  = rawOver + rawUnder;
  const isJuiced   = overround > 1.10;

  // How often the player actually cleared this exact line recently (needs 5+ games)
  const recent = prop.last_20_games?.length ? prop.last_20_games : (prop.last_10_games || []);
  const recentHits = recent.filter(v => v > prop.line).length;

  let modelOverProb;
  const poisson = poissonOverProb(prop);
  if (poisson != null) {
    // Poisson alone is overconfident on lumpy stats (steals, blocks, 3PM) — a 2.2
    // steal average reads as 89% to clear 0.5 even when the player was 0-fer in
    // half his games. Treat Poisson as a prior worth POISSON_PRIOR_GAMES games
    // and let the player's actual results against this line outweigh it.
    modelOverProb = (recentHits + POISSON_PRIOR_GAMES * poisson) / (recent.length + POISSON_PRIOR_GAMES);
  } else if (grade.dataQuality === 'full') {
    modelOverProb = grade.lean === 'OVER'
      ? grade.confidence / 100
      : 1 - grade.confidence / 100;
  } else {
    modelOverProb = devig(overOdds, underOdds);
  }

  const marketOverProb = devig(overOdds, underOdds);
  // Box-score models don't see injuries, minutes limits or role changes; the
  // market does. A huge raw disagreement is usually that missing information,
  // not value — and every estimate gets shrunk halfway toward the market.
  const rawGapPP = Math.abs(modelOverProb - marketOverProb) * 100;
  if (hasRealMarket(overOdds, underOdds)) {
    modelOverProb = MARKET_SHRINK * marketOverProb + (1 - MARKET_SHRINK) * modelOverProb;
  }
  const direction  = modelOverProb >= 0.5 ? 'OVER' : 'UNDER';
  const modelProb  = direction === 'OVER' ? modelOverProb  : 1 - modelOverProb;
  const marketProb = direction === 'OVER' ? marketOverProb : 1 - marketOverProb;
  const edgePP     = Math.round((modelProb - marketProb) * 1000) / 10;
  const hasRealOdds = hasRealMarket(overOdds, underOdds);

  // TRAP: grading says UNSAFE with full data, the book has inflated the vig, or
  // the market disagrees with recent form so hard that it must know something
  const marketKnows = hasRealOdds && rawGapPP >= MARKET_KNOWS_GAP_PP;
  if ((grade.verdict === 'UNSAFE' && grade.dataQuality === 'full') || isJuiced || marketKnows) {
    return { tier: 'TRAP', label: 'TRAP', direction, edgePP, modelProb, marketProb, hasRealOdds, marketKnows };
  }

  // Too few real games (rookies, early season, one preseason box score) — any
  // "edge" is noise, so never call it a bet.
  const sampleSize = Math.max(recent.length, prop.season_games ?? 0);
  if (sampleSize < MIN_SAMPLE_GAMES) {
    return { tier: 'RED', label: 'SKIP', direction, edgePP, modelProb, marketProb, hasRealOdds, lowSample: true };
  }

  let tier, label;
  if (edgePP >= 8) {
    tier  = 'GREEN';
    label = `BET IT ${direction}`;
  } else if (edgePP >= 3) {
    tier  = 'YELLOW';
    label = `LEAN ${direction}`;
  } else {
    tier  = 'RED';
    label = 'SKIP';
  }

  return { tier, label, direction, edgePP, modelProb, marketProb, hasRealOdds };
}

export const TIER_CONFIG = {
  GREEN: {
    dot:   'bg-emerald-400',
    badge: 'bg-emerald-500/15 border-emerald-500/35 text-emerald-400',
    label: 'BET IT',
  },
  YELLOW: {
    dot:   'bg-amber-400',
    badge: 'bg-amber-500/15 border-amber-500/35 text-amber-400',
    label: 'LEAN',
  },
  RED: {
    dot:   'bg-rose-500',
    badge: 'bg-rose-500/12 border-rose-500/30 text-rose-400',
    label: 'SKIP',
  },
  TRAP: {
    dot:   'bg-orange-500',
    badge: 'bg-orange-500/15 border-orange-500/40 text-orange-400',
    label: 'TRAP',
  },
};
