# nobara-desktop-manager: the app, its root helper and the package lists.
PREFIX ?= /usr
DATADIR ?= $(PREFIX)/share
LIBEXECDIR ?= $(PREFIX)/libexec
CARGO ?= cargo
# The spec adds --offline when building against vendored crates
CARGO_FLAGS ?= --release --locked

.PHONY: all build test install install_no_build

all: build

build:
	$(CARGO) build $(CARGO_FLAGS)

test:
	$(CARGO) test $(CARGO_FLAGS)

install: build install_no_build

install_no_build:
	install -D -m 0755 target/release/nobara-desktop-manager \
		$(DESTDIR)$(PREFIX)/bin/nobara-desktop-manager
	install -D -m 0755 target/release/nobara-desktop-manager-helper \
		$(DESTDIR)$(LIBEXECDIR)/nobara-desktop-manager-helper
	install -d $(DESTDIR)$(DATADIR)/nobara-desktop-manager/desktops
	install -m 0644 data/protected.list $(DESTDIR)$(DATADIR)/nobara-desktop-manager/protected.list
	install -m 0644 data/desktops/*.install data/desktops/*.remove \
		$(DESTDIR)$(DATADIR)/nobara-desktop-manager/desktops/
	install -D -m 0644 data/org.nobaraproject.DesktopManager.desktop \
		$(DESTDIR)$(DATADIR)/applications/org.nobaraproject.DesktopManager.desktop
	install -D -m 0644 data/org.nobaraproject.DesktopManager.svg \
		$(DESTDIR)$(DATADIR)/icons/hicolor/scalable/apps/org.nobaraproject.DesktopManager.svg
	install -D -m 0644 data/polkit-1/actions/org.nobaraproject.desktop-manager.policy \
		$(DESTDIR)$(DATADIR)/polkit-1/actions/org.nobaraproject.desktop-manager.policy
