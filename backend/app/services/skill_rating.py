"""
Plackett-Luce logit-skill ratings - EXPERIMENTAL and display-only (see app.services.simulation,
the only caller). Never touches standings/advancement/tie-breaking/seeding - purely an extra
number computed fresh every render from whatever match history is available at that point, the
same "no cached derived state" principle every other engine module here already follows (see
stage_progression.compute_stage_progress's own docstring).

Model: each entrant i has a latent skill theta_i - their "logit skill", a log-strength on the same
scale ordinary logistic-regression coefficients live on. For a 2-way match,
P(i beats j) = exp(theta_i) / (exp(theta_i) + exp(theta_j)) - the Bradley-Terry model, the k=2
case of Plackett-Luce. A k-way match where only the WINNER is known, not the full finishing order
(group_playoff's 3-way ties - see MatchResult's own docstring on why there's no meaningful order
among the other k-1), still has a well-defined Plackett-Luce likelihood for just that top-1
outcome, no full ranking required: P(i wins) = exp(theta_i) / sum(exp(theta_j) for j in the k
participants).

Fit by maximizing a RIDGE-PENALIZED log-likelihood (an independent N(0, PRIOR_SD^2) prior on every
theta_i) via Newton-Raphson, not a bare MLE - an unpenalized fit is undefined whenever an entrant
has a perfect (or winless) record, or the match graph splits into components that never played
each other (a real possibility here - grouped_round_robin's own groups, for instance, before any
cross-group stage connects them): those entrants' bare MLE diverges to +-infinity instead of
converging. The ridge penalty caps every estimate at a finite value (a wide CI, not a crash or
NaN) instead - standard practice for Bradley-Terry-family models, the same idea as ridge-penalized
logistic regression.

Uncertainty is a SANDWICH (Huber/White) covariance, not bootstrap - exact and cheap from the fit's
own Hessian and per-match score contributions, no resampling loop needed, and - unlike the naive
inverse-Hessian/Fisher-information CI a plain MLE would lean on - robust to the Bradley-Terry
model itself being misspecified (a robot's true win probability isn't necessarily one fixed
constant for the whole event - it can take damage and get worse as the day goes on), which matters
more for a number whose entire purpose is being shown to a human than it would for something only
ever consumed internally. One honest limitation worth knowing rather than mistaking for a bug: the
sandwich formula measures uncertainty due to DATA, so with zero matches recorded for an entrant it
reports se=0 (the estimate is then just the fixed prior mean, not actually random) - a Bayesian
posterior SD would instead show ~PRIOR_SD there; this module deliberately answers the sandwich
question that was actually asked, not that one.
"""
from dataclasses import dataclass

import numpy as np

from app.services.standings import MatchResult

PRIOR_SD = 5.0  # Gaussian prior SD on each theta_i, log-strength units - wide enough not to
# meaningfully distort a well-supported estimate (real win-probability differences of interest
# rarely exceed a handful of logits), tight enough to keep an unbeaten/winless/disconnected
# entrant's estimate and CI finite instead of diverging.
CI_Z = 1.96  # 95% CI multiplier
_MAX_NEWTON_STEPS = 50  # the penalized log-likelihood is strictly concave - every case actually
# exercised here (<=20 entrants, at most a few dozen matches) converges in single digits of
# iterations; this cap is purely a safety net against a future pathological input, not a budget
# this module expects to ever really spend.


@dataclass
class SkillRating:
    skill: float  # theta_i - the fitted logit-skill point estimate
    se: float  # sandwich standard error
    ci_low: float
    ci_high: float


