PREFIX ?= $(HOME)/.local

.PHONY: help install uninstall test

help:
	@printf '%s\n' \
		'make install    Link bin/tailflight into $(PREFIX)/bin (PREFIX=... to change it)' \
		'make uninstall  Remove that link' \
		'make test       Run the tests'

install:
	mkdir -p "$(PREFIX)/bin"
	ln -sf "$(CURDIR)/bin/tailflight" "$(PREFIX)/bin/tailflight"
	@echo "Linked $(PREFIX)/bin/tailflight (make sure $(PREFIX)/bin is on your PATH)."

uninstall:
	rm -f "$(PREFIX)/bin/tailflight"

test:
	PYTHONPATH=src python3 -m unittest discover -s tests -v
