"""Shadow price estimates of actions (BIL-D).

Before an action runs — a review of a submission on the new path, the
processing of an author's material, the preparation of a task — its expected
cost E is computed and written beside it (``action_cost_estimates``), so that
the calibration report can compare it with the call register. The row sets
nothing of the price or the reserve; the one thing read from it at the end of
the action is its ``p_units``, the cap of the charge of a payer without credit
unless the caller names the price (``billing.charging.shown_price_units``).

* :mod:`.core` — pricing one step, units and their rounding.
* :mod:`.platform_tariff` — the payer's tariff: a model's highest price at any
  hour, in the estimate, the payer's fact and the reports beside them.
* :mod:`.actions` — the estimate of each kind of action.
* :mod:`.settings` — ``config/cost_estimate.yaml``.
* :mod:`.shadow` — the write: a failed estimate never stops the action; one
  whose estimate row is missing is charged at most the cap derived from its
  reserve (``charging.price_from_reserve``).
* :mod:`.hooks` — the one-line calls at the hook sites.
* :mod:`.report` — estimate against fact, for the calibration report.
"""
