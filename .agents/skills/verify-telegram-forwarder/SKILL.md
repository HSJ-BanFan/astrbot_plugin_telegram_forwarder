---
name: verify-telegram-forwarder
description: Verify this Telegram Forwarder checkout offline with synthetic tests, mock WebAdmin HTTP controls, frontend checks, and install archive gates. Use for local regression evidence without accounts, platform clients, or production state.
---

# Verify Telegram Forwarder offline

Use a complete Git checkout. Run from the repository root in an isolated Python virtual environment.
Keep all evidence outside the checkout. Do not read real configuration, sessions, credentials, or user directories.
Do not start AstrBot, a real Telethon client, Telegram, QQ, or an AI service.

## Doctor

Check that `core/`, `common/`, `tests/`, `web/`, `pages/`, and `scripts/build_frontend.py` exist.
Check that Git and Node are on PATH. Prepare `requirements.txt` and `pytest` in the virtual environment from approved local wheels.
Missing dependencies block verification. Do not download dependencies during a test or skip checks to produce a passing report.
The runner checks distribution versions without starting Telethon. It disables third-party pytest plugin autoload and inherited proxy configuration.

## Launch

Run the bounded mock HTTP service with a newly owned directory under an external parent:

```console
python .agents/skills/verify-telegram-forwarder/scripts/launch_mock_web.py --data-dir <EXTERNAL_DIR> --port 0 --duration 300
```

Use the printed loopback URL. The only mock token is `sa04-mock-only-token`.
The server uses the existing WebAdmin auth, config, status, and static handlers with a fake config and inert client wrapper.
`/__mock__/send` records one fixed synthetic message in an in-memory sender spy. It does not exercise platform forwarding.
Session import, session export, config writes, proxy tests, runtime writes, and login mutations are disabled in this launcher.
The existing offline tests cover synthetic mutations and login state transitions.

Stop with Ctrl+C, an authenticated POST to `/__mock__/shutdown`, or the maximum duration.
The service closes its WSGI socket, joins its server thread, and removes only its owned temporary child.
It leaves the external parent and timestamped reports intact. Do not delete existing external data to clean a run.

## Run all checks

```console
python .agents/skills/verify-telegram-forwarder/scripts/verify.py --offline --out <EXTERNAL_DIR>
python .agents/skills/verify-telegram-forwarder/scripts/launch_mock_web.py --data-dir <EXTERNAL_DIR> --self-test --out <EXTERNAL_DIR>
```

The runner compiles Python, checks frontend synchronization, checks each first-party JS file separately, runs the merge-rule Node tests,
runs full and targeted pytest, and drives the mock HTTP service. It also inspects a `git archive HEAD` tar.
The standalone Node merge-rule command requires `MERGE_ASSETS` to be the file URL of `web/assets` or an isolated asset copy.
The runner supplies this environment variable. Preserve this condition when reporting a standalone run.
The mock self-test parses the bridge JavaScript returned by HTTP with `node --check`, then runs it with Node browser stubs.
It imports an unmodified copy of the generated Dashboard API adapter, requires the mock SDK and awaited `ready()`,
and checks endpoint normalization, status/config/login paths, dashboard aggregation, and rejection of writes without HTTP.
Invalid syntax, a missing SDK, a wrong request path, and enabled writes must fail the same gate.
The adapter runs through an awaited ES-module entry point and must emit its final completion receipt after all assertions.
Pending ready, explicit child failure, or a zero-exit child without that receipt must fail.
The trusted outer checker executes `api.js`, `store.js`, and `utils.js` as unmodified VM source modules
with only browser stubs and those relative dependencies. This context exposes neither Node `process` nor host stdout;
the adapter fixture cannot supply the outer checker's completion receipt through its console.
The forged-receipt/exit fixture and unsupported Node-module import must fail. Node runs with `--experimental-vm-modules`.
This finite synthetic-module context is not a general sandbox for hostile code; the existing network guards still apply.
The launcher's exact Node allowance binds executable identity, arguments, working directory, and environment;
its self-test includes real blocked-attempt controls for executable replacement and altered arguments, directory, or environment.
Both the full runner and standalone mock self-test require Node; these adapter checks do not establish browser rendering or real host acceptance.
Commit or stage packaging changes before pytest. The existing package tests prefer the index. The runner's separate archive check uses HEAD.

