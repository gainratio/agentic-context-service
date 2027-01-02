# Security policy

## Supported versions

Until the first stable release, the current tagged release (`v0.1.1`) and current `main` receive
security fixes. The earlier `v0.1.0` tag is stale and should not be used: its lockfile pins
vulnerable `transformers` 5.17.0 and `wcmatch` 11.0.1. A version support table will be published
with the first stable release.

## Report a vulnerability

Please use GitHub's private vulnerability reporting for this repository. Do not open a public issue
for suspected tenant isolation, authorization, secret exposure, injection, erasure, dependency, or
supply-chain vulnerabilities. Include affected revision, impact, minimal reproduction, and any
suggested mitigation. Do not include real customer data or active credentials.

The maintainers will acknowledge a complete report within three business days and coordinate
validation, remediation, release, and credit. Any unauthorized result is treated as a critical
incident. Good-faith research against your own local synthetic deployment is welcome; do not test
systems or data you do not own or have permission to assess.

## Dependency auditing limitation

CI runs Bandit and `pip-audit` over the locked environment. One limitation is recorded rather than
hidden: on Linux, the optional `demo` extra resolves `torch` from the PyTorch CPU wheel index
(`https://download.pytorch.org/whl/cpu`), producing a local version such as `2.14.1+cpu` that is
not published on PyPI. `pip-audit`'s default PyPI service therefore cannot look up that exact
version and reports it as skipped, not as clean. On macOS and Windows the same extra resolves the
PyPI `torch` release, which `pip-audit` does audit.

The weekly security audit closes most of that gap. It asks about every package in `uv.lock`, and
about `torch` under its public version, `2.14.1`. It can't know about a problem that only the CPU
build has, so before a release, check the PyTorch project's security advisories for the CPU build;
do not add a blanket ignore for `torch`.
