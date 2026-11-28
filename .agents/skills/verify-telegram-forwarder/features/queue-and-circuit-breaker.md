# Queue and circuit breaker

Users pause and resume processing, retry pending work, and inspect outcomes per target.
Completed targets should not receive duplicate sends during pending retries. QQ circuit state limits repeated failing sends.

Source ownership is `core/commands.py`, `common/storage.py`, `core/forwarder.py`, `core/send_report.py`,
`core/senders/qq_circuit.py`, and `core/senders/qq_dispatcher.py`.
Run `tests/test_storage_pending_retry.py`, `tests/test_forwarder_send_pending.py`, `tests/test_qq_circuit.py`,
`tests/test_qq_dispatcher.py`, `tests/test_send_report.py`, `tests/test_runtime_maintenance.py`, and `tests/test_web_admin.py`.
Tests use temporary storage, fake senders, and controlled failures. The launcher exposes a synthetic empty queue and an in-memory sender spy.

The spy confirms mock resource isolation only. It does not run the production send pipeline.
Real scheduler concurrency, host reload, external adapter outages, and durable recovery across a real host restart remain untested here.
