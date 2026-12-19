.PHONY: help install uninstall test

help:
	@printf '%s\n' \
		'make install    Install this checkout with uv or pipx (editable, in its own environment)' \
		'make uninstall  Remove it' \
		'make test       Run the tests'

# An isolated environment with its own pinned Python, so it does not depend on whichever python3 is first on PATH.
install:
	@if command -v uv >/dev/null 2>&1; then uv tool install --editable --force .; \
	elif command -v pipx >/dev/null 2>&1; then pipx install --editable --force .; \
	else echo "Install uv (https://docs.astral.sh/uv/) or pipx (https://pipx.pypa.io) first." >&2; exit 1; fi

uninstall:
	@if command -v uv >/dev/null 2>&1; then uv tool uninstall tailflight; \
	elif command -v pipx >/dev/null 2>&1; then pipx uninstall tailflight; \
	else echo "Neither uv nor pipx found." >&2; exit 1; fi

test:
	PYTHONPATH=src python3 -m unittest discover -s tests -v
