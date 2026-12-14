# Recovery policy helpers

The helpers in `src/attention_policy.py` and `src/fresh_restart_policy.py` take observations from the caller. They perform no I/O and can be used independently of the launcher process.

`assess_attention` accepts a worker's current health, sample time, and optional controller retry deadline. Supply a worker identity unique to its workspace and retain the returned `incident` for the next sample. `attention_due` requires a continuous series of fresh attention samples. The `retry` field distinguishes scheduled and overdue retries using the observation time. Both signals are for review.

For an explicit fresh conversation request, obtain `worker_control.status`, verify `RestartSafety` for that worker, and supply a request UUID. Confirm that the launcher exclusively manages the worker and that its recorded processes and their groups are absent. Include registered jobs, pending tools and session handoffs in the idle check.

```python
from fresh_restart_policy import fresh_restart_arguments
from worker_control import queue_fresh

arguments = fresh_restart_arguments(status, request_id=request_id, safety=safety)
proposal = queue_fresh(run, status['worker'], **arguments)
```

Use the launcher’s existing operator approval procedure. Keep the original proposal and the time immediately before submission. Recheck the safety facts before approval under the caller’s synchronization. The launcher owns backend eligibility, launch configuration and application of the approved request.

Pass the proposal and its controller receipt to `follow_up_fresh_restart`. Supply `BoundResponse` only for a real model response from the controller-confirmed fresh session in the same workspace. An applied receipt starts the response timeout. `recovered` requires a response from a later launch on a different session. A `receipt_timeout` or `response_timeout` calls for review. Rechecking the same proposal requires no new request.
