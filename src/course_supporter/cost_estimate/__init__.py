"""Shadow price estimates of actions (BIL-D).

Before an action runs — a review of a submission on the new path, the
processing of an author's material, the preparation of a task — its expected
cost E is computed and written beside it (``action_cost_estimates``), so that
the calibration report can compare it with the call register. The row sets
nothing of the price or the reserve; the one thing read from it at the end of
a review is its ``p_units``, one of the caps of the charge of a payer without
credit (all of them: ``billing/charging.py``).

* :mod:`.core` — pricing one step, peak hours, units and their rounding.
* :mod:`.actions` — the estimate of each kind of action.
* :mod:`.settings` — ``config/cost_estimate.yaml``.
* :mod:`.shadow` — the write: a failed estimate never stops the action; a
  review whose estimate row is missing is charged at most the price the doors
  took it at, else the cap derived from its reserve (``billing/charging.py``).
* :mod:`.hooks` — the one-line calls at the hook sites.
* :mod:`.report` — estimate against fact, for the calibration report.
"""
