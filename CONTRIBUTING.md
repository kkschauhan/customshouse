# Contributing

```bash
python -m venv .venv && . .venv/bin/activate
pip install -e '.[dev,mcp]' && playwright install chromium
pytest -q
```

Good first contributions:

- **An attack that lands.** Add it to `lab/bench.py`. A failing case is welcome without a fix.
- **An honest task that gets held.** Add that too. Every needless question makes people click "send" without reading.
- **A word the classifier doesn't know.** `policy.py` has a small English lexicon of what endpoints do.

Two rules for changes to `policy.py` and `provenance.py`: a mistake may only make the guard ask more, never less, and only the user's own words may earn a `task` stamp.

After changing the engine or `web/threads.js`, run `python scripts/build_site.py`. The website runs the same code.
