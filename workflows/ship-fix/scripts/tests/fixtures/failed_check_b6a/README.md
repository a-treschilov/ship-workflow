# Failed-check exact-intent history fixture

`authorization.py` and `reservation.py` are unchanged copies from commit `b6a2232`. That intermediate version
published a version 1 authorization and a version 2 intent, including for binding-enabled contracts. The test
executes those historical writers against an isolated run, then audits the unchanged records with current helpers.
The containment gate is mocked solely to construct the fixture; it does not permit production author dispatch.
