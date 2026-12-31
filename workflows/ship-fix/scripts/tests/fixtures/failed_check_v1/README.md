# Failed-check v1 history fixture

`authorization.py` and `reservation.py` are unchanged copies from commit `32a9216`.
The compatibility test executes those original writers against an isolated run, then audits the resulting
unchanged files with the current helpers. The test mocks the historical containment gate solely to construct
that fixture; it does not establish process containment or permit production author dispatch.
