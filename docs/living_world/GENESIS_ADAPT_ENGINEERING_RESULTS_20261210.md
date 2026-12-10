# GENESIS-ADAPT initial engineering result — 10 Dec 2026

Contract: `GENESIS_ADAPT_CONTRACT_20261210.md`, committed before implementation
and outcomes. Controller is opt-in and authored. No production world, archived
history or previously unused science seed was used.

## Verification

- Focused controller tests: 5/5 pass. They cover need reversals, intended
  action families, hidden-map exclusion, finite contention with separate
  positive/negative feedback, save/restore and deterministic replay.
- Existing Living World regressions: 69/69 pass. The first invocation had 10
  worktree setup errors (missing ignored disposable data directory and a
  lifecycle script's absolute source-root assumption). After creating the
  disposable directory and making the script root relative to itself, all 69
  passed. This was a portability fix, not a controller physics change.
- One bounded used-seed run: seed 9184, 10 actors, 800 half-second research
  ticks, four chunks, default-rate hunger/finite resource mechanics with
  declared accelerated crop/shelter durations. Serial run; pressure checked
  every 50 ticks. Source hashes and readings are in the JSON artifact.

## Retained failed attempt and retry

The first engineering run reached its checkpoint replay and **FAILED**:
`AssertionError('checkpoint replay diverged')`. Its failure artifact is
`GENESIS_ADAPT_ENGINEERING_RUN_20261210.json` (SHA-256
`113c5b0aa8b4cb0d5fc0a656f1890b6bf218a6dbb61f70be1697e8ec14d8b5c2`).
The harness held `World.snapshot()`'s shallow references at tick 400; later
primary ticks mutated the supposed checkpoint. The correction deep-copied
the checkpoint. It did not change engine/controller behavior or the fixed
seed, horizon, population, parameters or acceptance checks.

The single corrected retry passed checkpoint-to-800 replay with the exact
final state digest. Artifact: `GENESIS_ADAPT_ENGINEERING_RUN_20261210_RETRY1.json`
(SHA-256 `a7b9cc620584933ffed9cd36b90eb39eb71c673852d43387488855ea4cd13ec8`).

## Observed outcome and limits

- 10/10 actors alive at 800 ticks (400 fictional seconds); no deaths.
- Completed: 3,785 moves, 37 food collections, 30 eats, 19 wood collections,
  9 seed collections, 4 plantings, 3 harvests, 6 builds and 8 repairs.
- Blocked: 45 food collections, 1 wood collection, 4 plantings and 2
  harvests. Blocked actions remain recorded and feed individual feedback.
- Each actor added 763–898 remembered tiles. One crop was growing; one
  shelter existed but was broken at the endpoint; **zero functional shelter
  uptime at endpoint**. Food and wood conservation residuals were zero.
- Primary CPU 40.819s, wall 41.024s, peak RSS 40.305 MiB; exact replay passed.
  The dominant movement count suggests an efficiency/goal-persistence risk,
  not a proven mechanism. No further synthetic tuning is implied by this
  engineering gate alone.

The initial engineering gate is met, but this is **not** evidence of
sustainable cultivation, durable shelter, long-horizon survival, learned
benefit, inherited adaptation or evolutionary selection. Next executable
Living World milestone is a frozen, bounded integrated survival/food and
shelter-maintenance comparison under unchanged resource budgets, including
functional shelter uptime and action efficiency. New scientific claims need
unused matched seeds and non-learning controls. The observer 20-seed
experiment remains blocked by its separate source/contract prerequisites.
