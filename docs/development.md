# Development

```bash
./setup.sh
.venv/bin/python -m pytest tests -q
```

Tests use disposable workspaces and mock providers. Native integration tests are opt-in through `RSTATION_TEST_CODEX_BIN`, `RSTATION_TEST_CLAUDE_BIN` and the relevant Gemini test binary setting documented in each test. They require installed CLIs; ordinary unit tests do not need API credentials.

Optional validation against private historical releases reads `.internal/partc-revisions.json`. The manifest maps the fixture roles `gemini_legacy`, `gemini_current`, `claude_legacy` and `gemini_alternate` to objects containing a local fixture `directory` and its expected 16-digit hexadecimal `revision`. Keep the manifest and fixture sources in ignored local storage. The synthetic current-release tests need no private fixtures.

The launcher communicates with rStation over HTTP and does not import its server application. `vendor/station/` contains the bundled CLI lifecycle and GPU coordination code; [its provenance](../vendor/README.md) remains with the source. Credentials, native CLI homes, generated research and logs stay out of Git.
