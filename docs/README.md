# Documentation

Documentation is organised by the reader's need, following the Diátaxis kinds:

- [`reference/`](reference/README.md) — austere fact: API and data contracts. Start here to look something up.
- [`explanation/`](explanation/README.md) — architecture, principles, and intended design: why the system is shaped the way it is.
- [`decisions/`](decisions/README.md) — architecture decision records. Immutable once accepted; supersede, never edit.
- [`how-to/`](how-to/README.md) — task guides. Deploy and install how-tos live with the machinery in [`../deploy/`](../deploy/README.md); environment manifests and cards live in [`../deploy/environments/`](../deploy/environments/README.md).

The root [`../README.md`](../README.md) is the entry tutorial and area map. Legacy directories (`references/`, `tasks/`, `plans/`) and the research note at this level are not ramp material: task status belongs to the issue tracker, and those files are handled in the inconsistency cleanup phase. Where docs and code disagree, code and tests win, and the drift is filed as an issue.
