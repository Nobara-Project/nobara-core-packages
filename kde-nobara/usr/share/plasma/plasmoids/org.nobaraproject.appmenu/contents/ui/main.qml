/*
    SPDX-FileCopyrightText: 2026 Nobara Project
    SPDX-License-Identifier: GPL-2.0-or-later

    Nobara application menu: Tessel's app menu for Plasma. A header with the
    title, app count and a settings button; on the left Favorites, All
    Applications and the categories, with the session and power actions under
    them; on the right a Frequent row and a three-column grid of app tiles;
    the search field on the side nearer the panel.

    Built on the same models as KDE's own launcher (Kickoff), from
    org.kde.plasma.private.kicker and org.kde.plasma.private.sessions.
*/
pragma ComponentBehavior: Bound

import QtQuick
import QtQuick.Layouts
import org.kde.plasma.plasmoid
import org.kde.plasma.core as PlasmaCore
import org.kde.plasma.private.kicker as Kicker
import org.kde.plasma.private.sessions as Sessions
import org.kde.kirigami as Kirigami
import org.kde.kcmutils as KCMUtils

PlasmoidItem {
    id: menu

    // Lengths are Tessel's at the default text size (gridUnit 18 at 10 pt);
    // they grow and shrink with the text size.
    readonly property real scale: Kirigami.Units.gridUnit / 18
    function px(length: real): int {
        return Math.round(length * scale)
    }

    readonly property bool panelAtBottom: Plasmoid.location === PlasmaCore.Types.BottomEdge

    Plasmoid.icon: Plasmoid.configuration.icon
    // The menu is its own window (see popup below), so it can open centred
    // on the group of panel widgets it sits in rather than on its icon.
    preferredRepresentation: compactRepresentation
    fullRepresentation: compactRepresentation
    Plasmoid.status: popup.visible ? PlasmaCore.Types.RequiresAttentionStatus : PlasmaCore.Types.PassiveStatus

    readonly property bool menuOpen: popup.visible
    property Item button: null

    function openMenu(): void {
        popup.visible = true
    }
    function closeMenu(): void {
        popup.visible = false
    }
    function toggleMenu(): void {
        popup.visible = !popup.visible
    }

    Component.onCompleted: Plasmoid.activated.connect(toggleMenu) // Meta key

    // The panel holds each widget in a container (isAppletContainer) in one
    // layout. The menu's group is the run of widgets around it up to the
    // nearest expanding spacer or margin separator on each side.
    function groupSpan(): var {
        const own = menu.parent
        const layout = own ? own.parent : null
        if (!own || !own.isAppletContainer || !layout) {
            return null
        }
        const vertical = Plasmoid.formFactor === PlasmaCore.Types.Vertical
        const items = layout.children
            .filter(item => item.isAppletContainer && item.visible)
            .sort((a, b) => vertical ? a.y - b.y : a.x - b.x)
        const isEdge = item => item.isMarginSeparator
            || (item.applet && item.applet.Plasmoid && item.applet.Plasmoid.pluginName === "org.kde.plasma.panelspacer")
        let first = items.indexOf(own)
        let last = first
        if (first < 0) {
            return null
        }
        while (first > 0 && !isEdge(items[first - 1])) {
            first--
        }
        while (last < items.length - 1 && !isEdge(items[last + 1])) {
            last++
        }
        const start = items[first].mapToGlobal(0, 0)
        const end = items[last].mapToGlobal(items[last].width, items[last].height)
        const panel = layout.mapToGlobal(0, 0)
        return {
            start: vertical ? start.y : start.x,
            end: vertical ? end.y : end.x,
            panelStart: vertical ? panel.x : panel.y,
            panelEnd: (vertical ? panel.x + layout.width : panel.y + layout.height),
        }
    }

    function popupPosition(width: real, height: real): point {
        const screen = Plasmoid.containment.screenGeometry
        const gap = Kirigami.Units.smallSpacing * 2
        const vertical = Plasmoid.formFactor === PlasmaCore.Types.Vertical
        let span = groupSpan()
        if (!span && button) {
            const p = button.mapToGlobal(0, 0)
            const q = button.mapToGlobal(button.width, button.height)
            span = { start: vertical ? p.y : p.x, end: vertical ? q.y : q.x,
                     panelStart: vertical ? p.x : p.y, panelEnd: vertical ? q.x : q.y }
        }
        if (!span) {
            return Qt.point(screen.x + (screen.width - width) / 2, screen.y + (screen.height - height) / 2)
        }
        const clamp = (v, lo, hi) => Math.max(lo, Math.min(v, hi))
        const centre = (span.start + span.end) / 2
        if (vertical) {
            const y = clamp(centre - height / 2, screen.y + gap, screen.y + screen.height - height - gap)
            const x = Plasmoid.location === PlasmaCore.Types.RightEdge ? span.panelStart - width - gap : span.panelEnd + gap
            return Qt.point(x, y)
        }
        const x = clamp(centre - width / 2, screen.x + gap, screen.x + screen.width - width - gap)
        const y = Plasmoid.location === PlasmaCore.Types.TopEdge ? span.panelEnd + gap : span.panelStart - height - gap
        return Qt.point(x, y)
    }

    PlasmaCore.Dialog {
        id: popup
        objectName: "popupWindow"
        flags: Qt.WindowStaysOnTopHint
        location: PlasmaCore.Types.Floating
        hideOnWindowDeactivate: true
        readonly property PlasmoidItem owner: menu

        mainItem: MenuView {
            menu: popup.owner
            width: implicitWidth
            height: implicitHeight
        }

        function reposition(): void {
            const p = menu.popupPosition(width, height)
            x = p.x
            y = p.y
        }
        onVisibleChanged: {
            if (visible) {
                reposition()
                requestActivate()
            }
        }
        onWidthChanged: if (visible) reposition()
        onHeightChanged: if (visible) reposition()
    }

    // Categories: row 0 is All Applications, then one row per category.
    readonly property Kicker.RootModel rootModel: Kicker.RootModel {
        autoPopulate: false
        appletInterface: menu
        flat: true
        sorted: true
        showSeparators: false
        showRootSeparator: false
        showTopLevelItems: true
        showAllApps: true
        showAllAppsCategorized: false
        showRecentApps: false
        showRecentDocs: false
        showPowerSession: false
        showFavoritesPlaceholder: false
        highlightNewlyInstalledApps: false

        Component.onCompleted: {
            favoritesModel.initForClient("org.nobaraproject.appmenu.favorites.instance-" + Plasmoid.id)
            if (!Plasmoid.configuration.favoritesPortedToKAstats) {
                if (favoritesModel.count < 1) {
                    favoritesModel.portOldFavorites(Plasmoid.configuration.favorites)
                }
                Plasmoid.configuration.favoritesPortedToKAstats = true
            }
            refresh()
        }
    }

    readonly property Kicker.RunnerModel runnerModel: Kicker.RunnerModel {
        appletInterface: menu
        mergeResults: true
        favoritesModel: menu.rootModel.favoritesModel
    }

    readonly property Kicker.RecentUsageModel frequentModel: Kicker.RecentUsageModel {
        favoritesModel: menu.rootModel.favoritesModel
        ordering: 1 // most used
        shownItems: Kicker.RecentUsageModel.OnlyApps
    }

    readonly property Sessions.SessionManagement session: Sessions.SessionManagement {}

    readonly property Kicker.ProcessRunner processRunner: Kicker.ProcessRunner {}

    // KDE's launcher passes Wayland an activation token, so a System
    // Settings window that is already open comes to the front.
    function openSystemSettings(): void {
        menu.closeMenu()
        KCMUtils.KCMLauncher.openSystemSettings("")
    }

    // Tessel's session actions, in its order and words.
    readonly property var sessionActions: [
        { id: "system_info", title: i18n("System Information"), icon: "computer-symbolic",
          detail: i18n("See this PC's hardware and software."), available: true },
        { id: "lock", title: i18n("Lock Screen"), icon: "system-lock-screen-symbolic",
          detail: i18n("Keep your applications open and require authentication."), available: session.canLock },
        { id: "switch_user", title: i18n("Switch User"), icon: "system-users-symbolic",
          detail: i18n("Lock this session and sign in as another user."), available: session.canSwitchUser },
        { id: "logout", title: i18n("Log Out"), icon: "system-log-out-symbolic",
          detail: i18n("End this desktop session."), available: session.canLogout },
        { id: "sleep", title: i18n("Sleep"), icon: "system-suspend-symbolic",
          detail: i18n("Lock the screen and suspend the PC."), available: session.canSuspend },
        { id: "restart", title: i18n("Restart"), icon: "system-reboot-symbolic",
          detail: i18n("Restart the PC."), available: session.canReboot },
        { id: "poweroff", title: i18n("Power Off"), icon: "system-shutdown-symbolic",
          detail: i18n("Shut down the PC."), available: session.canShutdown },
    ]

    function sessionAction(id: string): void {
        menu.closeMenu()
        switch (id) {
        case "system_info": KCMUtils.KCMLauncher.openInfoCenter(""); break
        case "lock": session.lock(); break
        case "switch_user": session.switchUser(); break
        case "logout": session.requestLogout(); break
        case "sleep": session.suspend(); break
        case "restart": session.requestReboot(); break
        case "poweroff": session.requestShutdown(); break
        }
    }

    compactRepresentation: MouseArea {
        id: button

        readonly property bool vertical: Plasmoid.formFactor === PlasmaCore.Types.Vertical
        Layout.minimumWidth: vertical ? -1 : height
        Layout.minimumHeight: vertical ? width : -1
        Layout.preferredWidth: Layout.minimumWidth
        Layout.preferredHeight: Layout.minimumHeight

        hoverEnabled: true
        Accessible.name: Plasmoid.title
        Accessible.role: Accessible.Button

        Component.onCompleted: menu.button = button

        // A press outside the open menu closes it first; don't reopen it.
        property bool wasOpen
        onPressed: wasOpen = menu.menuOpen
        onClicked: if (!wasOpen) menu.openMenu(); else menu.closeMenu()

        Kirigami.Icon {
            anchors.fill: parent
            source: Plasmoid.icon
            active: button.containsMouse
        }
    }

    Plasmoid.contextualActions: [
        PlasmaCore.Action {
            text: i18n("Edit Applications…")
            icon.name: "kmenuedit"
            onTriggered: menu.processRunner.runMenuEditor("")
        }
    ]
}
