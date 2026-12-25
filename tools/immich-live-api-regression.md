# Live Immich API regression

The separate CI matrix runs Companion against real disposable Immich 3.2.0
and 4.0.1 containers. It verifies cursor traversal/resume, tag membership,
bulk tag count handling, and the built-in Booru tag/skip/undo path with its
actual PostgreSQL cache. Seven generated PNGs are the only media. The
classifier prediction is deterministic rather than downloading an ML model;
the API transport, thumbnail, database and Booru service are real.

Local reproduction (Docker Compose v2, Python 3.12, libvips-dev, dcraw):

```sh
python -m pip install ./backend
bash scripts/test-immich-api.sh 3.2.0
bash scripts/test-immich-api.sh 4.0.1
```

Each run uses a random project, credentials, fresh named volumes and ephemeral
loopback ports. It ignores the repository .env and tears down only its own
stack. No production or existing demo library is accessed. These tests cover
the tested API paths, not general Immich 4 compatibility or ML accuracy.
