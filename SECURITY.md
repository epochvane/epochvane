# Security policy

## Reporting a vulnerability

Report vulnerabilities privately through
[GitHub security advisories](https://github.com/epochvane/epochvane/security/advisories/new).
Please do not open a public issue or pull request for a security problem.

You should get a response within a week. Fixes are released as a patch version and noted in the
[changelog](CHANGELOG.md).

## Supported versions

Only the latest release receives security fixes.

## Scope

Epochvane runs untrusted agent output inside sandboxes. Sandbox escapes, credential exposure to an
agent, bypasses of event redaction or decision gates, and supply-chain issues in released images
are all in scope. The HTTP API has no authentication yet
([#4](https://github.com/epochvane/epochvane/issues/4)); run it only on a trusted network.
