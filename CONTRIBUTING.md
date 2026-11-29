# Contributing to this public repository

Keep internal information out of tracked source, documentation, test names, patches, screenshots, and other assets. This includes real host aliases, accounts, machine paths, ports, invitation codes, credentials, fingerprints, inventory counts, and per-host releases. Use reserved domains such as `provider.example`, fictional accounts, temporary directories, and disposable ports in fixtures.

Keep deployment settings and artifacts under an ignored local directory such as `.internal/`. Keep provider credentials in the ignored `.env` file or the existing credential mechanism for your installation. [Deployment configuration](docs/deployment.md)

Review every staged path and run the publication check before committing. The optional local denylist contains one literal per line in `.internal/public-denylist.txt`. Store it privately and include deployment identifiers relevant to your installation. Checks report rule categories without matched values or filenames.

```sh
python3 tools/check_public_tree.py
python3 tools/check_public_tree.py --staged
git config --local core.hooksPath .githooks
```

The hook checks the complete staged tree. Automated rules and local lists cover known patterns. Review binary assets and unfamiliar formats manually before publication.
