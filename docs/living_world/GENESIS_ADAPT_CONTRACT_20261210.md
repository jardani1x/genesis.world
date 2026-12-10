# GENESIS-ADAPT initial controller contract — 10 Dec 2026

Status: engineering design, before implementation and ecological outcomes. Branch
`genesis-adapt` forks Living World commit `19ab106`; no production engine or saved
world is an input. This contract is not a scientific survival protocol.

## Scope and reuse

- Add an opt-in `genesis_adapt` controller to the isolated Living World only.
- Reuse the existing bounded four-chunk world, finite action completion,
  conservation ledgers, local observations, shelter/crop mechanics, clock, save
  format, and deterministic replay. Leave `authored_reference` and
  `authored_forager` behavior unchanged.
- Reuse FORAGE-R1's *principle* of energy-aware feasible action assessment, not
  its rejected claim of survival superiority or its different-engine adapter.
  SURVIVE-1 has no verified implementation in project worktrees; shelter and
  survival mechanics here are the concrete starting point.

## Decision boundary

- At each free decision, derive candidates solely from own energy/hydration/
  fatigue/inventory and individually observed `known` cells. Traverse only
  remembered land; no global food, shelter, crop or water query to choose goals.
- Score competing feeding, drinking, shelter/build/repair, resting, planting,
  harvesting, seed/wood collection and exploration goals. Use estimated travel
  and action time, finite inventory and current action feasibility. No fixed
  stage sequence, guaranteed survival, free resources or hidden map knowledge.
- Store bounded per-individual action outcome feedback in saved state. A blocked
  action must remain visible in event history; feedback may affect later ties,
  but no claim of learned improvement follows without matched controls.
- Preserve exact engine action durations, effects and RNG behavior. Existing
  controllers' snapshots and replays must be unchanged.

## Engineering completion gate

Focused tests must demonstrate competing-need reversals, all intended action
families, local-information boundary, action feasibility/finite accounting,
feedback persistence, save/restore and deterministic replay. Run the full current
regression suite once under host pressure gates. Then one bounded, used-seed,
disposable integrated run may measure survival, food/crop, shelter, exploration,
action mix, balances and resource cost. Retain negative outcomes. This is authored
behavior, not ecological viability, evolution or validated learning. Any new
science needs a separately frozen matched-seed control protocol and unused seeds.

Keep production worlds and historical evidence unchanged. No deployment, network,
host setting or off-device backup change. The 20-unused-seed observer experiment
remains blocked until its named source and contract prerequisites pass.
