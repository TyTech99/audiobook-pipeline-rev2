# Package Contract

`contract.py` is the executable book-package contract: it validates prep output before a job may complete and before the package is published downstream.

Read [`../docs/reference/book-package.md`](../docs/reference/book-package.md) for the package layout this code enforces. Verify changes with `python3 -m pytest tests/test_package_contract.py`.
