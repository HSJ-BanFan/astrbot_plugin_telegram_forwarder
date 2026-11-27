# Channels and targets

Users configure source channels and destinations. A channel can override global forwarding options.
QQ destinations include platform-specific session identifiers and multiple platform instances.

Source ownership is `core/commands.py`, `core/forwarder.py`, `core/senders/qq_targets.py`, and `core/web_admin.py`.
Run `tests/test_web_qq_targets.py`, `tests/test_qq_multi_platform_targets.py`, `tests/test_default_config_examples.py`,
`tests/test_qq_group_cache.py`, and `tests/test_tg_channel_cache.py`.
These tests use fake platform lists, fake clients, and synthetic configuration to check normalization, selection, and inheritance.

Use the tests as the contract for supported target forms. Do not substitute a guessed real group ID or channel name.
The launcher has no account, configured channels, or platform instances. It cannot prove membership, channel access, or live destination discovery.
Real Telegram lookup and QQ group authorization require separate acceptance.
