# Filters, mergers, and send fallback

Users filter message types, keywords, and patterns, combine configured message sequences, and receive supported fallback forms after send failures.
Content-safety checks include AI review and QR risk policy. Offline tests replace external AI calls with synthetic results.

Source ownership is `core/filters/message_filter.py`, `core/filters/content_safety.py`, `core/mergers/keyword_next.py`,
`core/mergers/merger.py`, and `core/senders/qq_file_fallback.py`.
Run `tests/test_message_filter.py`, `tests/test_content_safety_filter.py`, `tests/test_keyword_next_merge.py`,
`tests/test_merger_rule_ownership.py`, `tests/test_web_merge_rules.py`, and `tests/test_qq_file_fallback.py`.
Run `node --test tests/frontend/merge_rules.mjs` for the frontend merge editor's pure logic.

Synthetic failed sends verify local fallback decisions. They do not establish NapCat file upload, actual media delivery,
AI service availability, or browser visual behavior. Never point an offline fixture at a real AI endpoint.
