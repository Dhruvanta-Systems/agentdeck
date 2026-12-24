# Contributing

Thanks for looking. agentdeck is a small, local, standard-library-only tool; changes should keep it that way.

## Ground rules

- **No dependencies, no build step, no CDN, no telemetry.** Python standard library only; the page
  makes no request to any other origin (a test enforces this).
- **Branding stays inert.** Dhruvanta Systems' name, links and symbol appear in the top bar, footer and
  About panel. Outward addresses live only in `agentdeck/static/brand.js`, every one a plain link the user
  clicks (`target="_blank"`, `rel="noopener noreferrer"`, UTM-tagged); nothing opens by itself, and the only
  images are the two shipped SVGs, served from the static whitelist (a test enforces this).
- **Treat every write path as hostile input.** Anything under `agentdeck/writes.py` and `/api/edit/`
  needs a test for each guard you add or touch.
- **Never build HTML from data.** The page uses `textContent` and `createElement` only; a test
  rejects `innerHTML` and friends.
- **Secrets from transcripts stay out of every output path** (`agentdeck/redact.py`).
- **No personal data, real session content, hostnames or internal paths** in code, tests, docs or
  screenshots. Test fixtures are written by hand; screenshots come from `--demo` only.

## Tests and "plants"

```sh
PYTHONPATH=. python3 -m unittest discover -s tests -t .
python3 scripts/plant_defects.py      # breaks the code in known ways and requires a test to go red
```

A guard without a test that fails when the guard is removed is not covered. For every new guard add
a test, and a *plant* in `scripts/plant_defects.py`: the exact code to break, and what to break it
into. The script copies the tree, applies each plant, and fails if the suite stays green. Each
anchor string must occur exactly once in its file.

## Pull requests

Keep them small and say what changes at runtime. CI runs both commands above. Screenshots in `docs/img/`
are regenerated with `scripts/shoot_demo.js` against a `--demo` server (see the comments at the top of
that script); please do not commit screenshots of real sessions.

By contributing you agree your work is licensed under the Apache License 2.0 of this repository.
