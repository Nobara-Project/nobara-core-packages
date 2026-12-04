# nobara-automount — build/install the Rust (gtk4 + udisks2) drive mount manager.
#
# The spec calls `make build` in %build and `make install DESTDIR=%{buildroot}`
# in %install, mirroring the previous Makefile's entry points.

DESTDIR ?=
PREFIX ?= /usr
BINDIR := $(DESTDIR)$(PREFIX)/bin
DESKTOPDIR := $(DESTDIR)$(PREFIX)/share/applications
LICENSEDIR := $(DESTDIR)$(PREFIX)/share/licenses/nobara-automount
POLKITRULESDIR := $(DESTDIR)$(PREFIX)/share/polkit-1/rules.d
UNITDIR := $(DESTDIR)$(PREFIX)/lib/systemd/system

CARGO ?= cargo
# --locked: build exactly the committed Cargo.lock (reproducible).
# --offline is added by the spec when building against vendored crates.
CARGO_FLAGS ?= --release --locked

BIN := target/release/nobara-drive-mount-manager

.PHONY: all build install clean

all: build

build:
	$(CARGO) build $(CARGO_FLAGS)

install:
	install -d $(BINDIR)
	install -m 0755 $(BIN) $(BINDIR)/nobara-drive-mount-manager
	install -d $(DESKTOPDIR)
	install -m 0644 data/nobara-drive-mount-manager.desktop $(DESKTOPDIR)/nobara-drive-mount-manager.desktop
	install -d $(LICENSEDIR)
	install -m 0644 licenses/LICENSE $(LICENSEDIR)/LICENSE
	install -d $(POLKITRULESDIR)
	install -m 0644 data/nobara-automount/usr/share/polkit-1/rules.d/60-nobara-automount.rules $(POLKITRULESDIR)/60-nobara-automount.rules
	install -m 0644 data/nobara-automount/usr/share/polkit-1/rules.d/50-nobara-automount-take-ownership.rules $(POLKITRULESDIR)/50-nobara-automount-take-ownership.rules
	install -d $(DESTDIR)$(PREFIX)/libexec
	install -m 0755 data/nobara-automount/usr/libexec/nobara-automount-take-ownership-check $(DESTDIR)$(PREFIX)/libexec/nobara-automount-take-ownership-check
	install -m 0755 data/nobara-automount/usr/libexec/nobara-automount-rmdir $(DESTDIR)$(PREFIX)/libexec/nobara-automount-rmdir
	install -d $(UNITDIR)
	install -m 0644 data/nobara-automount/usr/lib/systemd/system/nobara-automount-rmdir@.service $(UNITDIR)/nobara-automount-rmdir@.service

clean:
	$(CARGO) clean
