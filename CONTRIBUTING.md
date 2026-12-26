# Contributing

Bug reports, ideas and pull requests are welcome. For a larger change, please open an issue first,
so that we agree on it before you spend time on it.

## Set up

You need Python 3.12 or newer. You only need Node.js to change the styling.

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/python run_both.py --reload
```

The app is then on `http://localhost:8008` and `http://localhost:8009`.

## Before you open a pull request

```bash
.venv/bin/ruff check app/ tests/ e2e/
.venv/bin/pytest -q
```

- Add a test for what you fix or add. The tests use simulated devices, so you need no hardware.
- If you change CSS classes in `app/frontend/`, run `npm ci && npm run build:css` and commit `app/frontend/app.css`.
- A new text on the page needs a line in `app/frontend/swedish.js`.
- Say in the pull request if you tried it with a real device, and which model.

### End-to-end tests

The tests in `e2e/` start the whole app and use it in a browser, with simulated decks, Web Presenters
and a Nextcloud server. They cover what must always work: logging in, recording and copying, the
schedule, playback and streaming. GitHub runs them on every pull request. To run them yourself, on
Linux or WSL:

```bash
.venv/bin/pip install -r requirements-e2e.txt
.venv/bin/playwright install chromium
.venv/bin/pytest e2e -n auto
```

Add `--headed` to watch the browser. With `--screenshot only-on-failure`, a picture of the page is saved
in `test-results/` when a test fails.

## Pull requests

- Make a branch and open the pull request against `main`. Keep it to one change.
- Write the title as a [Conventional Commit](https://www.conventionalcommits.org/), such as
  `fix(hyperdeck): copy clips from slot 2`. It becomes a line in the release notes.

[AGENTS.md](AGENTS.md) has the full conventions. To add support for a storage or a schedule, see
[docs/creating-storage-plugins.md](docs/creating-storage-plugins.md) and
[docs/creating-plugins.md](docs/creating-plugins.md).
