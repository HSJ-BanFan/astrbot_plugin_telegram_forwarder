# ADR-006: Parse and execute the served mock Dashboard bridge

Issue #84 showed that the dynamic mock bridge could contain invalid JavaScript while
the offline runner returned `ok: true`. Static asset syntax checks and an HTTP 200
with a known string did not parse the generated response. The Python raw string
preserved an extra backslash in the page-prefix regular expression.

Keep bridge validation in the mock self-test so both the full runner and standalone
launcher enforce it. Parse the bytes returned by the loopback bridge route with
Node, then execute them against recorded synthetic HTTP responses. Import the
unmodified generated Dashboard API adapter from an external temporary copy and
check SDK installation, awaited ready, adapter selection, normalized endpoints,
read paths, aggregation, and rejection of writes without HTTP requests.

Use the same Node network/subprocess preload as the full runner. The launcher
permits only its two exact scheduled Node commands, binding executable identity,
arguments, working directory, and isolated environment;
other processes remain blocked. Preserve failing controls for invalid syntax,
missing SDK, wrong paths, and enabled writes. No product adapter changes are needed.

The original dynamic-import entry point could exit zero while SDK readiness remained
unresolved. Run the import as an awaited ES module and require the final structured
completion receipt emitted after every adapter assertion and negative control.
Exit zero alone is insufficient. Pending ready, explicit child failure, silent
zero exit, and executable replacement are additional failing controls.

A browser adapter imported in the checker's Node realm could print the exact
receipt and exit zero before any path assertions. Keep the assertions and receipt
in the trusted outer checker, and execute the unmodified generated `api.js`,
`store.js`, and `utils.js` with `vm.SourceTextModule` in a browser-stub context.
Link only their two relative dependencies; expose no Node process or host-console
output to those modules. A forged-receipt/exit fixture and Node import must fail.
Retain separate checker-entry controls proving zero exit without completion and
receipt output followed by nonzero exit are both rejected.

This requires Node's `--experimental-vm-modules` flag. The finite context models
these known synthetic browser modules; it is not a general hostile-code sandbox
and does not replace or weaken the existing Python/Node network guards.

This supplies synthetic adapter evidence. Browser rendering, real AstrBot host SDK
acceptance, accounts, platform delivery, and external business services remain
outside the offline gate.
