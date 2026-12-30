# Recorded replies

`agate_x.json` has the replies of one real gateway: an aGate X with three aPower batteries and no solar, recorded in December 2026 with read-only requests. The simulated house in `tests/house.py` answers in the same format.

The replies went through the same filter as the diagnostics download (`api/debug_log.py`). Names, serial numbers, versions, times and tokens became `hidden`; country and province were emptied. The other numbers are as recorded.

Another gateway model, solar on the aGate, a generator or V2L would be a useful addition. Attach a [diagnostics file](../../README.md#reporting-a-problem) to an issue.
