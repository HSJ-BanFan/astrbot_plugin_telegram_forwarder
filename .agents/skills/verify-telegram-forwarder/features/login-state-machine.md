# Login state machine

Users encounter unauthorized, code-requested, password-required, authorized, cancelled, expired-code, and invalidated-session states.
Temporary login attempts must be discarded without replacing an existing valid account prematurely.

Source ownership is `core/web_admin.py`, `core/client.py`, and `relogin.py`.
Run `tests/test_web_admin.py`, `tests/test_relogin.py`, and `tests/test_client_session_schema.py`.
The tests inject fake wrappers and create only temporary synthetic session files. They cover cancellation, error feedback,
temporary login cleanup, and compatible session schema behavior without a live Telethon client.

The launcher uses an inert unauthorized wrapper. Login mutation and session import/export routes are disabled.
Do not run `relogin.py` directly as an offline check. Do not provide real phone numbers, codes, passwords, or session bundles.
Real Telegram code delivery, 2FA, account conflict recovery, and usable production session restoration require separate acceptance.
