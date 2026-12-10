# Genesis World

Genesis is an experimental persistent simulation of creatures and their environment. This is a source-only public snapshot. Production databases, backups, monitor histories, local operational notes and unpublished scientific evidence are excluded.

## Components

- `genesis/`: original ecology engine, persistence and HTTP services.
- `living_world/`: separate persistent world engine with local observation, finite resources, cultivation, shelters, save/restore, replay and a Singapore-aligned real-time clock.
- `tests/`: selected portable engineering regressions.

## Status

Living World is an engineering/research track, not a claim of ecological sustainability or learned adaptation. Experimental decision controllers are proposed via pull requests and remain opt-in. The original production worlds are not deployed from this repository.

## Run selected tests

```bash
mkdir -p data/living_world-dev
python3 -m unittest discover -s tests -p 'test_genesis.py' -q
python3 -m unittest discover -s tests -p 'test_living_world.py' -q
```

No runtime data or credentials are included. See `LICENSE` for terms.
