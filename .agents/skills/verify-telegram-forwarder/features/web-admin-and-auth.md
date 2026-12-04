# Web administration and authorization

Users access the standalone `web/` console or the generated `pages/dashboard/` AstrBot plugin page.
The standalone WebAdmin requires an admin token for protected APIs. Query-string tokens do not authorize them.
Configuration responses mask `forward_config.ai_filter_api_key` and `proxy_config.password` with `[REDACTED]`.

Source ownership is `core/web_admin.py`, `web/assets/js/api.js`, and `scripts/dashboard_overrides/assets/js/api.js`.
`scripts/build_frontend.py --check` verifies the generated Dashboard assets match their source and overrides.

Run `tests/test_web_admin.py`, `tests/test_web_frontend_assets.py`, `tests/test_web_context_with_action.py`, and `tests/test_web_status_polling.py`.
The launcher self-test additionally requests the real loopback HTTP server with missing and wrong tokens, checks both masks,
loads the index, checks an empty queue, and confirms session export is disabled in mock mode.
It also parses the HTTP-served mock bridge and executes the generated API adapter under Node browser stubs.
`tests/test_mock_dashboard_bridge.py` exercises the real bridge route generator with a passing control and failing
syntax, missing-SDK, wrong-path, and write-enabled controls. The adapter check requires mock SDK installation,
awaited ready, legacy and page endpoint normalization, exact read paths, dashboard aggregation, and write rejection.
Pending ready, explicit child failure, and silent zero-exit controls verify that an incomplete adapter cannot pass.
The launcher checks a final structured completion receipt and rejects executable substitution through its guarded process policy.
The trusted checker retains the assertions and receipt outside a VM context for the three generated browser modules.
The fixture has browser stubs and an explicit relative-dependency linker; it has no Node process or host-console output.
Forged receipt plus process exit and unsupported Node imports fail; actual checker-entry zero/nonzero exits remain negative controls.

Mock HTTP does not establish rendered UI, browser token persistence, production WebAdmin, or Dashboard bridge/iframe acceptance.
Node browser stubs establish the bounded synthetic adapter assertions only, not real AstrBot host SDK behavior.
The launcher does not save config or import real sessions. The mock token and all sensitive test fields are synthetic.