Require exit code zero from every command and `ok: true` in the timestamped JSON report.
Read the command logs. The runner treats skipped tests as incomplete coverage.
It registers a package namespace pointing at this checkout for tests that import `astrbot_plugin_telegram_forwarder`.
That condition differs from bare `pytest -q` in a worktree with another directory name. Preserve any original collection failure before using a verified external package junction for standalone commands.

## Network and evidence boundary

Python guards install before plugin imports. They reject non-loopback `connect`, `connect_ex`, and bind addresses,
external DNS and reverse lookup, UDP sends, shell execution, arbitrary subprocesses, and later ctypes library loading.
Python audit hooks remain active when a test temporarily patches socket functions.
Windows console libraries load before the guard, without plugin code or account state.
Legacy session-schema tests create UUID directories under ignored `.pytest_tmp/`.
The guard permits sensitive files only inside directories newly created by this process or its external synthetic data root.
It also checks SQLite opens. Cleanup removes only recorded new test directories after confirming their resolved targets.
The runner permits only its exact scheduled children. Test workers permit audited Git index/archive commands and Node checks with an inherited network-denying preload.
The full pytest worker also permits the current virtual-environment Python running the repository OneBot CLI with exactly `-B -X utf8`, `--self-test`, and `--out`.
Its cwd must resolve to the repository root, and its output must resolve inside the worker's external `pytest-temp` directory.
The child inherits an environment-bound private Python startup file that installs the same network, file, audit, and subprocess guard before script imports.
Only pytest's changing `PYTEST_CURRENT_TEST` field is excluded from environment equality; startup failure exits nonzero and other Python commands remain blocked.
The worker fixes `PYTEST_VERSION` to the installed pytest version before capturing the child environment, matching pytest's own entry point.
The audit approval compares cwd through its filesystem representation, so equivalent string and Path arguments keep the same directory restriction.
The Node preload rejects network APIs and arbitrary child execution. This is a guard for this known test suite, not an operating-system sandbox for hostile native code or arbitrary executables.
Run only the checked-in commands. Do not expand the process allowance to work around a blocked test.

Negative controls must show missing and wrong tokens return 401, synthetic AI and proxy secrets return `[REDACTED]`,
TCP, DNS, UDP, shell, and child execution are blocked, and the launcher releases its port and owned data.
Generated reports redact credential keys, known synthetic secrets, and absolute paths.
Keep original command logs only in the external review directory. Scan changed Git text for machine paths and real credentials before committing.

## Feature map and limits

Read [features/README.md](features/README.md) for the five feature groups and their source/test mapping.
Mock HTTP evidence does not establish browser rendering, Dashboard iframe acceptance, real AstrBot loading, account login,
Telegram capture, QQ delivery, or AI service behavior. Independent review remains required.
The Node adapter evidence uses a synthetic SDK and stubbed browser APIs with recorded loopback HTTP responses.

`.gitattributes` uses `export-ignore` to omit developer assets from `git archive` and AstrBot installation archives.
The `.agents/` directory is excluded too. Runtime files and the 53-character archive path budget remain required by `tests/test_install_package.py`.
An install archive is therefore unsuitable for developer verification that needs `tests/` or `scripts/`.
This mechanism explains a difference between export and checkout contents. It does not dismiss or resolve QA finding `fnd-310fbc9a`.

Read the root `AGENTS.md` for the current engineering entry points before verification.
Do not describe the repository workflow as fully completed or clean. This skill supplies bounded offline evidence only.
