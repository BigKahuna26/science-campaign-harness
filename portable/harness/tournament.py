"""Pairwise report tournament (Yoon et al. Methods): every ordered pair of filed reports is
judged once (both directions cancel position bias); each report scored 1-5 on impact,
novelty, soundness, actionability (weights .35/.30/.25/.10); soundness <= 2 loses
automatically; strengths fitted with Bradley-Terry. Pure functions ported verbatim from
science_tournament.py; the judge is now an agent claiming `judge` games through the CLI."""
from .schemas import AXES

WEIGHTS = {"impact": 0.35, "novelty": 0.30, "soundness": 0.25, "actionability": 0.10}
SOUNDNESS_FLOOR = 2
RUBRIC = (
    "Score each report from 1 (poor) to 5 (excellent) on four axes:\n"
    "- impact: how much the finding would matter if correct.\n"
    "- novelty: how new it is against what is already known (use the novelty checker's record).\n"
    "- soundness: how well the evidence actually supports the claims -- the load-bearing axis.\n"
    "- actionability: how clearly it points to a concrete next step (e.g. an experiment).\n"
    "Judge the two reports against each other on the same scale. Use the full range; do not "
    "cluster at 3-4. Soundness is about whether the report's own evidence supports its own "
    "claims, independent of how exciting the claim is.")


def weighted_score(scores):
    return sum(WEIGHTS[a] * float(scores[a]) for a in AXES)


def game_winner(scores_a, scores_b):
    a_dq = scores_a["soundness"] <= SOUNDNESS_FLOOR
    b_dq = scores_b["soundness"] <= SOUNDNESS_FLOOR
    if a_dq and not b_dq:
        return "B"
    if b_dq and not a_dq:
        return "A"
    wa, wb = weighted_score(scores_a), weighted_score(scores_b)
    return "A" if wa > wb else "B" if wb > wa else "tie"


def bradley_terry(players, wins, iters=200, tol=1e-9):
    p = {x: 1.0 for x in players}
    pair_games, win_credit = {}, {x: 0.0 for x in players}
    for (i, j), c in wins.items():
        win_credit[i] += c
        key = frozenset((i, j))
        pair_games[key] = pair_games.get(key, 0.0) + c
    for _ in range(iters):
        newp = {}
        for i in players:
            denom = 0.0
            for j in players:
                if j != i:
                    nij = pair_games.get(frozenset((i, j)), 0.0)
                    if nij:
                        denom += nij / (p[i] + p[j])
            newp[i] = (win_credit[i] / denom) if denom > 0 else p[i]
        s = sum(newp.values()) or 1.0
        newp = {k: v * len(players) / s for k, v in newp.items()}
        done = max(abs(newp[k] - p[k]) for k in players) < tol
        p = newp
        if done:
            break
    return p


def rank_from_games(players, games):
    wins, wl = {}, {x: {"wins": 0.0, "games": 0} for x in players}
    for g in games:
        a, b, w = g["A"], g["B"], g["winner"]
        wl[a]["games"] += 1
        wl[b]["games"] += 1
        if w == "A":
            wins[(a, b)] = wins.get((a, b), 0.0) + 1.0
            wl[a]["wins"] += 1.0
        elif w == "B":
            wins[(b, a)] = wins.get((b, a), 0.0) + 1.0
            wl[b]["wins"] += 1.0
        else:
            for x, y in ((a, b), (b, a)):
                wins[(x, y)] = wins.get((x, y), 0.0) + 0.5
            wl[a]["wins"] += 0.5
            wl[b]["wins"] += 0.5
    s = bradley_terry(players, wins)
    return [{"id": x, "bt_strength": round(s[x], 4), "wins": wl[x]["wins"], "games": wl[x]["games"]}
            for x in sorted(players, key=lambda x: s[x], reverse=True)]
