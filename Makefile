.PHONY: bootstrap format lint unit integration bdd security eval benchmark contracts opa-test opa-parity opensearch-test benchmark-stack ui ui-install up seed demo stack-demo down clean verify verify-ci

bootstrap format lint unit integration bdd security eval benchmark contracts opa-test opa-parity opensearch-test benchmark-stack ui ui-install up seed demo stack-demo down clean verify verify-ci:
	uv run poe $@

# uv must use this repo's .venv, not another project's activated virtualenv.
unexport VIRTUAL_ENV