def compute_plackett_luce_ratings(entrant_ids: list[str], results: list[MatchResult]) -> dict[str, SkillRating]:
    """Fits one logit-skill value per entrant from `results` (every decided match to consider -
    see module docstring for the model and why it's ridge-penalized, not a bare MLE). Handles an
    empty `results` list gracefully (falls straight back to the prior: skill=0, se=0 for everyone
    - there's no match evidence yet to update it with, and no data means no data-driven
    uncertainty either - see the module docstring's note on what a sandwich SE actually measures)."""
    n = len(entrant_ids)
    if n == 0:
        return {}
    index = {entrant_id: i for i, entrant_id in enumerate(entrant_ids)}
    # Each match as (participant indices, winner index) - silently drops anyone not in
    # entrant_ids and any match left with under 2 recognized participants (nothing to compare),
    # rather than raising: every caller sources both from the same roster today, but a rating a
    # human only ever glances at is exactly the wrong place to turn a data-quality wrinkle into a
    # hard failure of the page around it.
    matches: list[tuple[list[int], int]] = []
    for result in results:
        idxs = [index[p] for p in result.participants if p in index]
        if len(idxs) < 2 or result.winner not in index:
            continue
        matches.append((idxs, index[result.winner]))

    theta = np.zeros(n)
    for _ in range(_MAX_NEWTON_STEPS):
        grad, hess = _score_and_hessian(theta, matches, n)
        step = np.linalg.solve(hess, grad)  # hess is negative definite - see module docstring
        theta = theta - step
        if np.max(np.abs(step)) < 1e-10:
            break
    grad, hess = _score_and_hessian(theta, matches, n)  # at the converged theta - both the
    # "bread" below and the per-match scores that make up the "meat" need to be evaluated exactly
    # at the fitted point, not the second-to-last Newton iterate the loop above left them at.

    # Sandwich covariance: bread from the full PENALIZED Hessian, meat from the per-match
    # LIKELIHOOD-only score (the prior isn't itself a noisy observation, so it contributes no
    # "meat" - only bread, same as ridge-penalized sandwich SEs elsewhere).
    bread = np.linalg.inv(-hess)
    meat = np.zeros((n, n))
    for idxs, winner in matches:
        s = _match_score(theta, idxs, winner, n)
        meat += np.outer(s, s)
    sandwich = bread @ meat @ bread
    se = np.sqrt(np.clip(np.diag(sandwich), 0, None))  # clip guards only against a stray
    # negative from floating-point roundoff on an exact (or near-exact) zero - sandwich is
    # positive semi-definite by construction, so a genuinely negative diagonal never happens

    return {
        entrant_id: SkillRating(
            skill=float(theta[i]), se=float(se[i]),
            ci_low=float(theta[i] - CI_Z * se[i]), ci_high=float(theta[i] + CI_Z * se[i]),
        )
        for entrant_id, i in index.items()
    }


def _softmax(x: np.ndarray) -> np.ndarray:
    shifted = x - np.max(x)  # subtracting the max before exponentiating never changes the
    # softmax result but keeps exp() from overflowing on a large theta
    exp = np.exp(shifted)
    return exp / exp.sum()


def _match_score(theta: np.ndarray, idxs: list[int], winner: int, n: int) -> np.ndarray:
    """One match's contribution to the log-likelihood GRADIENT, as a full length-n vector (zero
    outside `idxs`) - Plackett-Luce's top-1 softmax gives p_j = exp(theta_j) / sum(exp(theta_k))
    over the participants, and d(log p_winner)/d(theta_j) = [j==winner] - p_j for j in idxs (0
    for every other entrant, who this match says nothing about)."""
    idx_arr = np.array(idxs)
    p = _softmax(theta[idx_arr])
    y = (idx_arr == winner).astype(float)
    s = np.zeros(n)
    s[idx_arr] = y - p
    return s


def _match_hessian(theta: np.ndarray, idxs: list[int], n: int) -> np.ndarray:
    """One match's contribution to the log-likelihood HESSIAN, as a full n x n matrix (zero
    outside the `idxs` x `idxs` block) - the standard softmax Jacobian, -(diag(p) - p p^T),
    restricted to this match's participants."""
    idx_arr = np.array(idxs)
    p = _softmax(theta[idx_arr])
    block = -(np.diag(p) - np.outer(p, p))
    hess = np.zeros((n, n))
    hess[np.ix_(idx_arr, idx_arr)] = block
    return hess


def _score_and_hessian(theta: np.ndarray, matches: list[tuple[list[int], int]], n: int) -> tuple[np.ndarray, np.ndarray]:
    """Gradient and Hessian of the ridge-penalized log-likelihood at `theta`: every match's own
    contribution (see _match_score/_match_hessian), plus the Gaussian prior's own (a diagonal
    -I/PRIOR_SD^2, since the prior terms don't interact across entrants)."""
    grad = -theta / PRIOR_SD**2
    hess = -np.eye(n) / PRIOR_SD**2
    for idxs, winner in matches:
        grad = grad + _match_score(theta, idxs, winner, n)
        hess = hess + _match_hessian(theta, idxs, n)
    return grad, hess
