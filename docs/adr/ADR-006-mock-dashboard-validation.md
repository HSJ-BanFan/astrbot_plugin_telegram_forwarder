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
permits only its two exact scheduled Node commands with its isolated environment;
other processes remain blocked. Preserve failing controls for invalid syntax,
missing SDK, wrong paths, and enabled writes. No product adapter changes are needed.

This supplies synthetic adapter evidence. Browser rendering, real AstrBot host SDK
acceptance, accounts, platform delivery, and external business services remain
outside the offline gate.
